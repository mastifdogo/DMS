"""Settings, read from the environment (and the env file the service uses)."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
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


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_path: Path
    work_dir: Path
    env_file: Path
    host: str
    port: int
    secret_key: str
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
    anthropic_api_key: str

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
        host=get("DOCWIKI_HOST", "0.0.0.0"),
        port=int(get("DOCWIKI_PORT", "8080")),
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
        anthropic_api_key=get("ANTHROPIC_API_KEY", ""),
    )


def reset_settings() -> None:
    """Forget cached settings (tests change the environment between cases)."""
    get_settings.cache_clear()
