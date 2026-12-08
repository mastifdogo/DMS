"""Settings, read from the environment (and the env file the service uses)."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

DEFAULT_ENV_FILE = "/etc/docwiki/docwiki.env"


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines the way systemd's EnvironmentFile= does (simply)."""
    values: dict[str, str] = {}
    try:
        text = path.read_text()
    except (FileNotFoundError, PermissionError, IsADirectoryError):
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _default_prompts_dir() -> Path:
    installed = Path("/opt/docwiki/prompts")
    source = Path(__file__).resolve().parent.parent / "prompts"
    return source if source.is_dir() else installed


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_path: Path
    work_dir: Path
    env_file: Path
    port: int
    behind_caddy: bool
    tls_names: tuple[str, ...]
    caddy_dir: Path
    secret_key: str = field(repr=False)
    secret_key_is_ephemeral: bool
    auth_enabled: bool
    require_mount: bool
    ocr_langs: str
    ocr_timeout: int
    ocr_jobs: int
    ocr_clean: bool
    ocr_optimize: int
    confidence_threshold: float
    poll_interval: int
    stable_seconds: int
    max_upload_mb: int
    anthropic_api_key: str = field(repr=False)  # never printed or logged
    model_fast: str
    model_strong: str
    effort_fast: str
    effort_strong: str
    monthly_spend_cap_usd: float
    price_overrides: str
    claude_fallbacks: bool
    escalate_max_pages: int
    enrich_max_chars: int
    ask_max_documents: int
    ask_chars_per_document: int
    ask_deep_chars_per_document: int
    ask_expand: bool
    summary_chars_per_document: int
    prompts_dir: Path

    @property
    def consume_dir(self) -> Path:
        return self.data_dir / "consume"

    @property
    def originals_dir(self) -> Path:
        return self.data_dir / "originals"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def languages(self) -> list[str]:
        return [lang for lang in self.ocr_langs.split("+") if lang]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    env_file = Path(os.environ.get("DOCWIKI_ENV_FILE", DEFAULT_ENV_FILE))
    env = _read_env_file(env_file)
    env.update(os.environ)  # the real environment wins over the file

    def get(name: str, default: str) -> str:
        value = env.get(name, "")
        return value if value != "" else default

    secret = get("DOCWIKI_SECRET_KEY", "")
    ephemeral = not secret
    if ephemeral:
        # Fine for a local run: sessions simply end when the process restarts.
        secret = secrets.token_urlsafe(32)

    return Settings(
        data_dir=Path(get("DOCWIKI_DATA_DIR", "/data")),
        db_path=Path(get("DOCWIKI_DB_PATH", "/var/lib/docwiki/docwiki.db")),
        work_dir=Path(get("DOCWIKI_WORK_DIR", "/var/tmp/docwiki")),
        env_file=env_file,
        port=int(get("DOCWIKI_PORT", "8080")),
        # 1 (the default, and what the container has): the app is only reached
        # through Caddy, over HTTPS. 0 is for running it on your own machine.
        behind_caddy=_bool(get("DOCWIKI_BEHIND_CADDY", "1")),
        tls_names=tuple(get("TLS_NAMES", "").replace(",", " ").split()),
        caddy_dir=Path(get("DOCWIKI_CADDY_DIR", "/etc/caddy/docwiki")),
        secret_key=secret,
        secret_key_is_ephemeral=ephemeral,
        auth_enabled=not _bool(get("DOCWIKI_AUTH_DISABLED", "0")),
        require_mount=_bool(get("DOCWIKI_REQUIRE_MOUNT", "0")),
        ocr_langs=get("DOCWIKI_OCR_LANGS", "eng+fra"),
        ocr_timeout=int(get("DOCWIKI_OCR_TIMEOUT", "1800")),
        ocr_jobs=int(get("DOCWIKI_OCR_JOBS", "2")),
        ocr_clean=_bool(get("DOCWIKI_OCR_CLEAN", "0")),
        ocr_optimize=int(get("DOCWIKI_OCR_OPTIMIZE", "1")),
        confidence_threshold=float(get("DOCWIKI_CONFIDENCE_THRESHOLD", "70")),
        poll_interval=int(get("DOCWIKI_POLL_INTERVAL", "30")),
        stable_seconds=int(get("DOCWIKI_STABLE_SECONDS", "10")),
        max_upload_mb=int(get("DOCWIKI_MAX_UPLOAD_MB", "200")),
        anthropic_api_key=get("ANTHROPIC_API_KEY", "").strip(),
        model_fast=get("DOCWIKI_MODEL_FAST", "claude-haiku-5-5"),
        model_strong=get("DOCWIKI_MODEL_STRONG", "claude-sonnet-5-5"),
        effort_fast=get("DOCWIKI_EFFORT_FAST", "low"),
        effort_strong=get("DOCWIKI_EFFORT_STRONG", "medium"),
        monthly_spend_cap_usd=float(get("DOCWIKI_MONTHLY_SPEND_CAP_USD", "10")),
        price_overrides=get("DOCWIKI_PRICE_OVERRIDES", ""),
        claude_fallbacks=_bool(get("DOCWIKI_CLAUDE_FALLBACKS", "1")),
        escalate_max_pages=int(get("DOCWIKI_ESCALATE_MAX_PAGES", "30")),
        enrich_max_chars=int(get("DOCWIKI_ENRICH_MAX_CHARS", "300000")),
        ask_max_documents=max(1, int(get("DOCWIKI_ASK_MAX_DOCUMENTS", "8"))),
        ask_chars_per_document=max(1000, int(get("DOCWIKI_ASK_CHARS_PER_DOCUMENT", "12000"))),
        ask_deep_chars_per_document=int(get("DOCWIKI_ASK_DEEP_CHARS_PER_DOCUMENT", "60000")),
        ask_expand=_bool(get("DOCWIKI_ASK_EXPAND", "1")),
        summary_chars_per_document=max(0, int(get("DOCWIKI_SUMMARY_CHARS_PER_DOCUMENT", "6000"))),
        prompts_dir=Path(get("DOCWIKI_PROMPTS_DIR", str(_default_prompts_dir()))),
    )


def reset_settings() -> None:
    """Forget cached settings (tests change the environment between cases)."""
    get_settings.cache_clear()
