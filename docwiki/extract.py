"""Step 2 of the pipeline: text and confidence per page, and a searchable PDF/A.

Everything here works on a copy in a temp dir on the container's disk; the
caller copies the result to the NAS."""

from __future__ import annotations

import html
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings, get_settings

log = logging.getLogger("docwiki.extract")

MIN_TEXT_CHARS = 20
LOW_WORD_CONFIDENCE = 60
HANDWRITING_LOW_FRACTION = 0.4
MIN_INK = 0.003
A4_LONG_SIDE_INCHES = 11.69


class ExtractError(Exception):
    pass


@dataclass
class PageResult:
    page_no: int
    text: str
    confidence: float | None  # mean word confidence 0-100; None for a text layer
    source: str  # text_layer | tesseract
    word_count: int = 0
    handwritten: bool = False  # a guess: see looks_handwritten()


@dataclass
class ExtractResult:
    pages: list[PageResult] = field(default_factory=list)
    archive: Path | None = None  # local file, to be copied to /data/archive
    archive_is_pdfa: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def text_source(self) -> str:
        sources = {page.source for page in self.pages}
        if sources == {"text_layer"}:
            return "text_layer"
        if "text_layer" in sources:
            return "mixed"
        return "ocr"

    @property
    def mean_confidence(self) -> float | None:
        values = [page.confidence for page in self.pages if page.confidence is not None]
        return round(sum(values) / len(values), 1) if values else None


def _run(cmd: list[str], timeout: int, env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, errors="replace")
    except FileNotFoundError as exc:
        raise ExtractError(f"{cmd[0]} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise ExtractError(f"{cmd[0]} took longer than {timeout}s") from exc


def has_real_text(text: str) -> bool:
    """A real text layer has words in it, not a stamp or a few stray marks."""
    if sum(ch.isalnum() for ch in text) < MIN_TEXT_CHARS:
        return False
    return len(re.findall(r"[^\W\d_]{3,}", text, flags=re.UNICODE)) >= 3


def pdf_page_texts(pdf: Path, timeout: int = 120) -> list[str]:
    """The text layer of each page (empty strings for pages without one)."""
    info = _run(["pdfinfo", str(pdf)], timeout)
    if info.returncode != 0:
        raise ExtractError(f"not a readable PDF: {info.stderr.strip()[:300]}")
    match = re.search(r"^Pages:\s+(\d+)", info.stdout, flags=re.MULTILINE)
    count = int(match.group(1)) if match else 0
    result = _run(["pdftotext", "-layout", "-enc", "UTF-8", str(pdf), "-"], timeout)
    if result.returncode != 0:
        raise ExtractError(f"pdftotext failed: {result.stderr.strip()[:300]}")
    texts = result.stdout.split("\f")
    texts = (texts + [""] * count)[:count]
    return [text.strip("\n") for text in texts]


@dataclass
class WordStats:
    """What Tesseract thought of the words on one page."""
    words: int = 0
    mean: float | None = None
    low_fraction: float = 0.0   # share of words below LOW_WORD_CONFIDENCE

    @classmethod
    def of(cls, values: list[float]) -> "WordStats":
        if not values:
            return cls()
        low = sum(1 for value in values if value < LOW_WORD_CONFIDENCE)
        return cls(words=len(values), mean=round(sum(values) / len(values), 1), low_fraction=low / len(values))


def parse_hocr(hocr: str) -> WordStats:
    """Word confidences in one page of hOCR."""
    values = []
    for match in re.finditer(r"<span[^>]*class=['\"]ocrx_word['\"][^>]*>(.*?)</span>", hocr, flags=re.DOTALL):
        conf = re.search(r"x_wconf\s+(\d+)", match.group(0))
        word = html.unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip()
        if conf and word:
            values.append(float(conf.group(1)))
    return WordStats.of(values)


def _hocr_stats(tmp: Path) -> dict[int, WordStats]:
    """OCRmyPDF keeps one hOCR file per page it recognised in its temp dir."""
    found: dict[int, WordStats] = {}
    for path in tmp.rglob("*.hocr"):
        match = re.match(r"(\d+)", path.name)
        if match:
            found[int(match.group(1))] = parse_hocr(path.read_text(errors="replace"))
    return found


def ink_fraction(pdf: Path, page_no: int, workdir: Path, timeout: int = 120) -> float:
    """How much of a page is dark, from a small grey rendering."""
    from PIL import Image

    prefix = workdir / f"ink-{page_no}"
    rendered = _run(["pdftoppm", "-r", "40", "-gray", "-f", str(page_no), "-l", str(page_no), "-singlefile", "-png",
                     str(pdf), str(prefix)], timeout)
    image_path = prefix.with_suffix(".png")
    if rendered.returncode != 0 or not image_path.exists():
        return 0.0
    try:
        with Image.open(image_path) as image:
            histogram = image.convert("L").histogram()
        return sum(histogram[:128]) / max(sum(histogram), 1)
    finally:
        image_path.unlink(missing_ok=True)


def looks_handwritten(stats: WordStats, ink: float | None) -> bool:
    """A guess at whether a page is handwriting, from how Tesseract coped with
    it (there is no handwriting detector here). Either it found no words on a
    page that plainly has marks on it, or a large share of the words it did
    find are ones it was unsure of."""
    if stats.words == 0:
        return ink is not None and ink > MIN_INK
    return stats.words >= 3 and stats.low_fraction >= HANDWRITING_LOW_FRACTION


def tesseract_stats(pdf: Path, page_no: int, workdir: Path, settings: Settings) -> WordStats:
    """Fallback when OCRmyPDF left no hOCR for a page: recognise it once more
    and take the word confidences from Tesseract's TSV output."""
    prefix = workdir / f"conf-{page_no}"
    rendered = _run(
        ["pdftoppm", "-r", "300", "-f", str(page_no), "-l", str(page_no), "-singlefile", "-png", str(pdf), str(prefix)],
        settings.ocr_timeout,
    )
    image = prefix.with_suffix(".png")
    if rendered.returncode != 0 or not image.exists():
        return WordStats()
    result = _run(
        ["tesseract", str(image), "stdout", "-l", settings.ocr_langs, "--dpi", "300", "tsv"], settings.ocr_timeout
    )
    image.unlink(missing_ok=True)
    if result.returncode != 0:
        return WordStats()
    values = []
    for line in result.stdout.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) >= 12 and cols[11].strip():
            try:
                conf = float(cols[10])
            except ValueError:
                continue
            if conf >= 0:
                values.append(conf)
    return WordStats.of(values)


