"""Paths that file tools never return, whatever a repository configures."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List

from scribe_mcp.config.settings import settings

DEFAULT_DENYLIST = (
    ".env",
    ".env.*",
    "runtime.env",
    "/run/secrets",
    ".git/",
    ".scribe/registry/",
    "~/.ssh",
    "/etc",
    "/proc",
    "/sys",
)


# .env.example, .env.production.sample and the like name settings and hold no values.
_TEMPLATE_NAME = re.compile(r"\.env(\..+)?\.(example|sample|template)")


def _is_template(path: str) -> bool:
    *parents, name = path.replace("\\", "/").split("/")
    return bool(_TEMPLATE_NAME.fullmatch(name)) and not any(
        part == ".env" or part.startswith(".env.") for part in parents
    )


def denylist(path: str, extra: Iterable[str] = ()) -> List[str]:
    """The entries to check ``path`` against: built-in, extra and the token file.

    Pass a resolved path, so that a link is judged by where it leads.
    """
    built_in = DEFAULT_DENYLIST
    if _is_template(path):
        built_in = tuple(entry for entry in built_in if entry not in (".env", ".env.*"))
    entries = [*built_in, *extra]
    token_file = settings.transport_token_file
    if token_file:
        path = Path(token_file).expanduser()
        entries += [str(path.absolute()), str(path.resolve())]
    return entries
