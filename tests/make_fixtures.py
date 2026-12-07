"""Regenerates tests/fixtures. The files are committed; run this only to change them.

    python tests/make_fixtures.py
"""

from __future__ import annotations

import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).parent / "fixtures"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"  # has the accented letters

TYPED = [
    "Riverside Water Company",
    "Invoice number 48213",
    "Date: 14 March 2024",
    "",
    "Dear customer,",
    "Your quarterly water charge is 87.40 euros.",
    "Payment is due before the end of April.",
    "Reference: RWC-2024-0931",
    "",
    "Facture trimestrielle pour la période de janvier à mars.",
]

PHOTO = [
    "Garage Lemoine",
    "Receipt for brake service",
    "Total paid: 312.50 euros",
    "Thank you for your visit",
    "Odometer reading 84213 kilometres",
]

NOTE = [
    "Call the plumber Tuesday",
    "about the kitchen tap",
    "ask for a quote",
]


def render(lines: list[str], size=(2480, 3508), font_size=64, margin=220, spacing=1.7) -> Image.Image:
    """Black text on a white A4 page at 300 DPI, as an image (no text layer)."""
    page = Image.new("L", size, 255)
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype(FONT, font_size)
    y = margin
    for line in lines:
        draw.text((margin, y), line, font=font, fill=0)
        y += int(font_size * spacing)
    return page


def typed_pdf() -> None:
    render(TYPED).save(OUT / "typed_scan.pdf", "PDF", resolution=300)


def skewed_photo() -> None:
    random.seed(7)
    page = render(PHOTO, size=(1800, 1400), font_size=60, margin=160).convert("RGB")
    page = page.rotate(6, resample=Image.BICUBIC, expand=True, fillcolor=(235, 232, 225))
    # Uneven light and a little blur, as from a phone held over a desk.
    shade = Image.linear_gradient("L").resize(page.size).point(lambda v: 200 + v // 5)
    page = Image.composite(page, Image.new("RGB", page.size, (150, 150, 150)), shade)
    page = page.filter(ImageFilter.GaussianBlur(0.8))
    page.save(OUT / "skewed_photo.jpg", "JPEG", quality=80)  # no DPI, like a phone photo


def handwritten_note() -> None:
    """Not real handwriting (no handwriting font to rely on): wobbly, uneven
    strokes that Tesseract reads badly, which is what the tests need."""
    random.seed(11)
    page = Image.new("L", (1600, 1100), 250)
    y = 150
    for line in NOTE:
        x = 140 + random.randint(-20, 40)
        for ch in line:
            size = random.randint(74, 96)
            glyph = Image.new("L", (size * 2, size * 2), 0)
            ImageDraw.Draw(glyph).text((size // 2, size // 3), ch, font=ImageFont.load_default(size=size), fill=255)
            glyph = glyph.transform(
                glyph.size, Image.AFFINE,
                (1, random.uniform(0.25, 0.6), -size * 0.4, random.uniform(-0.12, 0.12), 1, 0), Image.BICUBIC,
            ).rotate(random.uniform(-14, 14), resample=Image.BICUBIC)
            glyph = glyph.filter(ImageFilter.MaxFilter(3)) if random.random() < 0.5 else glyph
            page.paste(40, (x, y + random.randint(-14, 14)), glyph)
            x += int(size * random.uniform(0.42, 0.62)) if ch != " " else int(size * 0.5)
        y += 260
    page.filter(ImageFilter.GaussianBlur(1.2)).save(OUT / "handwritten_note.png", "PNG")


def text_layer_pdf() -> None:
    """A two-page PDF with real text, written by hand so no PDF library is needed."""
    pages_text = [
        ["Lease agreement", "Between Marta Oliveira and Northgate Housing", "Monthly rent 950 euros",
         "Signed on 2 September 2023"],
        ["Appendix: inventory", "One refrigerator, one washing machine", "Keys handed over: three"],
    ]
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_id = len(objects) + 1 + 2 * len(pages_text)
    kids = []
    for lines in pages_text:
        stream = "BT /F1 14 Tf 72 760 Td 20 TL\n" + "\n".join(f"({line}) Tj T*" for line in lines) + "\nET"
        data = stream.encode("latin-1")
        content = add(b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream")
        kids.append(add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 595 842] /Contents %d 0 R"
            b" /Resources << /Font << /F1 %d 0 R >> >> >>" % (pages_id, content, font)
        ))
    add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % k for k in kids), len(kids)))
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, catalog, xref)
    (OUT / "text_layer.pdf").write_bytes(bytes(out))


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    typed_pdf()
    skewed_photo()
    handwritten_note()
    text_layer_pdf()
    for path in sorted(OUT.iterdir()):
        print(f"{path.name}: {path.stat().st_size} bytes")
