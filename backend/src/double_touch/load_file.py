"""Load File node execution logic.

Loads files and auto-detects Associative Arrays based on schema metadata tags or
column patterns.

Three families of input:

* **Structured** — .parquet, .arrow, .json, .csv — reconstructed as an AA where
  the shape allows (see ``_load_csv`` for the CSV conventions).
* **Plain text** — .txt, .jl, .md — returned verbatim as ``{"text": ...}`` with no
  AA, for a downstream node (a prompt, an LLM dispatch) to read. The set matches
  the Load File node's own ``allowedExtensions``, so anything the picker accepts
  is something this loader can answer.
* **Binary images** — .png, .jpg, .jpeg, .webp, .bmp, .gif, .tif, .tiff — preserved
  as base64 in an AA with metadata columns (path, format, dimensions) for nodes like
  SegForge that need to locate and identify image sources.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional
import glob
import zipfile
import tempfile
import urllib.parse
import urllib.request

import pyarrow as pa
import pyarrow.parquet as pq
import yaml

from .io_support import IOSupport
from .models import AssocArray
from .save_file import (
    load_parquet_with_auto_detect,
    _build_assoc_array,
    _is_null_cell,
    _table_to_aa,
    _wide_table_to_aa,
)

_log = logging.getLogger("double_touch.load_file")

# A folder holding any of these is a codebase, so a stray .parquet in it must not
# replace the per-file listing that Function Extraction reads.
SOURCE_SUFFIXES = {
    ".jl", ".py", ".dart", ".rs", ".c", ".h", ".cpp", ".js", ".ts", ".go",
    ".java", ".swift",
}

# Directory names skipped outright, on top of every dotted directory (.git, etc.)
SKIP_DIRS = {"deps", "node_modules", "target", ".git"}

# The Flutter node names its schema modes with a Dart enum, so it sends the
# camelCase spelling on the wire. Accept both rather than silently falling
# through to "auto" for every explicit mode the user picks.
_SCHEMA_MODE_ALIASES = {"forceAa": "force_aa", "rawTable": "raw_table"}

# Extensions read as plain text. Kept in step with `allowedExtensions` in
# `frontend/lib/widgets/nodes/implementations/load_file_node.dart`: the
# picker and the loader agreeing is what keeps a selectable file loadable.
TEXT_SUFFIXES = (".txt", ".jl", ".md")

# Image formats — preserved as binary base64, not text.
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff")


def load_file(file_path: str, schema_mode: str = "auto") -> tuple[Optional[AssocArray], Optional[dict]]:
    """Load a file, remote URL, directory, or glob pattern, and parse into an AssocArray.

    Handles 'file://' and 'http://' / 'https://' URLs (unpacking .zip files to temp directories).
    Performs directory walking or glob pattern expansion.
    Returns (AssocArray, raw_representation).
    """
    # 1. Parse URL/File Path
    parsed = IOSupport.parse_url(file_path)
    temp_dir = None

    if parsed.scheme in ("file", ""):
        # standard local file or unquoted file:// path
        path_str = urllib.parse.unquote(parsed.path)
        resolved_path = Path(path_str)
    elif parsed.scheme in ("http", "https"):
        # Remote download / unzip
        temp_dir_obj = tempfile.TemporaryDirectory(prefix="dn_dl_")
        temp_dir = temp_dir_obj
        temp_path = Path(temp_dir_obj.name)
        filename = Path(parsed.path).name or "download.zip"
        download_target = temp_path / filename

        try:
            urllib.request.urlretrieve(file_path, str(download_target))
        except Exception as exc:
            temp_dir_obj.cleanup()
            raise ValueError(f"Failed to download remote file: {exc}")

        if download_target.suffix.lower() == ".zip":
            unpack_dir = temp_path / "unpacked"
            unpack_dir.mkdir(parents=True, exist_ok=True)
            try:
                with zipfile.ZipFile(download_target, "r") as zip_ref:
                    zip_ref.extractall(unpack_dir)
                resolved_path = unpack_dir
            except Exception as exc:
                temp_dir_obj.cleanup()
                raise ValueError(f"Failed to unpack zip: {exc}")
        else:
            resolved_path = download_target

    # 2. Check for Directory or Glob Expansion
    files = []
    # If the user passed a glob string pattern (or if resolved_path is a directory)
    if resolved_path.is_dir():
        # A LoRA run's own output directory (one `*.safetensors` beside its
        # `train.json` — see image_train.py's export()) is a special case: load
        # it as the single adapter row Image LoRA Trainer's own `lora` output
        # emits (`path` / `model` / `family`), not as one row per file. Without
        # this, the walk below would try to decode the (large, binary)
        # .safetensors as UTF-8 text, and the adapter would arrive with no
        # `family`, so Generate could never auto-pick Qwen vs Z-Image for it.
        adapter = _lora_adapter_in_dir(resolved_path)
        if adapter is not None:
            aa, data = _load_lora_adapter_dir(resolved_path, adapter)
            if temp_dir:
                temp_dir.cleanup()
            return aa, data

        # Likewise, a Collect Antelora output directory (a `metadata.jsonl`
        # beside the images - see image_train.py's read_captions()) is loaded
        # as the single summary row Collect Antelora's own `dataset` output
        # already emits (`path` / `images` / `pages`), not one row per file.
        # The trainer nodes' dataset port only ever reads a `path` column off
        # the first row (see firstValue() in vlm_trainer_node_widget.dart), so
        # without this special case Load File's generic per-file walk below -
        # one row per image/caption file, no `path` column at all - leaves
        # the dataset port looking empty and Execute stays disabled.
        if _collected_antelora_in_dir(resolved_path):
            aa, data = _load_collected_antelora_dir(resolved_path)
            if temp_dir:
                temp_dir.cleanup()
            return aa, data

        for p in resolved_path.rglob("*"):
            if p.is_file():
                # Filter out hidden or skipped directories
                relative = p.relative_to(resolved_path)
                if any(part.startswith(".") or part in SKIP_DIRS for part in relative.parts):
                    continue
                files.append(p)
        files = sorted(files)
    elif "*" in file_path or "?" in file_path or "[" in file_path:
        # Local glob pattern
        glob_matches = glob.glob(file_path, recursive=True)
        files = [Path(f) for f in glob_matches if Path(f).is_file()]
        files = sorted(files)
    else:
        # Single file
        if not resolved_path.exists():
            if temp_dir:
                temp_dir.cleanup()
            raise FileNotFoundError(f"File not found: {file_path}")
        files = [resolved_path]

    # A folder (or glob) of saved AAs, with no source code beside them, is one AA.
    if (
        (len(files) > 1 or resolved_path.is_dir())
        and _SCHEMA_MODE_ALIASES.get(schema_mode, schema_mode) != "raw_table"
        and not any(f.suffix.lower() in SOURCE_SUFFIXES for f in files)
    ):
        merged = _merge_parquet_aas(
            files,
            # A download is unpacked to a temp dir; name its rows by the URL.
            uri_for=(
                (lambda f: f"{file_path}/{f.relative_to(resolved_path).as_posix()}")
                if temp_dir and resolved_path.is_dir()
                else (lambda f: file_path)
                if temp_dir
                else (lambda f: f.absolute().as_uri())
            ),
        )
        if merged is not None:
            if temp_dir:
                temp_dir.cleanup()
            return merged

    # 3. Handle Multi-File AA Construction
    # If there is more than 1 file, or if the single target was expanded from a directory
    if len(files) > 1 or resolved_path.is_dir():
        rows: list[str] = []
        cols: list[str] = []
        vals: list[Union[str, int, float]] = []
        records = []
        
        for i, file_p in enumerate(files):
            row_key = f"file:{i:05d}"
            # Relative path to directory if directory loaded, else absolute path string
            if resolved_path.is_dir():
                file_path_str = str(file_p.relative_to(resolved_path))
            else:
                file_path_str = str(file_p)
                
            try:
                text = file_p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                text = ""
                
            ext = file_p.suffix.lower()
            try:
                size = file_p.stat().st_size
            except Exception:
                size = 0
                
            cols_list = ["row", "file_path", "text", "extension", "file_size"]
            vals_list = [row_key, file_path_str, text, ext, size]
            if resolved_path.is_dir():
                # `file_path` is relative to the directory, so on its own the
                # AA never says which directory it came from. Downstream nodes
                # (Collect Antelora) name their work after it.
                cols_list.append("source_dir")
                vals_list.append(str(resolved_path))
            
            for c, v in zip(cols_list, vals_list):
                rows.append(row_key)
                cols.append(c)
                vals.append(v)
                
            records.append({
                "row": row_key,
                "file_path": file_path_str,
                "text": text,
                "extension": ext,
                "file_size": size,
                **({"source_dir": str(resolved_path)} if resolved_path.is_dir() else {}),
            })
            
        # Clean up temporary directory if we are done with it
        if temp_dir:
            temp_dir.cleanup()
            
        aa = AssocArray(rows=rows, cols=cols, vals=vals)
        return aa, {"rows": records}

    if not files:
        if temp_dir:
            temp_dir.cleanup()
        raise FileNotFoundError(f"No files matched glob or directory walk: {file_path}")

    # 4. Handle Single File Loading
    single_file = files[0]
    schema_mode = _SCHEMA_MODE_ALIASES.get(schema_mode, schema_mode)
    suffix = single_file.suffix.lower()

    try:
        if suffix == ".parquet":
            aa, data = _load_parquet(single_file, schema_mode)
        elif suffix == ".arrow":
            aa, data = _load_arrow(single_file, schema_mode)
        elif suffix == ".json":
            aa, data = _load_json(single_file, schema_mode)
        elif suffix == ".csv":
            aa, data = _load_csv(single_file, schema_mode)
        elif suffix in TEXT_SUFFIXES:
            aa, data = _load_text(single_file, schema_mode)
        elif suffix in IMAGE_SUFFIXES:
            aa, data = _load_image(single_file, schema_mode)
        else:
            raise ValueError(f"Unsupported file format: {suffix}")
    finally:
        if temp_dir:
            temp_dir.cleanup()

    return aa, data


def _lora_adapter_in_dir(dir_path: Path) -> Optional[Path]:
    """The one ``*.safetensors`` file at the top of [dir_path], if it sits
    beside a ``train.json`` (local mflux runs — see ``image_train.py``'s
    ``export()``) or a ``config.yaml`` (Vertex AI / ai-toolkit cloud runs —
    see ``cloud_train.py``'s ``_CONFIG_TEMPLATE``) — the two shapes a LoRA
    run's output directory can take. ``None`` for anything else, including a
    directory with more than one ``.safetensors`` (ambiguous — we would not
    know which one the caller means) or none at all (not a run directory,
    just an ordinary one Load File should walk as usual).
    """
    if not (dir_path / "train.json").is_file() and not (dir_path / "config.yaml").is_file():
        return None
    candidates = [
        p for p in dir_path.iterdir()
        if p.is_file() and p.suffix.lower() == ".safetensors"
    ]
    return candidates[0] if len(candidates) == 1 else None


def _lora_model_from_run_config(dir_path: Path) -> str:
    """The trained-on model name out of whichever config this run directory
    has: ``train.json``'s flat ``model`` string (local mflux runs), or
    ``config.yaml``'s nested ai-toolkit shape, ``config.process[0].model``
    (``name_or_path``, falling back to ``arch`` — e.g. ``zimage`` for
    Tongyi-MAI/Z-Image-Turbo) for Vertex cloud runs. Empty string if neither
    file parses or has a model to report.
    """
    train_json = dir_path / "train.json"
    if train_json.is_file():
        try:
            config = json.loads(train_json.read_text())
        except Exception:
            return ""
        return str(config.get("model", ""))

    config_yaml = dir_path / "config.yaml"
    if config_yaml.is_file():
        try:
            doc = yaml.safe_load(config_yaml.read_text()) or {}
        except Exception:
            return ""
        try:
            process = doc["config"]["process"][0]
            model = process.get("model", {})
        except (KeyError, IndexError, TypeError, AttributeError):
            return ""
        return str(model.get("name_or_path") or model.get("arch") or "")

    return ""


def _load_lora_adapter_dir(dir_path: Path, safetensors_path: Path) -> tuple[AssocArray, dict]:
    """A LoRA run directory as the one-row adapter AA Image LoRA Trainer's own
    ``lora`` output already emits: ``path`` (the ``.safetensors``), ``model``
    (from the run's ``train.json`` or ``config.yaml``, whichever is present —
    see ``_lora_model_from_run_config``), ``family`` (``z-image`` or ``qwen``,
    inferred from ``model`` — empty when neither matches, so Generate falls
    back to its own toggle rather than guessing wrong).
    """
    model = _lora_model_from_run_config(dir_path)
    lower = model.lower()
    if "z-image" in lower or "zimage" in lower:
        family = "z-image"
    elif "qwen" in lower:
        family = "qwen"
    else:
        family = ""

    raw = {"path": str(safetensors_path), "model": model, "family": family}
    return (
        AssocArray(
            rows=["0", "0", "0"],
            cols=["path", "model", "family"],
            vals=[str(safetensors_path), model, family],
        ),
        raw,
    )


def _collected_antelora_in_dir(dir_path: Path) -> bool:
    """True for a Collect Antelora output directory: it always writes a
    ``metadata.jsonl`` alongside the images (one JSON row per image, with
    ``file_name``/``text`` - see ``image_train.py``'s ``read_captions()``).
    No other directory Load File is pointed at is expected to have one, so
    this alone is enough to tell the two cases apart.
    """
    return (dir_path / "metadata.jsonl").is_file()


def _load_collected_antelora_dir(dir_path: Path) -> tuple[AssocArray, dict]:
    """A Collect Antelora output directory as the one-row summary AA Collect
    Antelora's own ``dataset`` output already emits: ``path`` (the folder),
    ``images`` (captioned images that will actually be trained on - same
    count ``read_captions()`` would return), ``pages`` (left empty - the
    source scrape's page list isn't recoverable once only the collected
    folder is left; nothing downstream reads it off this path).
    """
    images = 0
    meta = dir_path / "metadata.jsonl"
    for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        name, text = row.get("file_name"), str(row.get("text") or "").strip()
        if name and text and (dir_path / str(name)).is_file():
            images += 1

    raw = {"path": str(dir_path), "images": images, "pages": ""}
    return (
        AssocArray(
            rows=["collected", "collected", "collected"],
            cols=["path", "images", "pages"],
            vals=[str(dir_path), str(images), ""],
        ),
        raw,
    )


def _load_text(path: Path, schema_mode: str) -> tuple[Optional[AssocArray], Optional[dict]]:
    """Load a source or prose file as a single-cell AA plus its raw string.

    A ``.jl`` file has no rows and columns of its own, so the AA is one cell:
    ``rows=["0"]``, ``cols=["text"]``, the whole file as the value. That is
    deliberately the same shape the Flutter side used to build client-side, so the
    nodes that read it — Polyglot Exec, Prompt Node — need no change; they already
    look for a ``text`` column.

    Under ``raw_table`` the AA is withheld and only the raw string comes back, for a
    caller that wants the bytes and nothing inferred.
    """
    text = path.read_text()
    raw = {"text": text}
    if schema_mode == "raw_table":
        return None, raw
    # `file_path` travels with the text: a downstream node needs it to know what it
    # is looking at — AST Extract to know which file to parse, Polyglot Exec to
    # infer the language from the extension. Only for text; adding it to a real
    # table's schema would pollute it.
    return (
        AssocArray(
            rows=["0", "0"],
            cols=["text", "file_path"],
            vals=[text, str(path)],
        ),
        raw,
    )


def _load_image(path: Path, schema_mode: str) -> tuple[Optional[AssocArray], Optional[dict]]:
    """Load an image file as binary data.

    Images are preserved in their native binary form (as base64 in the AA, since
    `vals` holds only strings and ints). Metadata columns carry the path, format,
    and file size for downstream nodes (e.g., SegForge) that need to identify the
    source.

    Under `raw_table` the AA is withheld and only the raw dict comes back.
    """
    import base64

    image_bytes = path.read_bytes()
    image_b64 = base64.b64encode(image_bytes).decode('ascii')

    # Get image dimensions via PIL if available, else omit.
    width, height = None, None
    try:
        from PIL import Image
        with Image.open(path) as img:
            width, height = img.size
    except Exception:
        pass

    file_size = path.stat().st_size
    file_ext = path.suffix.lower()

    # Build raw output (always available).
    raw = {
        "bytes_b64": image_b64,
        "file_path": str(path),
        "format": file_ext[1:] if file_ext else "unknown",
        "file_size": file_size,
        "width": width,
        "height": height,
    }

    if schema_mode == "raw_table":
        return None, raw

    # AA form: one row with image metadata columns. Preserve binary as base64 in
    # the AA's vals field (the only way to carry bytes). width/height are the
    # same "may be absent" shape as any other loader's nullable cell — PIL
    # missing or unable to introspect the format leaves them None, and
    # (same bug class as the Parquet branch, same fix) a None must not reach
    # AssocArray: the column is omitted for this row instead, not sent as
    # None/""/0.
    all_cols = ["bytes", "file_path", "format", "file_size", "width", "height"]
    all_vals = [image_b64, str(path), file_ext[1:] if file_ext else "unknown", file_size, width, height]
    cols = [c for c, v in zip(all_cols, all_vals) if not _is_null_cell(v)]
    vals = [v for v in all_vals if not _is_null_cell(v)]
    rows = ["0"] * len(cols)

    return (
        _build_assoc_array(rows, cols, vals),
        raw,
    )


def _merge_parquet_aas(files, *, uri_for) -> Optional[tuple[AssocArray, dict]]:
    """Merge every AA-shaped .parquet in [files] into one AA.

    Row keys become ``<file URI>#<row key>``, so rows from different files cannot
    collide. Other files are skipped and logged. Returns None when no file is a
    parquet AA, leaving the caller's per-file listing in charge.

    The triples are only relabelled and gathered here. This runs on a worker
    thread, where calling Julia deadlocks, so the ``/load`` route builds the
    D4M.jl ``Assoc`` afterwards; ``{"merged_parquet": True}`` asks it to.
    """
    rows: list[str] = []
    cols: list[str] = []
    vals: list = []
    skipped: list[str] = []

    for path in files:
        aa = None
        if path.suffix.lower() == ".parquet":
            try:
                aa, _ = load_parquet_with_auto_detect(str(path))
            except (pa.ArrowException, KeyError, ValueError) as exc:
                _log.warning("could not read %s: %s", path, exc)
        if aa is None:
            skipped.append(path.name)
            continue
        uri = uri_for(path)
        for row, col, val in zip(aa.rows, aa.cols, aa.vals):
            # An empty value is an absent cell, and D4M.jl cannot store one.
            if val is None or val == "":
                continue
            rows.append(f"{uri}#{row}")
            cols.append(col)
            vals.append(val)

    if not rows:
        return None
    if skipped:
        _log.warning("not parquet AAs, skipped: %s", ", ".join(skipped))

    return AssocArray(rows=rows, cols=cols, vals=vals), {"merged_parquet": True}


def _load_parquet(path: Path, schema_mode: str) -> tuple[Optional[AssocArray], Optional[dict]]:
    """Load a Parquet file."""
    aa, table = load_parquet_with_auto_detect(str(path))

    if schema_mode == "force_aa" and aa is None:
        try:
            aa = _table_to_aa(table)
        except (KeyError, ValueError):
            # Not narrow triplet form either — try D4M.jl's wide convention
            # (any row-key + per-attribute columns, not just `chunkId`;
            # force_aa is the explicit "I know this is an AA" opt-in, so
            # it tries harder than auto-detect does).
            aa = _wide_table_to_aa(table)
            if aa is None:
                raise ValueError(
                    "force_aa mode: table has no rowKey/colKey/val columns, "
                    "and no column could be pivoted into a wide AA"
                )

    if schema_mode == "raw_table" or aa is None:
        # Return table as dict for JSON serialization.
        return aa, table.to_pydict()

    return aa, table.to_pydict()


def _load_arrow(path: Path, schema_mode: str) -> tuple[Optional[AssocArray], Optional[dict]]:
    """Load an Arrow IPC file."""
    table = pa.ipc.open_file(str(path)).read_all()

    # Check for AA metadata.
    metadata = table.schema.metadata or {}
    aa = None
    if metadata.get(b"dn_type") == b"associative_array" or schema_mode == "force_aa":
        try:
            aa = _table_to_aa(table)
        except (KeyError, ValueError):
            if schema_mode == "force_aa":
                aa = _wide_table_to_aa(table)
                if aa is None:
                    raise ValueError(
                        "force_aa mode: table has no rowKey/colKey/val columns, "
                        "and no column could be pivoted into a wide AA"
                    )

    if schema_mode == "raw_table" or aa is None:
        return aa, table.to_pydict()

    return aa, table.to_pydict()


def _load_json(path: Path, schema_mode: str) -> tuple[Optional[AssocArray], Optional[dict]]:
    """Load a JSON file."""
    data = json.loads(path.read_text())

    # Check if it's AA triplet form: {rows, cols, vals}.
    aa = None
    if isinstance(data, dict) and set(data.keys()) >= {"rows", "cols", "vals"}:
        try:
            raw_rows, raw_cols, raw_vals = data["rows"], data["cols"], data["vals"]
            # A null (JSON `null` -> Python None) entry is an absent cell, not
            # "" / 0 / "null" — dropped here, same as every other
            # tabular-to-triples branch, rather than rejecting the whole file
            # the moment any one entry is missing.
            rows, cols, vals = [], [], []
            for r, c, v in zip(raw_rows, raw_cols, raw_vals):
                if _is_null_cell(r) or _is_null_cell(c) or _is_null_cell(v):
                    continue
                rows.append(r)
                cols.append(c)
                vals.append(v)
            aa = _build_assoc_array(rows, cols, vals) if vals else None
        except (TypeError, ValueError):
            if schema_mode == "force_aa":
                raise ValueError("force_aa mode: JSON does not have valid AA structure")

    if schema_mode == "raw_table" or aa is None:
        return aa, data

    return aa, data


def _load_csv(path: Path, schema_mode: str) -> tuple[Optional[AssocArray], Optional[dict]]:
    """Load a CSV file, reconstructing an AA unless "raw_table" is requested.

    Two layouts are recognised, matching D4M.jl's ``readcsv``:

    * **triple form** — headers include ``rowKey,colKey,val`` (what the Save File
      node writes for Parquet/JSON): each line is one ``(row, col, val)`` triple.
    * **table form** — the first column holds the row keys (its header is a
      label and is discarded), the remaining headers are the column keys, and
      each non-empty cell becomes one triple.

    Empty cells produce no triple, so a sparse sheet stays sparse. Values stay
    strings — D4M keeps CSV values textual (convert downstream with ``str2num``)
    so a ZIP of ``"00000"`` does not become ``0``.

    The raw ``{"rows": [{col: val}, …]}`` view is always returned alongside, so
    the node's ``contents`` port carries the file as it was written.
    """
    import csv

    with open(path, "r", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        records = [dict(r) for r in reader]

    table_dict = {"rows": records}

    if schema_mode == "raw_table":
        return None, table_dict

    rows: list[str] = []
    cols: list[str] = []
    vals: list[str] = []

    if set(fieldnames) >= {"rowKey", "colKey", "val"}:
        for rec in records:
            row, col, val = rec.get("rowKey"), rec.get("colKey"), rec.get("val")
            if not row or not col or val in (None, ""):
                continue
            rows.append(str(row))
            cols.append(str(col))
            vals.append(str(val))
    elif len(fieldnames) >= 2:
        key_field = fieldnames[0]
        for i, rec in enumerate(records):
            # A blank key cell would collapse every such line onto one row key,
            # so fall back to the line number.
            row = rec.get(key_field) or str(i)
            for col in fieldnames[1:]:
                val = rec.get(col)
                if val in (None, ""):
                    continue
                rows.append(str(row))
                cols.append(col)
                vals.append(str(val))

    if not cols:
        if schema_mode == "force_aa":
            raise ValueError(
                "force_aa mode: CSV has no row-key column and value columns to "
                "reconstruct as AA"
            )
        return None, table_dict

    return AssocArray(rows=rows, cols=cols, vals=vals), table_dict
