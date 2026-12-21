"""DoubleTouch FastAPI application.

Clean re-implementation of the SAM3 interaction surface for DoubleNaught.
Three modalities — text, box, point — plus session bootstrap and health. All
responses are camelCase (see :mod:`double_touch.models`). Inference is delegated
to a pluggable :class:`InferenceEngine` (default: the deterministic stub).
"""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

# 1. Define paths to local and global env files
local_env = Path(".env")
global_env = Path.home() / ".gemini" / ".env"

# 2. Load global env first, then override with local env if present
if global_env.exists():
    load_dotenv(dotenv_path=global_env)

if local_env.exists():
    load_dotenv(dotenv_path=local_env, override=True)

import json
import re
import time
from datetime import datetime, timezone
from typing import Optional
from uuid import uuid4

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware

from .aa_utils import aa_rows, pick_text_column
from .chunking import (
    available_strategies,
    chunk_generic_to_aa,
    chunk_to_aa,
    count_tokens,
    extract_work,
    get_strategy,
    normalize_units,
)
from .classify import (
    ClassifierEngine,
    default_classifier,
    parse_categories_aa,
    transformers_available,
)
from .inference import InferenceEngine, SegmentOutcome, StubInferenceEngine, _cxcywh_to_xyxy
from . import review as review_logic
from .inventory import InventoryStore, select_aa
import d4m_juliacall_bridge
from .models import (
    GenerateRequest,
    CloudTrainRequest,
    CloudTrainStarted,
    CloudTrainStatus,
    ImageTrainRequest,
    ImageTrainStarted,
    ImageTrainStatus,
    LoraInspectRequest,
    LoraInspectResponse,
    GenerateStarted,
    GenerateStatus,
    VlmCaptionRequest,
    VlmCaptionResponse,
    VlmTrainRequest,
    VlmTrainStarted,
    VlmTrainStatus,
    AnteloraCollectRequest,
    AnteloraCollectResponse,
    AnteloraPagesResponse,
    AnteloraSaveRequest,
    AnteloraSaveResponse,
    D4mExecRequest,
    D4mExecResponse,
    D4mIngestRequest,
    D4mIngestResponse,
    D4mPreviewRequest,
    D4mPreviewResponse,
    D4mRequest,
    D4mResponse,
    OntologyValidateRequest,
    OntologyValidateResponse,
    REVIEW_STATUSES,
    URL_AUTHORS,
    Aa2JsonlRequest,
    Aa2JsonlResponse,
    Aa2JsonlStats,
    AssocArray,
    BoxPromptRequest,
    ChunkRequest,
    ChunkResponse,
    ChunkStats,
    ClassifyRequest,
    ClassifyResponse,
    CreateSessionResponse,
    FetchRequest,
    FetchResponse,
    HealthResponse,
    InferenceMetrics,
    InventoryEntryRequest,
    InventoryResponse,
    InventorySelectResponse,
    PointPromptRequest,
    PromptedRegion,
    ReviewDecisionRequest,
    ReviewOutputResponse,
    ReviewSessionResponse,
    ReviewStartRequest,
    LoadFileRequest,
    AstExtractAaResponse,
    AstExtractRequest,
    LlmBetterDocRequest,
    LlmBetterDocResponse,
    LlmBuildPromptsRequest,
    LlmBuildPromptsResponse,
    LlmMergeDocstringsRequest,
    LlmMergeDocstringsResponse,
    LlmPromptEntry,
    JsonlFormatRequest,
    JsonlFormatResponse,
    PolyglotExecRequest,
    PolyglotExecResponse,
    LoadFileResponse,
    SaveCleanupRequest,
    SaveCleanupResponse,
    SaveFileRequest,
    SaveFileResponse,
    SegmentResponse,
    SegmentResults,
    TextPromptRequest,
    UrlPayloadRequest,
    UrlPayloadResponse,
    UrlValidateRequest,
    UrlValidateResponse,
    TokenizeRequest,
    TokenizeResponse,
    ModelBuildRequest,
    ModelBuildResponse,
    SplitRequest,
    SplitResponse,
)
from .review import ReviewStore
from .sessions import PromptRecord, Session, SessionStore
from .d4m_ops import build_assoc, eval_expression, eval_script, warm as _warm_julia
from .ontology_guardrail_node import validate_aa as _validate_ontology_aa
from . import d4m_handles
from .save_file import delete_output, execute_save
from . import cloud_train, image_gen, image_train, lora_files, vlm_jobs
from .antelora import AnteloraError, collect_antelora, list_pages, save_antelora
from .load_file import load_file
from .ast_extract import (
    AstExtractError,
    AstExtractNode,
    aa_from_table as ast_aa_from_table,
    read_arrow_table,
    to_arrow_bytes,
)
from .patch_docstrings import PatchDocstringsError, PatchDocstringsNode
from .jsonl_formatter_node import (
    LEGACY_INSTRUCTION_PROMPT,
    JsonlFormatError,
    JsonlFormatterNode,
    aa_from_table,
)
from .polyglot_exec_node import ExecInput, PolyglotExecNode, merge_result_aa
from .llm_better_doc import (
    LlmBetterDocError,
    LlmBetterDocNode,
    build_prompts,
    merge_better_docstrings,
)
from .workflows_router import router as workflows_router
from .store_router import router as store_router
from .model_cache import router as model_cache_router
from .web_app import mount_web

DEFAULT_WIDTH = 1024
DEFAULT_HEIGHT = 1024

# ── Timestamped diagnostics ──────────────────────────────────────────────────
# Same idea as SegForge's backend: line-buffered output, every message and every
# uvicorn access line stamped, each request's duration logged, and any stretch
# where the event loop was blocked reported (while it is, nothing else is served).
import asyncio
import logging
import sys

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

_PROCESS_START = time.monotonic()


def tlog(message: str) -> None:
    stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    print(f"{stamp} [+{time.monotonic() - _PROCESS_START:7.1f}s] {message}", flush=True)


def _stamp_uvicorn_logs() -> None:
    for name in ("uvicorn.access", "uvicorn.error"):
        for handler in logging.getLogger(name).handlers:
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))


async def _watch_event_loop(threshold: float = 0.5, interval: float = 0.25) -> None:
    last = time.monotonic()
    while True:
        await asyncio.sleep(interval)
        now = time.monotonic()
        blocked = now - last - interval
        if blocked > threshold:
            tlog(f"EVENT LOOP BLOCKED for {blocked:.1f}s (every other request waited)")
        last = now


app = FastAPI(
    title="DoubleTouch — SAM3 Segmentation API",
    description="Text / box / point segmentation for DoubleNaught. camelCase JSON.",
    version="0.1.0",
)


@app.on_event("startup")
def _startup_warm_julia() -> None:
    """Pre-warm the Julia runtime synchronously at server start.

    Julia's first load (cold start) takes ~2 minutes to precompile D4M.jl.
    Running this eagerly (synchronously, blocking server start) ensures the
    first /d4m/exec request hits a warm runtime instead of hanging for
    minutes waiting for JIT compilation. The warmup blocks the server startup,
    which is acceptable—better to delay startup than to hang mid-request.
    """
    _stamp_uvicorn_logs()
    tlog("startup: warming Julia (the port does not accept connections until this finishes)")
    t0 = time.monotonic()
    _warm_julia()
    tlog(f"startup: Julia warm in {time.monotonic() - t0:.1f}s")


@app.on_event("startup")
async def _startup_watch_loop() -> None:
    app.state.loop_watcher = asyncio.create_task(_watch_event_loop())
    tlog("startup: complete, accepting requests")


@app.on_event("shutdown")
async def _shutdown_force_exit() -> None:
    """Force-exit the process after uvicorn shuts down.

    juliacall registers Python atexit handlers that finalize the Julia runtime.
    When the Julia warmup thread is still mid-init (holding _init_lock and
    running JIT compilation), those atexit handlers deadlock waiting for Julia
    to become quiescent.  os._exit() bypasses all atexit handlers and exits
    immediately, which is safe for a development server.
    """
    import os as _os
    _os._exit(0)

@app.middleware("http")
async def _log_request_time(request: Request, call_next):
    t0 = time.monotonic()
    response = await call_next(request)
    took = time.monotonic() - t0
    if request.url.path != "/health" and took >= 0.25:
        tlog(f"{request.method} {request.url.path} -> {response.status_code} in {took:.2f}s")
    return response


