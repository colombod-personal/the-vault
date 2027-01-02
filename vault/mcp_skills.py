"""The MCP Skills extension (SEP-2640, ``io.modelcontextprotocol/skills``): the skills in ``skills/`` served over MCP.

Every file of a skill is a resource ``skill://<name>/<path>``; ``skills/list`` and ``skills/get`` answer with the frontmatter as
written and a SHA-256 digest and size per file. A host refuses a file whose bytes differ, so digest, size and ``resources/read``
all come from the same bytes, read once per process. The skills are instructions about the tools: no person's data is in them.
"""

from __future__ import annotations

import hashlib
import mimetypes
from functools import lru_cache
from pathlib import Path

import yaml

EXTENSION = "io.modelcontextprotocol/skills"
SCHEME = "skill://"
ROOT = Path(__file__).resolve().parent.parent / "skills"


def _frontmatter(text: str) -> dict:
    head, front, _ = text.split("---\n", 2)
    if head:
        raise ValueError("SKILL.md must begin with its frontmatter")
    return yaml.safe_load(front)


def _mime(path: Path) -> str:
    return "text/markdown" if path.suffix == ".md" else mimetypes.guess_type(path.name)[0] or "text/plain"


@lru_cache(maxsize=1)
def _load() -> tuple[dict, dict]:
    """(``skills/list`` entries by the URI of their SKILL.md, file contents by URI)."""
    entries: dict[str, dict] = {}
    files: dict[str, dict] = {}
    for skill in sorted(ROOT.glob("*/SKILL.md")):
        folder = skill.parent
        resources = []
        for path in sorted(p for p in folder.rglob("*") if p.is_file() and not p.name.startswith(".")):
            data = path.read_bytes()
            uri = f"{SCHEME}{folder.name}/{path.relative_to(folder).as_posix()}"
            files[uri] = {"uri": uri, "mimeType": _mime(path), "text": data.decode("utf-8")}
            resources.append({"uri": uri, "digest": "sha256:" + hashlib.sha256(data).hexdigest(), "size": len(data)})
        main = f"{SCHEME}{folder.name}/SKILL.md"
        entries[main] = {"uri": main, "frontmatter": _frontmatter(files[main]["text"]), "resources": resources}
    return entries, files


def listing() -> list[dict]:
    return list(_load()[0].values())


def entry(uri: object) -> dict | None:
    return _load()[0].get(uri) if isinstance(uri, str) else None


def read(uri: object) -> dict | None:
    """The ``resources/read`` result for a skill file, or None. Only the files found under ``skills/`` can be named."""
    found = _load()[1].get(uri) if isinstance(uri, str) else None
    return {"contents": [found]} if found else None