def prepare_image(source: Path, workdir: Path) -> tuple[Path, bool]:
    """Make a phone photo or scan fit for OCRmyPDF. Returns the prepared file
    and whether it is already a PDF (multi-page TIFF).

    Photos carry no useful DPI (usually 72), which would make the page metres
    wide. The picture is taken to be about a sheet of A4, which puts a normal
    phone photo near or above 300 DPI."""
    from PIL import Image, ImageOps

    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except ImportError:  # HEIC support is optional
        pass

    try:
        image = Image.open(source)
        frames = getattr(image, "n_frames", 1)
        prepared = []
        for index in range(frames):
            image.seek(index)
            frame = ImageOps.exif_transpose(image.copy())
            if frame.mode not in ("RGB", "L"):
                frame = frame.convert("RGB")
            prepared.append(frame)
    except Exception as exc:
        raise ExtractError(f"not a readable image: {exc}") from exc

    def dpi_for(frame) -> int:
        return max(72, min(600, round(max(frame.size) / A4_LONG_SIDE_INCHES)))

    if len(prepared) > 1:
        out = workdir / "input.pdf"
        prepared[0].save(out, "PDF", save_all=True, append_images=prepared[1:], resolution=dpi_for(prepared[0]))
        return out, True
    frame = prepared[0]
    dpi = dpi_for(frame)
    if source.suffix.lower() in (".png", ".tif", ".tiff"):
        out = workdir / "input.png"
        frame.save(out, "PNG", dpi=(dpi, dpi))
    else:
        out = workdir / "input.jpg"
        frame.save(out, "JPEG", quality=92, dpi=(dpi, dpi))
    return out, False


def _ocrmypdf(source: Path, output: Path, sidecar: Path, tmp: Path, *, is_pdf: bool, force_ocr: bool,
              settings: Settings, single_block: bool = False) -> subprocess.CompletedProcess:
    import os

    cmd = [
        "ocrmypdf",
        "-l", settings.ocr_langs,
        "--output-type", "pdfa",
        "--rotate-pages", "--deskew",
        "--force-ocr" if force_ocr else "--skip-text",
        "--pdf-renderer", "hocr",   # keeps per-word confidences in the temp dir
        "--keep-temporary-files",
        "--sidecar", str(sidecar),
        "--optimize", str(settings.ocr_optimize),
        "--jobs", str(settings.ocr_jobs),
    ]
    if is_pdf:
        cmd += ["--oversample", "300"]  # scans stored below 300 DPI are recognised at 300
    if settings.ocr_clean:
        cmd.append("--clean")
    if single_block:
        cmd += ["--tesseract-pagesegmode", "6"]
    cmd += [str(source), str(output)]
    env = dict(os.environ, TMPDIR=str(tmp), OMP_THREAD_LIMIT="1")
    return _run(cmd, settings.ocr_timeout, env=env)


