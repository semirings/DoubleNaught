"""Model cache for the Load Model node: ``/models``.

Load Model takes one *source* (a Hugging Face id or URL, or a path on disk) and
turns it into a local model the rest of the workflow can use. This module is the
cache behind it.

    GET  /models/cache    -> every entry the node has resolved
    POST /models/check    -> is this source cached? if not, how big is the download?
    POST /models/resolve  -> use the cache; download only when ``download`` is true
    POST /models/forget   -> drop an entry from the index (files only if asked)

Rules (see ``frontend/UX_UI/LOAD_MODEL.md``):

* **Hit** (cached, or the file exists): free, returned at once.
* **Miss on Hugging Face**: nothing is fetched unless the request says
  ``download: true``. Without it the answer is ``needs_download`` plus the size,
  so the UI can ask first. This is the "nothing with a cost runs without an
  explicit Execute" rule.
* **Files on disk are never copied.** The index records the path; if the file has
  moved the entry reports ``missing``.
* **Hugging Face's own cache is the store**, so models already downloaded count
  as hits. ``model_cache.json`` in ``storage/`` is only an index of what the node
  has resolved. Deleting files is never the default: ``forget`` removes the index
  entry, and removes files only with ``deleteFiles: true`` for a Hugging Face
  entry. A user-supplied path is never deleted.

``id@revision`` pins a revision (default ``main``). A gated model needs a token in
``HF_TOKEN`` (or ``HUGGING_FACE_HUB_TOKEN``); the token is never stored or echoed.

There is no login on this backend: private network only, like the rest of it.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException

from .models import CamelModel
from .workflows_router import storage_root

INDEX_NAME = "model_cache.json"

_HF_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_REVISION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_HF_URL = re.compile(
    r"^https?://(?:www\.)?huggingface\.co/"
    r"(?P<repo>[^/\s]+/[^/\s?#]+)(?:/(?:tree|blob|resolve)/(?P<rev>[^/\s?#]+))?",
)

router = APIRouter(prefix="/models", tags=["models"])
_lock = threading.Lock()


class SourceError(ValueError):
    """The source text is neither a Hugging Face id/URL nor a usable path."""


@dataclass(frozen=True)
class Source:
    kind: str  # "hf" | "file"
    key: str  # canonical: "org/name@rev" or an absolute path
    repo: str = ""
    revision: str = "main"
    path: str = ""


def parse_source(text: str) -> Source:
    """Canonicalise what the user typed.

    Accepts ``org/name``, ``org/name@rev``, a ``huggingface.co`` URL (with an
    optional ``/tree/<rev>``), or an absolute / ``~`` path.
    """
    s = (text or "").strip()
    if not s:
        raise SourceError("the source is empty")
    if s.startswith(("/", "~")):
        p = Path(s).expanduser()
        return Source("file", str(p), path=str(p))
    m = _HF_URL.match(s)
    if m:
        repo, rev = m.group("repo"), m.group("rev") or "main"
    else:
        repo, _, rev = s.partition("@")
        rev = rev or "main"
    if not _HF_ID.match(repo):
        raise SourceError(
            f'"{s}" is not a Hugging Face id (org/name), a huggingface.co URL, or an absolute path'
        )
    if not _REVISION.match(rev) or ".." in rev:
        raise SourceError(f'"{rev}" is not a valid revision')
    return Source("hf", f"{repo}@{rev}", repo=repo, revision=rev)


# --- Hugging Face access, isolated so tests can replace it --------------------


def _token() -> Optional[str]:
    return os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")


class _Hub:
    """The only place that touches huggingface_hub."""

    def cached_path(self, repo: str, revision: str) -> Optional[str]:
        from huggingface_hub import snapshot_download

        try:
            return snapshot_download(repo, revision=revision, local_files_only=True)
        except Exception:
            return None

    def size_bytes(self, repo: str, revision: str) -> Optional[int]:
        from huggingface_hub import HfApi

        info = HfApi().model_info(
            repo, revision=revision, files_metadata=True, token=_token()
        )
        return sum(f.size or 0 for f in (info.siblings or []))

    def download(self, repo: str, revision: str) -> str:
        from huggingface_hub import snapshot_download

        return snapshot_download(repo, revision=revision, token=_token())

    def delete(self, repo: str, revision: str) -> int:
        """Remove one cached revision; returns bytes freed."""
        from huggingface_hub import scan_cache_dir

        info = scan_cache_dir()
        hashes = [
            r.commit_hash
            for repo_info in info.repos
            if repo_info.repo_id == repo and repo_info.repo_type == "model"
            for r in repo_info.revisions
            if revision in r.refs or r.commit_hash == revision
        ]
        if not hashes:
            return 0
        strategy = info.delete_revisions(*hashes)
        strategy.execute()
        return strategy.expected_freed_size


hub = _Hub()


# --- index --------------------------------------------------------------------


def get_index_path() -> Path:
    """The index file; overridden in tests."""
    return storage_root() / INDEX_NAME


def _read_index() -> dict[str, dict]:
    p = get_index_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_index(index: dict[str, dict]) -> None:
    p = get_index_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def _detect_format(path: str) -> str:
    p = Path(path)
    if p.is_file():
        return p.suffix.lstrip(".").lower() or "file"
    names = [f.name for f in p.rglob("*") if f.is_file()] if p.is_dir() else []
    for ext, fmt in ((".gguf", "gguf"), (".safetensors", "safetensors"), (".bin", "pytorch")):
        if any(n.endswith(ext) for n in names):
            return fmt
    return "directory" if p.is_dir() else "unknown"


def _disk_size(path: str) -> int:
    p = Path(path)
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else 0


def _entry(src: Source, path: str, status: str) -> dict:
    return {
        "key": src.key,
        "kind": src.kind,
        "source": src.repo or src.path,
        "revision": src.revision if src.kind == "hf" else "",
        "path": path,
        "format": _detect_format(path),
        "sizeBytes": _disk_size(path),
        "status": status,
        "cachedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# --- core operations ----------------------------------------------------------


def lookup(src: Source) -> Optional[str]:
    """The local path if [src] is already usable, else ``None``. Free."""
    if src.kind == "file":
        return src.path if Path(src.path).exists() else None
    return hub.cached_path(src.repo, src.revision)


def check(src: Source) -> dict:
    path = lookup(src)
    if path:
        return {"key": src.key, "status": "cached", "path": path, "sizeBytes": _disk_size(path)}
    if src.kind == "file":
        return {"key": src.key, "status": "missing", "path": src.path, "sizeBytes": 0}
    try:
        size = hub.size_bytes(src.repo, src.revision)
    except Exception as exc:  # unknown repo, gated without a token, offline
        raise HTTPException(status_code=502, detail=f"cannot read {src.repo}: {exc}") from exc
    return {"key": src.key, "status": "needs_download", "path": "", "sizeBytes": size}


def resolve(src: Source, download: bool) -> dict:
    path = lookup(src)
    status = "cached"
    if not path:
        if src.kind == "file":
            raise HTTPException(status_code=404, detail=f"no such file or folder: {src.path}")
        if not download:
            return check(src)
        try:
            path = hub.download(src.repo, src.revision)
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"download of {src.repo} failed: {exc}"
            ) from exc
        status = "downloaded"
    entry = _entry(src, path, status)
    with _lock:
        index = _read_index()
        index[src.key] = entry
        _write_index(index)
    return entry


def list_entries() -> list[dict]:
    """Index entries, each re-checked so a moved or deleted model shows ``missing``."""
    out = []
    for e in _read_index().values():
        e = dict(e)
        if not (e.get("path") and Path(e["path"]).exists()):
            e["status"] = "missing"
        else:
            e["status"] = "cached"
        out.append(e)
    return sorted(out, key=lambda e: e["key"])


def forget(src: Source, delete_files: bool) -> dict:
    freed = 0
    with _lock:
        index = _read_index()
        existed = index.pop(src.key, None) is not None
        _write_index(index)
    if delete_files and src.kind == "hf":
        freed = hub.delete(src.repo, src.revision)
    return {"key": src.key, "forgotten": existed, "freedBytes": freed}


# --- routes -------------------------------------------------------------------


class SourceRequest(CamelModel):
    source: str


class ResolveRequest(SourceRequest):
    download: bool = False


class ForgetRequest(SourceRequest):
    delete_files: bool = False


def _parse(text: str) -> Source:
    try:
        return parse_source(text)
    except SourceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/cache")
def get_cache() -> dict:
    return {"entries": list_entries()}


@router.post("/check")
def post_check(req: SourceRequest) -> dict:
    return check(_parse(req.source))


@router.post("/resolve")
def post_resolve(req: ResolveRequest) -> dict:
    return resolve(_parse(req.source), req.download)


@router.post("/forget")
def post_forget(req: ForgetRequest) -> dict:
    return forget(_parse(req.source), req.delete_files)
