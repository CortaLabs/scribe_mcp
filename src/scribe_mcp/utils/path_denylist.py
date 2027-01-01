"""Path rules shared by the file tools."""

from __future__ import annotations

import os


def is_folder_rule(pattern: str) -> bool:
    """Whether a rule names one place on this computer, like ``/etc`` or ``~/x``."""
    return pattern.startswith(("/", "~")) and not any(char in pattern for char in "*?[")


def matches_folder_rule(path: str, pattern: str) -> bool:
    """Whether ``path`` is that place or lies below it. A relative path never is."""
    path = path.replace("\\", "/")
    place = os.path.expanduser(pattern)
    for root in {place, os.path.realpath(place)}:
        root = root.replace("\\", "/").rstrip("/")
        if path == root or path.startswith(f"{root}/"):
            return True
    return False
