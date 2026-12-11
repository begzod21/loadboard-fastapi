"""Load the shared model bundle from disk.

The price process keeps one model in memory per pointer target: training writes a new
version and flips ``current``, and the next ``load_current`` call picks it up.
"""

from __future__ import annotations

from pathlib import Path

from .pricer import IncompatibleModel, Pricer

_CACHE: dict[str, Pricer] = {}


def model_version(models_dir: Path) -> str | None:
    pointer = models_dir / "current"
    return pointer.read_text().strip() if pointer.exists() else None


def load_current(models_dir: Path) -> Pricer | None:
    """Current model or None when nothing has been trained yet."""
    version = model_version(models_dir)
    if version is None:
        return None
    directory = models_dir / version
    key = str(directory)
    if key not in _CACHE:
        _CACHE[key] = Pricer.load(directory)
    return _CACHE[key]


def clear_cache() -> None:
    _CACHE.clear()


__all__ = ["IncompatibleModel", "clear_cache", "load_current", "model_version"]