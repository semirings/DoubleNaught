"""A small, confined JSON file store: ``/store``.

DoubleNaught's front end keeps its own state (saved workflows, the inventory and
model catalogs, the category set, review sessions) as JSON files under
``storage/``. On macOS the Flutter app reads and writes those files directly. A
browser cannot, so the web build goes through this router instead and the backend
does the file I/O on its behalf. Both paths address the same files, which is why
the Dart side can switch between them without changing what is on disk.

    GET    /store?prefix=workflows   -> {"prefix": "workflows", "files": ["a.json", ...]}
    GET    /store/<path>.json        -> the file's text            (404 when absent)
    PUT    /store/<path>.json        -> write the request body     (parents are created)
    DELETE /store/<path>.json        -> {"deleted": true}          (404 when absent)

This is a file *write* endpoint, so what it accepts is deliberately narrow:

* **Only ``.json`` files**, and only as plain text. It cannot be used to place a
  script or any other kind of file.
* **Every path segment** must match :data:`SEGMENT`: letters, digits, ``.``, ``-``,
  ``_``, no leading dot. No ``..``, no empty segment, no separators inside one.
* **The resolved path must stay inside the storage root.** The segment check
  rejects the obvious traversal; the containment check, which resolves symlinks,
  catches anything it misses.
* **Size is capped** at :data:`MAX_BYTES`, and the body must be valid UTF-8.

Writes are atomic (a temp file, then a rename), so a reader never sees half a file.

There is no login on this backend. It is meant for a private network (loopback,
or a VPN that only your own devices can reach); do not expose it to the internet.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse

from .workflows_router import storage_root

#: One path segment: letters, digits, dot, dash, underscore; the first character
#: may not be a dot, which rules out hidden files and the first half of ``..``.
SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")

#: Upper bound on one stored file. The largest thing kept here today is an
#: inventory or model catalog, well under this.
MAX_BYTES = 8 * 1024 * 1024

#: Only this suffix is ever read, written, listed or deleted.
SUFFIX = ".json"

router = APIRouter(prefix="/store", tags=["store"])


def get_store_root() -> Path:
    """The directory the store is confined to; overridden in tests."""
    return storage_root()


def _segments(path: str) -> list[str]:
    """Split a relative path into validated segments.

    Raises:
        ValueError: the path is empty, has an empty or invalid segment, or is
            absolute (an empty first segment).
    """
    parts = path.split("/")
    if not path or any(not SEGMENT.match(p) for p in parts):
        raise ValueError(f"not a valid store path: {path!r}")
    return parts


def _contained(root: Path, candidate: Path) -> Path:
    """[candidate] resolved, if it is still inside [root]; otherwise ValueError."""
    resolved = candidate.resolve()
    base = root.resolve()
    if base != resolved and base not in resolved.parents:
        raise ValueError("path escapes the storage root")
    return resolved


def resolve_file(root: Path, path: str) -> Path:
    """Absolute path of the JSON file at [path] under [root]."""
    parts = _segments(path)
    if not parts[-1].endswith(SUFFIX) or parts[-1] == SUFFIX:
        raise ValueError(f"only {SUFFIX} files are stored: {path!r}")
    return _contained(root, root.joinpath(*parts))


def resolve_dir(root: Path, prefix: str) -> Path:
    """Absolute path of the directory at [prefix] under [root] ('' is the root)."""
    if prefix == "":
        return _contained(root, root)
    return _contained(root, root.joinpath(*_segments(prefix)))


def _bad(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.get("")
async def list_files(prefix: str = "", root: Path = Depends(get_store_root)) -> dict:
    """Names of the ``.json`` files directly inside [prefix] (not recursive)."""
    try:
        directory = resolve_dir(root, prefix)
    except ValueError as exc:
        raise _bad(exc) from exc
    files: list[str] = []
    if directory.is_dir():
        files = sorted(
            p.name
            for p in directory.iterdir()
            if p.is_file() and p.name.endswith(SUFFIX) and not p.name.startswith(".")
        )
    return {"prefix": prefix, "files": files}


@router.get("/{path:path}", response_class=PlainTextResponse)
async def read_file(path: str, root: Path = Depends(get_store_root)) -> PlainTextResponse:
    """The text of the file at [path]."""
    try:
        target = resolve_file(root, path)
    except ValueError as exc:
        raise _bad(exc) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"no such file: {path!r}")
    return PlainTextResponse(target.read_text(encoding="utf-8"))


@router.put("/{path:path}")
async def write_file(
    path: str, request: Request, root: Path = Depends(get_store_root)
) -> dict:
    """Create or overwrite the file at [path] with the request body."""
    try:
        target = resolve_file(root, path)
    except ValueError as exc:
        raise _bad(exc) from exc

    body = await request.body()
    if len(body) > MAX_BYTES:
        raise HTTPException(
            status_code=413, detail=f"file is larger than {MAX_BYTES} bytes"
        )
    try:
        body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="body is not valid UTF-8") from exc

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # Re-check after creating the parents: a symlink made in between must
        # not carry the write outside the root.
        target = resolve_file(root, path)
        temp = target.with_name(target.name + ".tmp")
        temp.write_bytes(body)
        os.replace(temp, target)
    except ValueError as exc:
        raise _bad(exc) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"could not write {path!r}: {exc}"
        ) from exc
    return {"path": path, "bytes": len(body)}


@router.delete("/{path:path}")
async def delete_file(path: str, root: Path = Depends(get_store_root)) -> dict:
    """Remove the file at [path]."""
    try:
        target = resolve_file(root, path)
    except ValueError as exc:
        raise _bad(exc) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"no such file: {path!r}")
    try:
        target.unlink()
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"could not delete {path!r}: {exc}"
        ) from exc
    return {"deleted": True}