# Allow the Flutter dev front-ends (web on :3000, plus any localhost port used
# by `flutter run`). Tighten for production.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Workflow CRUD lives in its own router module.
app.include_router(workflows_router)

# Confined JSON file store: how the web build reads/writes storage/ (see store_router).
app.include_router(store_router)

# Load Model cache: resolve / check / forget (see model_cache.py).
app.include_router(model_cache_router)

store = SessionStore()
engine: InferenceEngine = StubInferenceEngine()
# Local transformers engine when torch/transformers are installed, else the
# deterministic stub (see double_touch.classify.default_classifier).
classifier: ClassifierEngine = default_classifier()

# Disk-backed review sessions (survive interruption; resumable). Tests point
# `review_store.base_dir` at a temp directory.
review_store = ReviewStore()

# Disk-backed, seed-on-first-run URL inventory. Tests point `inventory_store` at
# a temp directory.
inventory_store = InventoryStore()


def _require_session(session_id: str) -> Session:
    session = store.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    return session


def _build_results(session: Session, outcome: SegmentOutcome) -> SegmentResults:
    """Assemble the camelCase results map, echoing all prompts as overlays."""
    regions: list[PromptedRegion] = []
    for p in session.prompts:
        if p.coordinates is None:
            continue
        if p.kind == "box":
            regions.append(
                PromptedRegion(
                    box=_cxcywh_to_xyxy(
                        p.coordinates, session.original_width, session.original_height
                    ),
                    include=p.include,
                )
            )
        elif p.kind == "point":
            x = p.coordinates[0] * session.original_width
            y = p.coordinates[1] * session.original_height
            regions.append(
                PromptedRegion(box=[x, y, x, y], include=p.include, is_point=True)
            )

    return SegmentResults(
        original_width=session.original_width,
        original_height=session.original_height,
        segment_mask=outcome.segment_mask,
        boxes=outcome.boxes,
        scores=outcome.scores,
        prompted_regions=regions,
    )


def _respond(
    session: Session, kind: str, outcome: SegmentOutcome, elapsed_ms: float
) -> SegmentResponse:
    results = _build_results(session, outcome)
    return SegmentResponse(
        session_id=session.session_id,
        prompt_kind=kind,
        results=results,
        inference_metrics=InferenceMetrics(
            processing_time_ms=round(elapsed_ms, 2),
            peak_memory_mb=outcome.peak_memory_mb,
            mask_count=len(outcome.segment_mask),
        ),
    )


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(
        status="healthy",
        engine=engine.name,
        active_sessions=len(store),
        classifier=classifier.name,
        classifier_local_available=transformers_available(),
    )


@app.post("/session", response_model=CreateSessionResponse)
async def create_session(
    width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT
) -> CreateSessionResponse:
    """Mint a session without an upload — handy for testing/wiring."""
    session = store.create(width, height)
    return CreateSessionResponse(
        session_id=session.session_id,
        original_width=session.original_width,
        original_height=session.original_height,
    )


@app.post("/upload", response_model=CreateSessionResponse)
async def upload_image(
    file: UploadFile = File(...),
    width: Optional[int] = Form(None),
    height: Optional[int] = Form(None),
) -> CreateSessionResponse:
    """Create a session from an uploaded image.

    The clean service stores no pixels; it records the image dimensions so
    normalized prompts can be mapped back to pixel space. Supply `width`/
    `height` form fields, or the defaults are used. The real engine will decode
    the bytes and set the model image here.
    """
    await file.read()
    session = store.create(width or DEFAULT_WIDTH, height or DEFAULT_HEIGHT)
    return CreateSessionResponse(
        session_id=session.session_id,
        original_width=session.original_width,
        original_height=session.original_height,
    )


@app.post("/segment/text", response_model=SegmentResponse)
async def segment_with_text(request: TextPromptRequest) -> SegmentResponse:
    session = _require_session(request.session_id)
    session.prompts.append(PromptRecord(kind="text", prompt=request.prompt))
    start = time.perf_counter()
    outcome = engine.text_prompt(session, request.prompt)
    elapsed_ms = (time.perf_counter() - start) * 1000
    return _respond(session, "text", outcome, elapsed_ms)


@app.post("/segment/box", response_model=SegmentResponse)
async def segment_with_box(request: BoxPromptRequest) -> SegmentResponse:
    session = _require_session(request.session_id)
    session.prompts.append(
        PromptRecord(kind="box", include=request.include, coordinates=request.box)
    )
    start = time.perf_counter()
    outcome = engine.box_prompt(session, request.box, request.include)
    elapsed_ms = (time.perf_counter() - start) * 1000
    return _respond(session, "box", outcome, elapsed_ms)


# --- Inventory node (InventoryNode) -----------------------------------------


def _derive_work_title(url: str) -> str:
    """Best-effort title from a location: its final path segment, else its host.

    A bare URL captured from a URL Source node carries no curated title, so one
    is derived rather than rejecting the entry.
    """
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return "Untitled"
    tail = cleaned.rsplit("/", 1)[-1]
    tail = tail.split("?", 1)[0].split("#", 1)[0]
    stem = tail.rsplit(".", 1)[0] if "." in tail else tail
    return stem or "Untitled"


def _validate_inventory_fields(request: InventoryEntryRequest) -> None:
    """A location is the only hard requirement.

    `author` stays constrained to URL_AUTHORS *when supplied*, preserving the
    curated-corpus contract, but may be empty for an uncurated capture.
    `work_title` is derived when omitted.
    """
    if not request.url.strip():
        raise HTTPException(status_code=422, detail="url must not be empty")
    if request.author and request.author not in URL_AUTHORS:
        raise HTTPException(
            status_code=422,
            detail=f"author must be one of {URL_AUTHORS}, got {request.author!r}",
        )


def _entry_fields(request: InventoryEntryRequest) -> dict:
    title = request.work_title.strip() or _derive_work_title(request.url)
    return {
        "url": request.url.strip(),
        "author": request.author,
        "work_title": title,
        "work_selector": request.work_selector,
        "description": request.description,
    }


@app.get("/inventory", response_model=InventoryResponse)
async def inventory_list() -> InventoryResponse:
    """Read the full inventory AA (seeded on first run)."""
    return InventoryResponse(aa=inventory_store.load())


@app.post("/inventory", response_model=InventoryResponse)
async def inventory_create(request: InventoryEntryRequest) -> InventoryResponse:
    """Create an entry; returns the updated inventory AA."""
    _validate_inventory_fields(request)
    return InventoryResponse(aa=inventory_store.create(_entry_fields(request)))


@app.put("/inventory/{entry_id}", response_model=InventoryResponse)
async def inventory_update(entry_id: str, request: InventoryEntryRequest) -> InventoryResponse:
    """Update an existing entry; returns the updated inventory AA."""
    _validate_inventory_fields(request)
    aa = inventory_store.update(entry_id, _entry_fields(request))
    if aa is None:
        raise HTTPException(status_code=404, detail=f"inventory entry not found: {entry_id}")
    return InventoryResponse(aa=aa)


@app.delete("/inventory/{entry_id}", response_model=InventoryResponse)
async def inventory_delete(entry_id: str) -> InventoryResponse:
    """Delete an entry; returns the updated inventory AA."""
    aa = inventory_store.delete(entry_id)
    if aa is None:
        raise HTTPException(status_code=404, detail=f"inventory entry not found: {entry_id}")
    return InventoryResponse(aa=aa)


@app.post("/inventory/{entry_id}/select", response_model=InventorySelectResponse)
async def inventory_select(entry_id: str) -> InventorySelectResponse:
    """Emit the selected entry as an AA payload (with a selection timestamp)."""
    entry = inventory_store.get(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"inventory entry not found: {entry_id}")
    return InventorySelectResponse(aa=select_aa(entry))


# --- URL source node (URLNode) ----------------------------------------------

# HEAD-probe budget. Kept short so the frontend Validate button stays snappy;
# redirects are followed so a 301/302 to a reachable target still reads as OK.
_URL_PROBE_TIMEOUT_S = 10.0