SKIPPED = re.compile(r"\[OCR skipped on page\(s\) [\d\-, ]+\]")


def extract(source: Path, workdir: Path, *, force_ocr: bool = False, settings: Settings | None = None) -> ExtractResult:
    """Extract one document that has been copied to `workdir` (local disk)."""
    settings = settings or get_settings()
    result = ExtractResult()
    is_pdf = source.suffix.lower() == ".pdf"

    layer: list[str] = []
    if is_pdf:
        layer = pdf_page_texts(source)
        if not layer:
            raise ExtractError("the PDF has no pages")
        ocr_input = source
    else:
        ocr_input, is_pdf_now = prepare_image(source, workdir)
        is_pdf = is_pdf_now
    layer_ok = [has_real_text(text) for text in layer]

    tmp = workdir / "ocrmypdf-tmp"
    tmp.mkdir(exist_ok=True)
    output, sidecar = workdir / "archive.pdf", workdir / "sidecar.txt"
    run = _ocrmypdf(ocr_input, output, sidecar, tmp, is_pdf=is_pdf, force_ocr=force_ocr, settings=settings)

    def recognised_nothing() -> bool:
        text = sidecar.read_text(errors="replace") if sidecar.exists() else ""
        return not SKIPPED.sub("", text).strip()

    if run.returncode in (0, 10) and not any(layer_ok) and recognised_nothing():
        # Tesseract's layout analysis sometimes finds no text at all in a
        # photo (desk around the paper, uneven light). Reading the page as
        # one block of text usually works where that gave up.
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir()
        retry_out, retry_side = workdir / "archive-retry.pdf", workdir / "sidecar-retry.txt"
        retry = _ocrmypdf(ocr_input, retry_out, retry_side, tmp, is_pdf=is_pdf, force_ocr=force_ocr,
                          settings=settings, single_block=True)
        if retry.returncode in (0, 10) and retry_out.exists() and retry_side.exists() \
                and SKIPPED.sub("", retry_side.read_text(errors="replace")).strip():
            run, output, sidecar = retry, retry_out, retry_side

    # 0 = fine; 10 = a valid PDF was written but it could not be made PDF/A.
    if run.returncode not in (0, 10) or not output.exists():
        message = (run.stderr or run.stdout).strip().splitlines()[-1:] or ["no output"]
        if layer and all(layer_ok):
            # Encrypted, signed or otherwise untouchable, but it has its own
            # text: use that, and keep the original as the archive copy.
            result.notes.append(f"OCRmyPDF could not rewrite this PDF ({message[0][:200]}); archived as it is.")
            result.pages = [PageResult(i + 1, text, None, "text_layer") for i, text in enumerate(layer)]
            result.archive = source
            return result
        raise ExtractError(f"OCRmyPDF failed (exit {run.returncode}): {message[0][:500]}")
    result.archive = output
    result.archive_is_pdfa = run.returncode == 0
    if run.returncode == 10:
        result.notes.append("The archive copy is a searchable PDF, but could not be converted to PDF/A.")

    ocr_texts = sidecar.read_text(errors="replace").split("\f") if sidecar.exists() else []
    stats_by_page = _hocr_stats(tmp)
    page_count = len(layer) or max(len(pdf_page_texts(output)), 1)

    for index in range(page_count):
        page_no = index + 1
        ocr_text = ocr_texts[index].strip("\n") if index < len(ocr_texts) else ""
        skipped = bool(SKIPPED.search(ocr_text))
        if index < len(layer) and layer_ok[index] and not force_ocr or skipped:
            text = layer[index] if index < len(layer) else ""
            result.pages.append(PageResult(page_no, text, None, "text_layer"))
            continue
        stats = stats_by_page.get(page_no)
        if stats is None or (stats.words == 0 and ocr_text.strip()):
            stats = tesseract_stats(output, page_no, workdir, settings) if ocr_text.strip() else WordStats()
        ink = ink_fraction(output, page_no, workdir) if stats.words == 0 else None
        result.pages.append(PageResult(page_no, ocr_text, stats.mean, "tesseract", word_count=stats.words,
                                       handwritten=looks_handwritten(stats, ink)))

    shutil.rmtree(tmp, ignore_errors=True)
    return result
