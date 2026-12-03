"""Semantic version for this build. Git tags use the same number with a leading v."""

from __future__ import annotations

__version__ = "0.4.0"


def parse_version(value: str) -> tuple[int, int, int] | None:
    """Parse ``1.2.3`` or ``v1.2.3``. Pre-release and build suffixes are ignored."""
    text = value.strip()
    if text[:1] in {"v", "V"}:
        text = text[1:]
    text = text.split("+", 1)[0].split("-", 1)[0]
    parts = text.split(".")
    if not parts or len(parts) > 3:
        return None
    numbers: list[int] = []
    for part in parts:
        if not part.isdigit():
            return None
        numbers.append(int(part))
    while len(numbers) < 3:
        numbers.append(0)
    return numbers[0], numbers[1], numbers[2]


def is_newer(candidate: str, current: str) -> bool:
    """True when ``candidate`` is a newer release than ``current``."""
    latest = parse_version(candidate)
    installed = parse_version(current)
    if latest is None or installed is None:
        return False
    return latest > installed