@app.post("/url/validate", response_model=UrlValidateResponse)
async def validate_url(request: UrlValidateRequest) -> UrlValidateResponse:
    """Probe [url] with an HTTP HEAD request to confirm it is reachable.

    Never raises on an unreachable target — a failed probe is a normal result,
    returned as ``reachable=false`` with a ``detail`` the node surfaces inline.
    """
    url = request.url.strip()
    if not url:
        raise HTTPException(status_code=422, detail="url must not be empty")
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=_URL_PROBE_TIMEOUT_S
        ) as client:
            resp = await client.head(url)
        reachable = resp.status_code < 400
        return UrlValidateResponse(
            url=url,
            reachable=reachable,
            status_code=resp.status_code,
            detail=None if reachable else f"HEAD returned {resp.status_code}",
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        # Bad scheme, DNS failure, connection refused, timeout, etc.
        return UrlValidateResponse(
            url=url, reachable=False, status_code=None, detail=str(exc) or type(exc).__name__
        )


@app.post("/url/payload", response_model=UrlPayloadResponse)
async def url_payload(request: UrlPayloadRequest) -> UrlPayloadResponse:
    """Emit the URLNode's D4M/AA payload.

    A 1-row associative array keyed by ``nodeId`` with one column per metadata
    field. Every value is a string (``validated`` -> "true"/"false"; the
    server stamps ``timestamp`` as ISO-8601 UTC) per the AA output contract.
    """
    if request.author not in URL_AUTHORS:
        raise HTTPException(
            status_code=422,
            detail=f"author must be one of {URL_AUTHORS}, got {request.author!r}",
        )
    timestamp = datetime.now(timezone.utc).isoformat()
    cols = ["url", "author", "work_title", "work_selector", "validated", "timestamp"]
    vals = [
        request.url,
        request.author,
        request.work_title,
        request.work_selector,
        "true" if request.validated else "false",
        timestamp,
    ]
    aa = AssocArray(rows=[request.node_id] * len(cols), cols=cols, vals=vals)
    return UrlPayloadResponse(node_id=request.node_id, aa=aa)


# --- Fetch node (FetchNode) -------------------------------------------------

# GET budget for a full document body — longer than the HEAD probe since we pull
# the whole text.
_FETCH_TIMEOUT_S = 30.0

# Project Gutenberg boilerplate markers. Real files use both "THE" and "THIS"
# ("*** START OF THE/THIS PROJECT GUTENBERG EBOOK <title> ***"); the title
# between "EBOOK" and the closing "***" is matched non-greedily. Case-insensitive
# for robustness.
_GUTENBERG_START = re.compile(
    r"\*\*\*\s*START OF TH(?:E|IS) PROJECT GUTENBERG EBOOK.*?\*\*\*", re.IGNORECASE
)
_GUTENBERG_END = re.compile(
    r"\*\*\*\s*END OF TH(?:E|IS) PROJECT GUTENBERG EBOOK.*?\*\*\*", re.IGNORECASE
)


def _aa_value(aa: AssocArray, col: str) -> Optional[str]:
    """Look up the value stored under column [col] in a (single-row) AA."""
    try:
        idx = aa.cols.index(col)
    except ValueError:
        return None
    return aa.vals[idx] if idx < len(aa.vals) else None


def _chunk_id(index: int) -> str:
    """Sequential AA row key for a text chunk (zero-padded for stable sort)."""
    return f"chunk:{index:05d}"


def _strip_gutenberg(text: str) -> str:
    """Return only the body between the Gutenberg START/END markers.

    Stripping triggers **only** when both markers are present, so the node stays
    general-purpose: any non-Gutenberg URL returns its text unchanged. When the
    markers are found, everything outside them (the license header/footer) is
    discarded.
    """
    start = _GUTENBERG_START.search(text)
    if not start:
        return text
    end = _GUTENBERG_END.search(text, start.end())
    if not end:
        return text
    return text[start.end() : end.start()].strip()


@app.post("/classify", response_model=ClassifyResponse)
async def classify_documents(request: ClassifyRequest) -> ClassifyResponse:
    """Zero-shot classify each incoming document against the candidate labels.

    AA-in (``documents``: rows = doc id, col ``text``) -> AA-out (rows = doc id,
    cols = label names, vals = scores). The model identifier is passed to the engine
    verbatim — a Hugging Face repo id, or a resolved URL/path.

    Candidate labels come from the ``categories`` AA when supplied (its ``label``
    column, plus per-category ``hypothesis_template`` and ``threshold``); otherwise
    from the flat ``labels`` list.
    """
    templates: list | None = None
    thresholds: list | None = None
    if request.categories is not None and request.categories.rows:
        categories_dict = {
            "row": request.categories.rows,
            "col": request.categories.cols,
            "val": request.categories.vals,
        }
        labels, templates, thresholds = parse_categories_aa(categories_dict)
    else:
        labels = [label.strip() for label in request.labels if label.strip()]
    if not labels:
        raise HTTPException(status_code=422, detail="no candidate labels provided")
    if not request.documents.rows:
        raise HTTPException(status_code=422, detail="documents AA is empty")

    def _run() -> dict:
        # Blocking: model load (cold start) + inference. Runs in a worker thread
        # so it never blocks the event loop.
        # Convert AssocArray to dict (row/col/val keys instead of rows/cols/vals)
        aa_in = {
            "row": request.documents.rows,
            "col": request.documents.cols,
            "val": request.documents.vals,
        }
        return classifier.classify_aa(
            aa_in,
            labels,
            model=request.model,
            task=request.task,
            templates=templates,
            thresholds=thresholds,
        )

    aa_out = await run_in_threadpool(_run)
    return ClassifyResponse(
        classification_scores=AssocArray(
            rows=aa_out.get("row", []),
            cols=aa_out.get("col", []),
            vals=aa_out.get("val", []),
        )
    )


@app.post("/fetch", response_model=FetchResponse)
async def fetch_text(request: FetchRequest) -> FetchResponse:
    """Fetch the URL's text, strip Gutenberg boilerplate, emit a cleaned-text AA.

    AA-in (URLNode) -> AA-out (ChunkNode). Produces a single chunk row
    (``chunk:00000``) carrying the whole cleaned document; ChunkNode later splits
    it into many rows sharing this schema.
    """
    url = _aa_value(request.work_metadata, "url")
    if not url:
        raise HTTPException(status_code=422, detail="AA payload missing a 'url' column")
    author = _aa_value(request.work_metadata, "author") or ""
    work_title = _aa_value(request.work_metadata, "work_title") or ""
    # Carried through unchanged so ChunkNode can locate the target work.
    work_selector = _aa_value(request.work_metadata, "work_selector") or ""

    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=_FETCH_TIMEOUT_S
        ) as client:
            resp = await client.get(url)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"fetch failed: {exc or type(exc).__name__}"
        ) from exc

    raw_text = _strip_gutenberg(resp.text)
    fetch_timestamp = datetime.now(timezone.utc).isoformat()

    cols = ["raw_text", "author", "work_title", "work_selector", "char_count", "fetch_timestamp"]
    vals = [raw_text, author, work_title, work_selector, str(len(raw_text)), fetch_timestamp]
    aa = AssocArray(rows=[_chunk_id(0)] * len(cols), cols=cols, vals=vals)
    return FetchResponse(work_metadata=aa)


# --- Chunk node (ChunkNode) -------------------------------------------------


