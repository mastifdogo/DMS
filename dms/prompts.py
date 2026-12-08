"""Versioned prompt files: prompts/<name>.v<N>.md. The highest version is used,
and its number is recorded with every API call made with it."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import get_settings


@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    text: str

    @property
    def label(self) -> str:
        return f"{self.name}.v{self.version}"


@lru_cache(maxsize=32)
def _load(directory: str, name: str) -> Prompt:
    best: tuple[int, Path] | None = None
    for path in Path(directory).glob(f"{name}.v*.md"):
        match = re.fullmatch(rf"{re.escape(name)}\.v(\d+)\.md", path.name)
        if match and (best is None or int(match.group(1)) > best[0]):
            best = (int(match.group(1)), path)
    if best is None:
        raise FileNotFoundError(f"no prompt file {name}.v*.md in {directory}")
    return Prompt(name=name, version=best[0], text=best[1].read_text().strip())


def load(name: str) -> Prompt:
    return _load(str(get_settings().prompts_dir), name)