@app.post("/chunk", response_model=ChunkResponse)
async def chunk_text(request: ChunkRequest) -> ChunkResponse:
    """Chunk the upstream cleaned-text AA into discrete passages.

    Three strategies are supported via the ``chunk_strategy`` field:

    * ``"author"`` (default) — author-registry path; the ``author`` column in
      the incoming AA selects a registered :class:`~chunking.ChunkStrategy`.
      The shared 50–300 token range contract is enforced by
      :func:`~chunking.normalize_units`.
    * ``"paragraph_sentence"`` — generic boundary-aware chunking: paragraphs
      first, sentences within oversized paragraphs, greedy packing to
      ``max_tokens`` without mid-sentence splits, optional stride and EOT.
    * ``"character_count"`` — fixed character-window fallback, ``max_chars``
      wide, advancing by ``max_chars - stride`` per step.

    Row keys are globally unique (per-run UUID prefix + zero-padded index).
    """
    raw_text = _aa_value(request.aa, "raw_text")
    if not raw_text:
        raise HTTPException(status_code=422, detail="AA payload missing a 'raw_text' column")

    author = (_aa_value(request.aa, "author") or "").strip().lower()
    work_title = _aa_value(request.aa, "work_title") or ""
    work_selector = _aa_value(request.aa, "work_selector") or ""
    run_id = f"chunk:{uuid4().hex[:8]}"

    if request.chunk_strategy == "author":
        try:
            rows, cols, vals = chunk_to_aa(
                raw_text, author, work_title,
                work_selector=work_selector,
                run_id=run_id,
            )
        except KeyError:
            raise HTTPException(
                status_code=422,
                detail=f"no chunking strategy for author {author!r}; "
                f"known strategies: {available_strategies()}",
            )
    else:
        try:
            rows, cols, vals = chunk_generic_to_aa(
                text=raw_text,
                chunk_strategy=request.chunk_strategy,
                run_id=run_id,
                author=author,
                work_title=work_title,
                max_tokens=request.max_tokens,
                max_chars=request.max_chars,
                stride=request.stride,
                inject_eot=request.inject_eot,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    token_counts = [vals[i] for i, col in enumerate(cols) if col == "token_count"]
    total_tokens = sum(token_counts)
    stats = ChunkStats(
        chunk_count=len(token_counts),
        total_tokens=total_tokens,
        min_tokens=min(token_counts) if token_counts else 0,
        max_tokens=max(token_counts) if token_counts else 0,
        mean_tokens=round(total_tokens / len(token_counts), 1) if token_counts else 0.0,
    )
    return ChunkResponse(aa=AssocArray(rows=rows, cols=cols, vals=vals), stats=stats)


# --- AA→JSONL node (AA2JSONLNode) -------------------------------------------

# DEPRECATED. The legacy AA2JSONL format ids, mapped onto JsonlFormatterNode's
# modes. Line construction lives in `jsonl_formatter_node.py` — this table only
# says which mode each legacy id means, so the two nodes cannot drift apart.
#
# "instruction-completion" is `prompt_completion` with a constant prompt, which is
# exactly what the old lambda did.
_LEGACY_FORMAT_MODES = {
    "instruction-completion": "instruction_completion",
    "continuation": "continuation",
}


def _legacy_formatter(format_id: str) -> JsonlFormatterNode:
    """The unified formatter configured to reproduce a legacy format byte for byte."""
    return JsonlFormatterNode(
        format_mode=_LEGACY_FORMAT_MODES[format_id],
        default_prompt=LEGACY_INSTRUCTION_PROMPT,
    )

# Output AA columns, in order (all string-valued).
_AA2JSONL_COLUMNS = ["jsonl_line", "format", "output_file", "write_timestamp", "status"]


@app.post("/aa2jsonl", response_model=Aa2JsonlResponse, deprecated=True)
async def aa_to_jsonl(request: Aa2JsonlRequest) -> Aa2JsonlResponse:
    """**Deprecated** — use `/jsonl/format/aa` with `formatMode`.

    Kept working rather than redirected: this route *writes the file itself*, sorts
    by `position`, and returns per-chunk provenance plus stats, none of which the
    unified route does. A redirect would change the response shape under existing
    callers. Its **line construction** now goes through `JsonlFormatterNode`, so
    there is one implementation of each format; only the file-writing and
    provenance below are specific to this endpoint.

    New work should emit lines with `/jsonl/format/aa` (`formatMode`:
    `prompt_completion`) and write them with the Save File node.

    Writes an AA of passages to a JSONL file formatted for Phi-4 fine-tuning.

    Iterates rows in ``position`` order, formats each chunk's text per the
    selected format, validates each line is valid JSON, and writes one object
    per line. Emits a provenance AA — one row per source chunk, keyed by the
    original chunkID — recording the line written and its status.
    """
    if request.format not in _LEGACY_FORMAT_MODES:
        raise HTTPException(
            status_code=422,
            detail=f"unknown format {request.format!r}; "
            f"known formats: {sorted(_LEGACY_FORMAT_MODES)}",
        )
    formatter = _legacy_formatter(request.format)
    output_file = request.output_file.strip()
    if not output_file:
        raise HTTPException(status_code=422, detail="outputFile must not be empty")

    text_col = pick_text_column(request.aa)
    if text_col is None:
        raise HTTPException(
            status_code=422, detail="AA payload has no 'text' or 'raw_text' column"
        )

    records = aa_rows(request.aa)
    # Order by the integer `position` column when present; rows without it keep
    # their first-appearance order (stable sort, missing positions sort last).
    records.sort(
        key=lambda rec: rec[1].get("position")
        if isinstance(rec[1].get("position"), int)
        else float("inf")
    )

    write_timestamp = datetime.now(timezone.utc).isoformat()
    resolved = str(Path(output_file).expanduser())

    out_rows: list[str] = []
    out_cols: list[str] = []
    out_vals: list = []
    lines: list[str] = []
    skipped = 0

    for chunk_id, record in records:
        text = record.get(text_col)
        jsonl_line = ""
        status = "written"
        if not isinstance(text, str) or not text.strip():
            status = "skipped"
            skipped += 1
        else:
            try:
                # One implementation of every format: JsonlFormatterNode builds it.
                built = formatter.line_for({text_col: text})
                if built is None:
                    raise ValueError("mode produced no line")
                json.loads(built)  # validate before accepting the line
                jsonl_line = built
                lines.append(jsonl_line)
            except (TypeError, ValueError):
                jsonl_line = ""
                status = "skipped"
                skipped += 1
        for col, value in zip(
            _AA2JSONL_COLUMNS,
            [jsonl_line, request.format, resolved, write_timestamp, status],
        ):
            out_rows.append(chunk_id)
            out_cols.append(col)
            out_vals.append(value)

    try:
        path = Path(resolved)
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        file_size = path.stat().st_size
    except OSError as exc:
        raise HTTPException(
            status_code=400, detail=f"could not write {resolved}: {exc}"
        ) from exc

    stats = Aa2JsonlStats(
        lines_written=len(lines),
        skipped=skipped,
        output_file=resolved,
        file_size_bytes=file_size,
    )
    return Aa2JsonlResponse(
        aa=AssocArray(rows=out_rows, cols=out_cols, vals=out_vals), stats=stats
    )


# --- Review node (ReviewNode) -----------------------------------------------


def _review_response(session) -> ReviewSessionResponse:
    return ReviewSessionResponse(
        review_id=session.review_id,
        passages=session.passages,
        counts=review_logic.counts(session),
        complete=review_logic.is_complete(session),
    )


@app.post("/review/start", response_model=ReviewSessionResponse)
async def review_start(request: ReviewStartRequest) -> ReviewSessionResponse:
    """Begin (or transparently resume) a review of the upstream AA.

    The session id is derived from the passage content, so re-starting a review
    of the same document returns the saved decisions instead of restarting.
    """
    fresh = review_logic.session_from_aa(request.aa)
    if fresh is None:
        raise HTTPException(
            status_code=422, detail="AA payload has no 'text' or 'raw_text' column"
        )
    existing = review_store.load(fresh.review_id)
    session = existing or fresh
    if existing is None:
        review_store.save(session)
    return _review_response(session)


@app.get("/review/session/{review_id}", response_model=ReviewSessionResponse)
async def review_session(review_id: str) -> ReviewSessionResponse:
    """Resume an interrupted review session by id."""
    session = review_store.load(review_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"review session not found: {review_id}")
    return _review_response(session)


@app.post("/review/decision", response_model=ReviewSessionResponse)
async def review_decision(request: ReviewDecisionRequest) -> ReviewSessionResponse:
    """Record an approve / edit / reject decision for one passage and persist."""
    session = review_store.load(request.review_id)
    if session is None:
        raise HTTPException(
            status_code=404, detail=f"review session not found: {request.review_id}"
        )
    try:
        review_logic.apply_decision(
            session, request.chunk_id, request.status, request.edited_text
        )
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=f"status must be one of {REVIEW_STATUSES}, got {request.status!r}",
        )
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"chunk not in session: {request.chunk_id}"
        )
    review_store.save(session)
    return _review_response(session)


@app.get("/review/output/{review_id}", response_model=ReviewOutputResponse)
async def review_output(review_id: str) -> ReviewOutputResponse:
    """The full audit AA (every decided passage, including rejected) + counts."""
    session = review_store.load(review_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"review session not found: {review_id}")
    return ReviewOutputResponse(
        aa=review_logic.output_aa(session), counts=review_logic.counts(session)
    )


@app.post("/segment/point", response_model=SegmentResponse)
async def segment_with_point(request: PointPromptRequest) -> SegmentResponse:
    session = _require_session(request.session_id)
    session.prompts.append(
        PromptRecord(kind="point", include=request.include, coordinates=request.point)
    )
    start = time.perf_counter()
    outcome = engine.point_prompt(session, request.point, request.include)
    elapsed_ms = (time.perf_counter() - start) * 1000
    return _respond(session, "point", outcome, elapsed_ms)


# ---------------------------------------------------------------------------
# D4M expression node (D4MNode)
# ---------------------------------------------------------------------------

@app.post("/d4m/eval", response_model=D4mResponse)
async def d4m_eval(request: D4mRequest) -> D4mResponse:
    """Evaluate a D4M expression over named input AAs and return the result AA.

    ``request.inputs`` is a mapping of variable name → AssocArray (e.g.
    ``{"A": ..., "B": ...}``); ``request.expression`` is a D4M expression
    string (``A + B``, ``A("chunk: ", "score: ")``, etc.).  The expression is
    evaluated by Python :func:`eval` in a namespace containing the named
    D4M :class:`Assoc` objects.  Returns HTTP 422 when the expression is
    invalid or the result is not an Assoc.

    Deliberately NOT `run_in_threadpool` — see `/llm/enrich-ast`'s note.
    juliacall's Julia is only safe to call from the thread that first
    initialised it, and that constraint extends to *rendering* a Julia
    exception's message, not just the call that raised it: `str(exc)` on a
    `juliacall.JuliaError` calls back into Julia. Catching the exception here
    (same thread as the `eval_expression` call, never handed to a worker
    thread) keeps that render on the safe thread too — offloading only the
    call and catching/stringifying the exception afterward reintroduces the
    same deadlock even though the "main" work looks contained.
    """
    try:
        result_aa = eval_expression(request.inputs, request.expression)
        return D4mResponse(aa=result_aa)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ---------------------------------------------------------------------------
# Ontology Guardrail node
# ---------------------------------------------------------------------------

@app.post("/ontology/validate", response_model=OntologyValidateResponse)
async def ontology_validate(request: OntologyValidateRequest) -> OntologyValidateResponse:
    """Validate each entity row in ``request.aa`` against the compiled
    prompt-governance ontology (OntologyAnvil.jl over
    storage/ontologies/prompt_governance_ontology.parquet) and return the
    per-entity pass/fail + violation messages as an AA.

    See ontology_guardrail_node.py's module docstring for the request/response
    column contract.

    Deliberately NOT run_in_threadpool -- same reasoning as /d4m/eval just
    above: juliacall's Julia is only safe to call from the thread that first
    initialised it, and that includes rendering a raised JuliaError's message,
    not just the call that raised it. validate_aa -> ontology_ops.validate_entity
    already catches and stringifies on this same thread, before returning.
    """
    try:
        result_aa = _validate_ontology_aa(request.aa)
        return OntologyValidateResponse(aa=result_aa)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ---------------------------------------------------------------------------
# D4M handle-based script execution
# ---------------------------------------------------------------------------

@app.post("/d4m/ingest", response_model=D4mIngestResponse)
async def d4m_ingest(request: D4mIngestRequest) -> D4mIngestResponse:
    """Store an AA in the server-side handle store and return its handle id.

    The handle is an opaque UUID; pass it to ``/d4m/exec`` as an input
    binding instead of shipping the full AA on every execution.
    """
    handle_id = d4m_handles.store(request.aa)
    count = d4m_handles.nnz(handle_id) or 0
    return D4mIngestResponse(handle_id=handle_id, nnz=count)


@app.post("/d4m/exec", response_model=D4mExecResponse)
async def d4m_exec(request: D4mExecRequest) -> D4mExecResponse:
    """Execute a multi-line D4M script over handle-referenced input AAs.

    ``request.inputs`` maps Julia variable names to handle ids returned by
    prior ``/d4m/ingest`` calls.  The script is evaluated as Julia source;
    ``output_symbol`` names the variable whose value is stored and returned.
    Returns HTTP 404 when any handle id is unknown, 422 on script errors.

    Deliberately NOT `run_in_threadpool` — see `/d4m/eval`'s note: rendering
    a Julia-raised exception's message (`str(exc)`) is itself a Julia call,
    so the call and its error handling must stay on the same thread.
    """
    # Resolve handles → wire AAs.
    resolved: dict[str, AssocArray] = {}
    for var_name, handle_id in request.inputs.items():
        aa = d4m_handles.get(handle_id)
        if aa is None:
            raise HTTPException(
                status_code=404,
                detail=f"unknown handle id for input '{var_name}': {handle_id}",
            )
        resolved[var_name] = aa

    try:
        result_aa = eval_script(resolved, request.script, request.output_symbol)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    out_handle = d4m_handles.store(result_aa)
    dims = d4m_handles.shape(out_handle) or (0, 0)
    count = d4m_handles.nnz(out_handle) or 0
    return D4mExecResponse(
        handle_id=out_handle,
        num_rows=dims[0],
        num_cols=dims[1],
        nnz=count,
    )


@app.post("/d4m/preview", response_model=D4mPreviewResponse)
async def d4m_preview(request: D4mPreviewRequest) -> D4mPreviewResponse:
    """Return a paginated slice of the AA identified by *handle_id*.

    Slices by triple index (each row/col/val entry = one triple).
    Returns HTTP 404 when the handle id is unknown.
    """
    total = d4m_handles.nnz(request.handle_id)
    if total is None:
        raise HTTPException(
            status_code=404, detail=f"unknown handle id: {request.handle_id}"
        )
    page_aa = d4m_handles.get_slice(request.handle_id, request.page, request.page_size)
    if page_aa is None:
        raise HTTPException(
            status_code=404, detail=f"unknown handle id: {request.handle_id}"
        )
    return D4mPreviewResponse(
        handle_id=request.handle_id,
        page=request.page,
        page_size=request.page_size,
        total_nnz=total,
        aa=page_aa,
    )


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------

@app.post("/tokenize", response_model=TokenizeResponse)
async def tokenize(request: TokenizeRequest) -> TokenizeResponse:
    from .tokenizer import tokenize_aa, UnknownEncodingError
    try:
        aa, vocab_size, total_tokens, chunk_count = tokenize_aa(
            request.aa, request.encoding, request.text_col
        )
    except UnknownEncodingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return TokenizeResponse(
        aa=aa,
        encoding=request.encoding,
        vocab_size=vocab_size,
        total_tokens=total_tokens,
        chunk_count=chunk_count,
    )


# ---------------------------------------------------------------------------
# Model builder
# ---------------------------------------------------------------------------

@app.post("/model/build", response_model=ModelBuildResponse)
async def model_build(request: ModelBuildRequest) -> ModelBuildResponse:
    """Instantiate a GPT-style transformer and return a handle + introspection.

    The model is built on CPU in fp32 (no GPU required for phase-1 inspection).
    Mixed-precision and gradient-checkpointing flags are stored in the config
    so the training phase can honour them without re-specifying.

    Raises 400 when the config is geometrically invalid (e.g. d_model not
    divisible by n_heads).
    """
    from .gpt_model import GPTConfig, GPTModel
    from . import model_handles

    try:
        cfg = GPTConfig(
            vocab_size=request.vocab_size,
            n_layers=request.n_layers,
            d_model=request.d_model,
            n_heads=request.n_heads,
            d_ff=request.d_ff,
            dropout=request.dropout,
            max_seq_len=request.max_seq_len,
            use_gradient_checkpointing=request.use_gradient_checkpointing,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    def _build() -> ModelBuildResponse:
        model = GPTModel(cfg)
        handle_id = model_handles.store(model)
        summary = model.architecture_summary()
        return ModelBuildResponse(
            handle_id=handle_id,
            param_count=summary["param_count"],
            param_count_m=summary["param_count_m"],
            estimated_vram_fp16_mb=summary["estimated_vram_fp16_mb"],
            estimated_vram_fp32_mb=summary["estimated_vram_fp32_mb"],
            architecture=summary,
        )

    try:
        return await run_in_threadpool(_build)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Train / val split
# ---------------------------------------------------------------------------

@app.post("/split", response_model=SplitResponse)
async def split(request: SplitRequest) -> SplitResponse:
    from .splitter import split_aa, EmptyAaError, InvalidRatioError
    try:
        train_aa, val_aa, train_count, val_count, total_count = split_aa(
            request.aa, request.ratio, request.strategy, request.seed
        )
    except (EmptyAaError, InvalidRatioError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return SplitResponse(
        train_aa=train_aa,
        val_aa=val_aa,
        train_count=train_count,
        val_count=val_count,
        total_count=total_count,
    )


# --- Load File node (LoadFileNode) -------------------------------------------

@app.post("/load", response_model=LoadFileResponse)
async def load_file_endpoint(request: LoadFileRequest) -> LoadFileResponse:
    try:
        aa, data = await run_in_threadpool(
            load_file,
            request.file_path,
            request.schema_mode,
        )
        if data and data.get("merged_parquet"):
            # Deliberately not in the threadpool: Julia is only safe to call
            # from the thread that initialised it (see /d4m/eval).
            aa = build_assoc(aa.rows, aa.cols, aa.vals)
            data = {"rowKey": aa.rows, "colKey": aa.cols, "val": aa.vals}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    raw_text = data.get("text") if data else None
    if isinstance(raw_text, str) and set(data) == {"text"}:
        payload_type = "text"
        message = f"Loaded text from {Path(request.file_path).name}"
    elif data and isinstance(data.get("rows"), list) and data["rows"] and "file_path" in data["rows"][0]:
        payload_type = "multi_file"
        message = f"Loaded {len(data['rows'])} files"
    elif aa is not None:
        payload_type = "associative_array"
        message = f"Loaded associative_array from {Path(request.file_path).name}"
    else:
        payload_type = "table"
        message = f"Loaded table from {Path(request.file_path).name}"

    return LoadFileResponse(
        parsed_payload=aa,
        contents=raw_text if isinstance(raw_text, str) else None,
        data=data or {},
        payload_type=payload_type,
        message=message,
    )


# --- JSONL Formatter node (JsonlFormatterNode) --------------------------------

@app.post("/jsonl/format")
async def jsonl_format_arrow(
    request: Request,
    format_mode: str = "chatml",
) -> Response:
    """Format a documented index into ChatML JSONL — Arrow in, Arrow out.

    The pipeline path: the request body is the 7-column index as Arrow IPC bytes and
    the response is the 2-column result (`json_line`, `symbol_name`) as Arrow IPC
    bytes. Counts are in the `X-Dn-*` headers and the result's schema metadata.

    Rows with no `better_docstring` are dropped, not an error: an index is
    documented a few symbols at a time.
    """
    body = await request.body()
    if not body:
        raise HTTPException(
            status_code=422,
            detail="empty body: POST the index as Arrow IPC bytes "
            "(application/vnd.apache.arrow.file)",
        )

    try:
        table = read_arrow_table(body)
        result = JsonlFormatterNode(format_mode=format_mode).format_table(table)
    except (AstExtractError, JsonlFormatError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return Response(
        content=to_arrow_bytes(result.table),
        media_type="application/vnd.apache.arrow.file",
        headers={
            "X-Dn-Line-Count": str(result.line_count),
            "X-Dn-Format-Mode": result.mode,
            "X-Dn-Skipped-No-Doc": str(result.skipped_no_doc),
            "X-Dn-Skipped-No-Code": str(result.skipped_no_code),
            "X-Dn-Skipped-Incomplete": str(result.skipped_incomplete),
            "X-Dn-Schema": "jsonl_lines_v1",
        },
    )


@app.post("/antelora/save", response_model=AnteloraSaveResponse)
async def antelora_save(request: AnteloraSaveRequest) -> AnteloraSaveResponse:
    """Write captioned segment crops + metadata.jsonl under storage/antelora/<set>/<page>/."""
    try:
        return AnteloraSaveResponse(**save_antelora(request.captions, request.antelora))
    except AnteloraError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/antelora/pages", response_model=AnteloraPagesResponse)
async def antelora_pages(antelora: str = "mccay") -> AnteloraPagesResponse:
    """The saved pages of a antelora, for the Collect node's checklist."""
    from .antelora import safe_name

    return AnteloraPagesResponse(
        antelora=safe_name(antelora, "mccay"), pages=list_pages(antelora)
    )


@app.post("/antelora/collect", response_model=AnteloraCollectResponse)
async def antelora_collect(request: AnteloraCollectRequest) -> AnteloraCollectResponse:
    """Merge saved pages (minus held-out ones) into one flat, trainer-ready folder."""
    try:
        return AnteloraCollectResponse(
            **collect_antelora(request.antelora, request.exclude, request.output)
        )
    except AnteloraError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/lora/inspect", response_model=LoraInspectResponse)
async def lora_inspect(request: LoraInspectRequest) -> LoraInspectResponse:
    """Read a LoRA .safetensors header and say whether Generate can use it."""
    try:
        return LoraInspectResponse(**lora_files.inspect_lora(request.path))
    except lora_files.LoraFileError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/generate", response_model=GenerateStarted)
async def generate_start(request: GenerateRequest) -> GenerateStarted:
    """Start a Qwen-Image-2.1 generation (mflux); poll /generate/{id}."""
    try:
        return GenerateStarted(**image_gen.start_generate(**request.model_dump()))
    except image_gen.GenerateError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/generate/{run_id}", response_model=GenerateStatus)
async def generate_status(run_id: str) -> GenerateStatus:
    try:
        return GenerateStatus(**image_gen.generate_status(run_id))
    except image_gen.GenerateError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/generate/{run_id}/cancel", response_model=GenerateStatus)
async def generate_cancel(run_id: str) -> GenerateStatus:
    try:
        return GenerateStatus(**image_gen.cancel_generate(run_id))
    except image_gen.GenerateError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/generate/{run_id}/image")
async def generate_image(run_id: str):
    """The finished PNG."""
    from fastapi.responses import Response

    try:
        return Response(content=image_gen.generate_result(run_id), media_type="image/png")
    except image_gen.GenerateError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/cloud-train", response_model=CloudTrainStarted)
async def cloud_train_start(request: CloudTrainRequest) -> CloudTrainStarted:
    """Start training an image LoRA (Z-Image-Turbo) on Vertex AI; poll /cloud-train/{id}."""
    try:
        return CloudTrainStarted(**cloud_train.start_cloud_train(**request.model_dump()))
    except cloud_train.TrainError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/cloud-train/{run_id}", response_model=CloudTrainStatus)
async def cloud_train_get_status(run_id: str) -> CloudTrainStatus:
    try:
        return CloudTrainStatus(**cloud_train.cloud_train_status(run_id))
    except cloud_train.TrainError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/cloud-train/{run_id}/cancel", response_model=CloudTrainStatus)
async def cloud_train_cancel(run_id: str) -> CloudTrainStatus:
    try:
        return CloudTrainStatus(**cloud_train.cancel_cloud_train(run_id))
    except cloud_train.TrainError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/vlm/train", response_model=VlmTrainStarted)
async def vlm_train(request: VlmTrainRequest) -> VlmTrainStarted:
    """Start a LoRA fine-tune of a vision-language model; poll /vlm/train/{id}."""
    try:
        return VlmTrainStarted(**vlm_jobs.start_train(**request.model_dump()))
    except vlm_jobs.VlmError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/vlm/train/{run_id}", response_model=VlmTrainStatus)
async def vlm_train_status(run_id: str) -> VlmTrainStatus:
    try:
        return VlmTrainStatus(**vlm_jobs.train_status(run_id))
    except vlm_jobs.VlmError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/vlm/train/{run_id}/cancel", response_model=VlmTrainStatus)
async def vlm_train_cancel(run_id: str) -> VlmTrainStatus:
    try:
        return VlmTrainStatus(**vlm_jobs.cancel_train(run_id))
    except vlm_jobs.VlmError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/image-train", response_model=ImageTrainStarted)
async def image_train_start(request: ImageTrainRequest) -> ImageTrainStarted:
    """Start training an image LoRA (Z-Image-Turbo) on a collected antelora; poll /image-train/{id}."""
    try:
        return ImageTrainStarted(**image_train.start_train(**request.model_dump()))
    except image_train.TrainError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/image-train/{run_id}", response_model=ImageTrainStatus)
async def image_train_status(run_id: str) -> ImageTrainStatus:
    try:
        return ImageTrainStatus(**image_train.train_status(run_id))
    except image_train.TrainError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/image-train/{run_id}/export", response_model=ImageTrainStatus)
async def image_train_export(run_id: str) -> ImageTrainStatus:
    """Write the newest checkpoint's adapter out now, without waiting for the run to end."""
    try:
        return ImageTrainStatus(**image_train.export_now(run_id))
    except image_train.TrainError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/image-train/{run_id}/cancel", response_model=ImageTrainStatus)
async def image_train_cancel(run_id: str) -> ImageTrainStatus:
    try:
        return ImageTrainStatus(**image_train.cancel_train(run_id))
    except image_train.TrainError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/vlm/caption", response_model=VlmCaptionResponse)
async def vlm_caption(request: VlmCaptionRequest) -> VlmCaptionResponse:
    """Caption one image with a (LoRA-adapted) vision-language model."""
    import asyncio
    import base64
    import binascii
    import tempfile

    try:
        raw = base64.b64decode(request.image_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=422, detail="imageB64 is not valid base64")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "image.png"
        path.write_bytes(raw)
        try:
            text = await asyncio.to_thread(
                vlm_jobs.caption_image,
                str(path), request.model, request.adapter, request.prompt, request.max_tokens,
            )
        except vlm_jobs.VlmError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    return VlmCaptionResponse(text=text)


@app.post("/jsonl/format/aa", response_model=JsonlFormatResponse)
async def jsonl_format_aa(request: JsonlFormatRequest) -> JsonlFormatResponse:
    """Same formatting, over the wire AA the canvas speaks.

    The canvas transports AAs as JSON triples and Dart cannot read Arrow, so the
    node widget uses this route while the Arrow-native pipeline uses `/jsonl/format`.
    Both call the same formatter; only the envelope differs.
    """
    try:
        result = JsonlFormatterNode(format_mode=request.format_mode).format_aa(request.ast_index)
    except JsonlFormatError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return JsonlFormatResponse(
        jsonl_lines=aa_from_table(result.table),
        format_mode=result.mode,
        line_count=result.line_count,
        skipped_no_doc=result.skipped_no_doc,
        skipped_no_code=result.skipped_no_code,
        skipped_incomplete=result.skipped_incomplete,
    )


# --- AST Extract node (AstExtractNode) ---------------------------------------

@app.post("/ast/extract")
async def ast_extract_endpoint(request: AstExtractRequest) -> Response:
    """Index every function and macro under a Julia source tree.

    Responds with the **Arrow IPC file bytes** — not JSON. The index is a typed
    7-column table and it stays one all the way to the consumer; stringifying it
    into a JSON envelope would throw away the schema this pipeline is built on.
    Read it with `pyarrow.ipc.open_file`, or `ast_extract.read_arrow_table`.

    Per-file parse failures are not errors here: they are reported in the
    artifact's own schema metadata (`dn_errors`, `dn_error_count`) and summarised
    in the `X-Dn-*` response headers, so a codebase with one unparsable file still
    yields an index of everything else.
    """
    try:
        index = await AstExtractNode(timeout_s=request.timeout_s).extract(
            request.root_path,
            out_path=request.out_path,
        )
    except AstExtractError as exc:
        # A missing directory or absent Julia is the caller's problem to fix; a
        # failed run is reported with whatever the script said.
        raise HTTPException(status_code=422, detail=str(exc))

    return Response(
        content=to_arrow_bytes(index.table),
        media_type="application/vnd.apache.arrow.file",
        headers={
            "X-Dn-Definition-Count": str(index.definition_count),
            "X-Dn-Files-Scanned": str(index.files_scanned),
            "X-Dn-Error-Count": str(len(index.errors)),
            "X-Dn-Schema": "ast_index_v1",
        },
    )


@app.post("/ast/extract/aa", response_model=AstExtractAaResponse)
async def ast_extract_aa_endpoint(request: AstExtractRequest) -> AstExtractAaResponse:
    """The same extraction, returned as a wire AA instead of Arrow bytes.

    The canvas transport: Dart has no Arrow reader, so the node widget uses this
    while the backend pipeline uses `/ast/extract`. Both run the same script; only
    the envelope differs.

    `rootPath` may be a directory or a single `.jl` file.
    """
    try:
        payload = request.parsed_payload or request.codebase_path or request.aa
        index = await AstExtractNode(timeout_s=request.timeout_s).extract(
            request.root_path,
            parsed_payload=payload,
        )
    except AstExtractError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return AstExtractAaResponse(
        ast_index=ast_aa_from_table(index.table),
        definition_count=index.definition_count,
        files_scanned=index.files_scanned,
        errors=index.errors,
        root=index.root,
    )


# --- LLM Better Docstring node (LlmBetterDocNode) ----------------------------


@app.post("/llm/enrich-ast", response_model=LlmBetterDocResponse)
async def llm_enrich_ast(request: LlmBetterDocRequest) -> LlmBetterDocResponse:
    """Enrich an AST index with LLM-generated better_docstring column.

    Takes the 7-column documented index and generates improved docstrings
    for each function/macro using the specified LLM model. Uses D4M to add
    the new column to the output AA.

    Generation and merge are two separate calls, not one `node.enrich(...)`
    call, so only the (potentially slow) generation half runs in a worker
    thread — see the note below.
    """
    try:
        node = LlmBetterDocNode(
            model_id=request.model_id,
            max_tokens=request.max_tokens,
            temperature=request.temperature,
        )
        docstrings = await run_in_threadpool(
            node.generate_docstrings, request.ast_index, request.prompt_hint
        )
        # NOT run_in_threadpool: juliacall's embedded Julia is only safe to
        # call from the thread it was first initialized on. Every other
        # D4M-touching route in this app (/jsonl/format/aa, /ast/extract/aa)
        # already calls into D4M directly from the coroutine body for
        # exactly this reason — a worker thread deadlocks inside Julia's
        # `seval`, confirmed via py-spy on a hung test that hit this via
        # /llm/merge-docstrings (the merge step, factored out below, has the
        # identical exposure).
        enriched = merge_better_docstrings(request.ast_index, docstrings)
    except LlmBetterDocError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return LlmBetterDocResponse(
        enriched_index=enriched,
        rows_processed=len(set(request.ast_index.rows)),
    )


# --- LLM Documenter remote-provider dispatch ---------------------------------
# The frontend calls these two instead of /llm/enrich-ast when a Secure
# Settings credential is connected: the API key is redeemed from the local
# vault and used to call the remote provider directly from Dart, so it never
# reaches this backend. These endpoints exist so the prompt template and the
# D4M merge stay in one place regardless of which path generated the text.


@app.post("/llm/build-prompts", response_model=LlmBuildPromptsResponse)
async def llm_build_prompts(request: LlmBuildPromptsRequest) -> LlmBuildPromptsResponse:
    """One documentation-generation prompt per definition in the AST index.

    Pure Python string templating — no D4M/Julia involved — so, unlike
    `/llm/merge-docstrings`, there is no thread-affinity reason to avoid
    `run_in_threadpool` here. It stays off the threadpool anyway, matching
    every other route in this file that touches `ast_extract`/
    `llm_better_doc`: one convention, not "safe here, unsafe there."
    """
    try:
        prompts = build_prompts(request.ast_index, request.prompt_hint)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return LlmBuildPromptsResponse(
        prompts=[
            LlmPromptEntry(row_key=p["rowKey"], symbol=p["symbol"], prompt=p["prompt"])
            for p in prompts
        ],
    )


@app.post("/llm/merge-docstrings", response_model=LlmMergeDocstringsResponse)
async def llm_merge_docstrings(
    request: LlmMergeDocstringsRequest,
) -> LlmMergeDocstringsResponse:
    """Add externally-generated better_docstring text to the AST index via D4M.

    Deliberately NOT `run_in_threadpool` — see `/llm/enrich-ast`'s note.
    juliacall's embedded Julia deadlocks when called from a worker thread
    other than the one it was initialized on; this call is fast (in-memory
    D4M.jl work, no network/LLM latency) so there is no throughput reason to
    threadpool it even if it were safe to.
    """
    try:
        enriched = merge_better_docstrings(request.ast_index, request.docstrings)
    except LlmBetterDocError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return LlmMergeDocstringsResponse(
        enriched_index=enriched,
        rows_processed=len(set(request.ast_index.rows)),
    )


@app.post("/ast/patch")
async def ast_patch_endpoint(
    request: Request,
    root: Optional[str] = None,
    dry_run: bool = False,
    timeout_s: float = 180.0,
) -> Response:
    """Write generated docstrings from a 7-column Arrow index back to disk.

    The request **body is Arrow IPC bytes** — the index table, enriched with a
    `better_docstring` column — not JSON. The response is the summary table, also
    Arrow: `file_path`, `symbols_patched`, `status`.

    `root` resolves the index's relative paths; omit it when the table carries the
    extractor's `dn_root` metadata. `dry_run=true` computes the patch and reports
    what would change without touching a file.

    **This rewrites source files.** Patching is a byte splice located by the AST,
    it is all-or-nothing per file, and each write goes through a temp file and a
    rename — see `DESIGN.md` → "Patch Docstrings node".
    """
    body = await request.body()
    if not body:
        raise HTTPException(
            status_code=422,
            detail="empty body: POST the index as Arrow IPC bytes "
            "(application/vnd.apache.arrow.file)",
        )

    try:
        summary = await PatchDocstringsNode(timeout_s=timeout_s).patch(
            body,
            root=root,
            dry_run=dry_run,
        )
    except PatchDocstringsError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return Response(
        content=to_arrow_bytes(summary.table),
        media_type="application/vnd.apache.arrow.file",
        headers={
            "X-Dn-Files-Updated": str(len(summary.updated)),
            "X-Dn-Symbols-Patched": str(summary.symbols_patched),
            "X-Dn-Error-Count": str(len(summary.failed)),
            "X-Dn-Dry-Run": str(summary.dry_run).lower(),
            "X-Dn-Schema": "patch_summary_v1",
        },
    )


# --- Polyglot Exec node (PolyglotExecNode) -----------------------------------

@app.post("/exec", response_model=PolyglotExecResponse)
async def polyglot_exec(request: PolyglotExecRequest) -> PolyglotExecResponse:
    """Run the incoming payload's source code under a local interpreter.

    The payload may arrive as an AA (a ``Load File`` ``contents`` output, whose
    source sits in a ``text`` column) or as explicit ``code``. Explicit request
    fields win over anything read off the AA, so the node's dropdown and timeout
    box override what the upstream node happened to say.

    The response AA **merges** into the request's: every incoming column and row key
    survives, and the execution metadata is appended to the row the code was read
    from. `stdoutMode` decides where stdout goes — a new `transformed_text` column
    by default, over the source column with `"replace"`, or nowhere with `"none"`.

    A failing snippet is **not** an HTTP error: a non-zero exit, a timeout and a
    missing interpreter all return 200 with a ``status`` of ``FAILED`` /
    ``TIMEOUT``, because the result AA is how a downstream node sees the failure.
    Only an unrunnable *request* — no code at all, or a language nothing can
    resolve — is a 4xx.

    Runs directly on the event loop rather than in a threadpool: the work is one
    ``asyncio`` subprocess and its pipes, which is already non-blocking.
    """
    payload = (
        PolyglotExecNode.from_aa(request.execution_payload)
        if request.execution_payload is not None
        else ExecInput()
    )
    # Explicit request fields beat the payload's own.
    if request.code is not None:
        payload.code = request.code
    if request.file_path is not None:
        payload.file_path = request.file_path
    if request.args:
        payload.args = list(request.args)

    if not payload.code.strip():
        raise HTTPException(
            status_code=422,
            detail="no code to run: send `code`, or an AA with a "
            f"{'/'.join(('code', 'text', 'content'))} column",
        )
    if request.timeout_s <= 0:
        raise HTTPException(status_code=422, detail="timeoutS must be positive")

    node = PolyglotExecNode(timeout_s=request.timeout_s)
    try:
        result = await node.run(payload, override_language=request.language)
        # Merge, never replace: the incoming payload's columns and row keys survive
        # and the execution metadata is appended to the row the code came from, so
        # a downstream node still finds `text` where it left it.
        aa = merge_result_aa(
            request.execution_payload,
            result,
            row_key=payload.row_key,
            source_column=payload.source_column,
            stdout_mode=request.stdout_mode,
            stdout_column=request.stdout_column,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return PolyglotExecResponse(execution_result=aa, **result)


# --- Save File node (SaveFileNode) -------------------------------------------

@app.post("/save", response_model=SaveFileResponse)
async def save_file(request: SaveFileRequest) -> SaveFileResponse:
    try:
        out_path, bytes_written = await run_in_threadpool(
            execute_save,
            request.data_to_save,
            request.text,
            request.image_base64,
            request.filename,
            request.format,
            request.url,
            request.append,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return SaveFileResponse(
        file_path=str(out_path),
        bytes_written=bytes_written,
        message=f"Saved {bytes_written} bytes to {out_path.name}",
    )


@app.post("/save/cancel", response_model=SaveCleanupResponse)
async def save_file_cancel(request: SaveCleanupRequest) -> SaveCleanupResponse:
    """Cancel's cleanup follow-up (`GLOBAL_UX_CONTRACT.md` §2 + the Save File
    implementation prompt's Cancel section): the write itself can't be
    interrupted mid-flight once dispatched to the threadpool, so this
    removes whatever it produced after the fact, if anything. Never a 4xx —
    "there was nothing to remove" is an expected, not exceptional, outcome.
    """
    removed = await run_in_threadpool(
        delete_output,
        request.url,
        request.filename,
        request.format,
        request.payload_kind,
        request.has_jsonl_column,
    )
    return SaveCleanupResponse(removed=removed)


# --- SegForge Session Persistence ---------------------------------------------
#
# DN no longer creates, saves, or loads full SegForge session content — that
# moved to SF's own backend (aa_persistence.py, storage/sf/sessions/<id>/
# {registry,segment,linkage}.parquet), reached via the shared juliacall
# bridge. DN's only remaining role is listing what SF has actually saved,
# for the Seg Forge node's picklist — read directly off disk via that same
# bridge, not the (now-deleted) hand-rolled pyarrow store this used to call.

_SEGFORGE_STORAGE_DIR = Path(
    os.environ.get(
        "SEGFORGE_STORAGE_DIR",
        os.path.expanduser("~/populi.Wk/SegForge/storage/sf/sessions"),
    )
)


@app.get("/segforge/sessions")
async def segforge_list_sessions() -> dict:
    """List sessions SF has actually saved, for the Seg Forge node's picklist.

    Reads registry.parquet directly under storage/sf/sessions/*/ via the
    shared juliacall bridge. A session that was only ever staged (an id
    minted, never opened/saved in SF) has no registry.parquet and does not
    appear here.
    """
    sessions = []
    if _SEGFORGE_STORAGE_DIR.exists():
        for d in sorted(_SEGFORGE_STORAGE_DIR.iterdir()):
            registry_path = d / "registry.parquet"
            if not (d.is_dir() and registry_path.exists()):
                continue
            try:
                _, cols, vals = d4m_juliacall_bridge.load_parquet(str(registry_path))
            except Exception as exc:
                print(f"Warning: failed to read {registry_path}: {exc}")
                continue
            fields = dict(zip(cols, vals))
            sessions.append({
                "session_id": d.name,
                "name": fields.get("name") or "",
                "description": fields.get("description") or "",
                "created_at": fields.get("created_at") or "",
                "image_url": fields.get("image_url") or "",
            })
    return {"sessions": sessions}


@app.delete("/segforge/sessions/{session_id}")
async def segforge_delete_session(session_id: str) -> dict:
    """Open question, not decided as part of retiring the old session store.

    This used to delete from DN's own hand-rolled Parquet store. Session
    content now lives entirely under SF's storage/sf/sessions/ — whether DN
    should be able to reach in and delete it wasn't part of that decision.
    Flagging rather than silently keeping the old (now nonexistent target)
    behavior or silently dropping the route.
    """
    raise HTTPException(
        status_code=501,
        detail=(
            "Deleting a SegForge session from DoubleNaught is not implemented "
            "— open question, see this route's docstring."
        ),
    )


# Serve the Flutter web build at "/". This MUST stay the last statement in the file:
# a mount at "/" matches every path, so any route registered after it is shadowed.
mount_web(app)
