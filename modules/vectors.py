#!/usr/bin/env python3
# ============================================
# Alcove — vectors.py
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import chromadb

from .utils import CODEC_CP1252, decode_file_bytes


# ══════════════════════════════════════════════════════════════════════════════
# INDEX RECIPE  —  READ THIS BEFORE CHANGING ANYTHING THAT AFFECTS VECTORS
# ══════════════════════════════════════════════════════════════════════════════
# The vector index on disk (ChromaDB collection + manifest.txt) is only valid
# for the exact "recipe" that produced it. The recipe below is the SINGLE place
# that defines what a stored vector means. It is:
#   * stamped into the ChromaDB collection metadata when the collection is
#     created (keys: index_recipe = full JSON, index_recipe_hash = short hash);
#   * mirrored into manifest.txt as "__recipe__|<hash>";
#   * compared on every init. Any difference (or a store with no recipe at all,
#     e.g. one built before this mechanism existed) => the collection is wiped
#     and rebuilt in place, and the log says which fields changed.
#
# WHEN YOU CHANGE ANY OF THE FOLLOWING, YOU MUST EDIT THIS RECIPE so existing
# stores rebuild instead of silently mixing incompatible vectors:
#   - the embedding model or its files           -> change "model"
#   - how token vectors are pooled / normalised  -> change "pooling"
#   - the max sequence length / truncation       -> change "max_seq"
#   - chunk size or overlap                      -> "chunk_size" is injected at
#                                                   runtime; "overlap" below
#   - the splitting logic in _chunk_text()       -> bump "chunker" by hand
#     (no other field would change, so this integer is the only signal)
# History: chunker=1 / pooling="cls" introduced when the mean-pooling bug was
# fixed (bge-m3 is trained with CLS pooling; averaging token vectors gave
# distances compressed into the wrong range).
# ══════════════════════════════════════════════════════════════════════════════
_RECIPE_MODEL = "bge-m3-onnx"
_RECIPE_POOLING = "cls"       # uses the ONNX export's "sentence_embedding" output
_RECIPE_MAX_SEQ = 8192
_RECIPE_OVERLAP = 100         # must match _CHUNK_OVERLAP below
_RECIPE_CHUNKER_VERSION = 1   # bump by hand when _chunk_text() logic changes


def _default_chunk_size():
    """Chunk size used when a caller does not pass one (single source: state)."""
    try:
        from . import state
        return int(state.SEARCH_REFERENCES_CHUNK_SIZE)
    except Exception:
        return 2000


def _recipe(chunk_size=None):
    """Return the recipe dict for the given chunk size (see block comment above)."""
    if chunk_size is None:
        chunk_size = _default_chunk_size()
    return {
        "model": _RECIPE_MODEL,
        "pooling": _RECIPE_POOLING,
        "max_seq": _RECIPE_MAX_SEQ,
        "chunk_size": int(chunk_size),
        "overlap": _RECIPE_OVERLAP,
        "chunker": _RECIPE_CHUNKER_VERSION,
    }


def _recipe_hash(recipe):
    """Short stable hash of a recipe dict."""
    raw = json.dumps(recipe, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _describe_recipe_diff(stored_json, current):
    """Human-readable list of what differs between a stored recipe and the current one."""
    if not stored_json:
        return "no recipe stored (store predates recipe versioning)"
    try:
        old = json.loads(stored_json)
    except Exception:
        return "stored recipe unreadable"
    parts = []
    for key in sorted(set(old) | set(current)):
        if old.get(key) != current.get(key):
            parts.append(f"{key}: {old.get(key)!r} → {current.get(key)!r}")
    return "; ".join(parts) or "hash differs"


def _collection_metadata(chunk_size):
    """Metadata dict for creating the collection: distance space + recipe stamp."""
    recipe = _recipe(chunk_size)
    return {
        "hnsw:space": "cosine",
        "index_recipe": json.dumps(recipe, sort_keys=True),
        "index_recipe_hash": _recipe_hash(recipe),
    }


# ── bge-m3 ONNX embedding function ────────────────────────────────────────────
# Replaces ChromaDB's DefaultEmbeddingFunction (onnx-miniLM-L6-v2: 256-token
# max sequence, 384-dim, English-biased) with BAAI/bge-m3 (8192-token max
# sequence, 1024-dim, 100+ languages incl. CJK). The old model silently
# truncated chunks at 256 tokens, leaving ~49–87% of each chunk invisible
# to vector search. bge-m3's 8192-token limit comfortably covers the 2000-char
# chunk size (~500–2000 tokens) without truncation.
#
# The model is downloaded by utils/install_deps.py to
# ~/.cache/chroma/onnx_models/bge-m3/ (co-located with the old
# all-MiniLM-L6-v2 cache). Implements the ChromaDB EmbeddingFunction protocol
# (__call__ + name). Uses pure ONNX runtime — no torch dependency (~50MB of
# new pip deps vs ~2GB for sentence-transformers).

_BGE_M3_MODEL_DIR = os.path.expanduser("~/.cache/chroma/onnx_models/bge-m3")
_BGE_M3_MAX_SEQ_LEN = _RECIPE_MAX_SEQ   # recipe field — keep in sync via the single constant
_BGE_M3_BATCH_SIZE = 2   # small batches for frequent progress feedback; bge-m3 on CPU is ~0.5-1s/chunk


class BgeM3OnnxEmbeddingFunction:
    """ChromaDB embedding function for BAAI/bge-m3 via ONNX runtime.

    Lazy-loads the ONNX model and tokenizer on first call (not at module
    import time) so the bot starts even if the model hasn't been downloaded
    yet — the error surfaces when vector search is actually attempted, with
    a clear message pointing to install_deps.py.
    """

    def __init__(self):
        self._session = None
        self._tokenizer = None
        self._np = None
        self._input_names = None
        self._output_name = None
        self._load_lock = threading.Lock()

    def is_loaded(self):
        """True once the ONNX session is in memory (no load is triggered)."""
        return self._session is not None

    def _ensure_loaded(self):
        """Lazy-load the ONNX session and tokenizer on first use (thread-safe)."""
        if self._session is not None:
            return
        with self._load_lock:
            self._load_model()

    def _load_model(self):
        if self._session is not None:
            return

        import onnxruntime as ort
        import numpy as np
        from tokenizers import Tokenizer

        model_path = os.path.join(_BGE_M3_MODEL_DIR, "model.onnx")
        tokenizer_path = os.path.join(_BGE_M3_MODEL_DIR, "tokenizer.json")

        if not os.path.exists(model_path):
            raise FileNotFoundError(
                f"bge-m3 ONNX model not found at {model_path}. "
                f"Run `python3 utils/install_deps.py` to download it "
                f"(~2.3GB, first install only)."
            )
        if not os.path.exists(tokenizer_path):
            raise FileNotFoundError(
                f"bge-m3 tokenizer not found at {tokenizer_path}. "
                f"Run `python3 utils/install_deps.py` to download it."
            )

        # Load tokenizer (xlm-roberta SentencePiece BPE). enable_padding
        # uses the tokenizer's configured pad_id (xlm-roberta pad_id=1).
        # enable_truncation caps at 8192 — chunks of ~2000 chars (~500–2000
        # tokens) are well under this limit, so no content is lost.
        tokenizer = Tokenizer.from_file(tokenizer_path)
        tokenizer.enable_truncation(max_length=_BGE_M3_MAX_SEQ_LEN)
        tokenizer.enable_padding()

        # Create ONNX session. Prefer CoreML on macOS (Apple Neural Engine /
        # GPU — 5-10x faster than CPU for a 568M-param model), fall back to
        # CPU on Linux/Windows/Raspberry Pi. CoreML is only available on
        # macOS; on other platforms the provider isn't in the list so ONNX
        # Runtime falls through to CPU automatically — no platform-specific
        # code needed.
        #
        # NOTE: CoreML doesn't support ONNX external data format (the
        # 2.27GB model.onnx_data file) — it fails at session creation with
        # "Failed to get file size for external initializer". Detect this
        # upfront and skip CoreML when external data is present, avoiding
        # a noisy exception + fallback on every startup.
        sess_options = ort.SessionOptions()
        sess_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        # Parallelize matrix ops across all available cores. On CPU this
        # gives ~1.5-2x speedup; CoreML manages its own threading but the
        # config is harmless when CoreML is active.
        sess_options.intra_op_num_threads = os.cpu_count() or 4
        sess_options.inter_op_num_threads = 4

        # Detect external data format: if model.onnx_data exists alongside
        # model.onnx, CoreML will fail — go straight to CPU.
        external_data_path = os.path.join(_BGE_M3_MODEL_DIR, "model.onnx_data")
        has_external_data = os.path.exists(external_data_path)
        if has_external_data:
            preferred_providers = ["CPUExecutionProvider"]
        else:
            preferred_providers = ["CoreMLExecutionProvider", "CPUExecutionProvider"]

        session = None
        _active_provider = "CPUExecutionProvider"
        try:
            session = ort.InferenceSession(
                model_path,
                sess_options=sess_options,
                providers=preferred_providers,
            )
            _active_provider = session.get_providers()[0] if session.get_providers() else "CPUExecutionProvider"
        except Exception as _provider_err:
            # Provider failed (e.g. CoreML issue we didn't detect). Fall
            # back to CPU-only and log the fallback.
            print(f"  -- ONNX provider failed ({_provider_err}); falling back to CPU")
            session = ort.InferenceSession(
                model_path,
                sess_options=sess_options,
                providers=["CPUExecutionProvider"],
            )
            _active_provider = "CPUExecutionProvider"

        print(f"  🧠 ONNX runtime active provider: {_active_provider} "
              f"({os.cpu_count() or 'unknown'} CPU cores available)")

        self._session = session
        self._tokenizer = tokenizer
        self._np = np
        self._input_names = [i.name for i in session.get_inputs()]
        # POOLING (see INDEX RECIPE block at top of file): bge-m3 is trained
        # with CLS pooling, and the official ONNX export ships a ready-made
        # "sentence_embedding" output (CLS vector, L2-normalised). We use it
        # directly. Do NOT mean-pool "token_embeddings" instead — that was the
        # old behaviour and it compressed all distances into the wrong range.
        _out_names = [o.name for o in session.get_outputs()]
        if "sentence_embedding" not in _out_names:
            raise RuntimeError(
                f"bge-m3 ONNX model has no 'sentence_embedding' output "
                f"(outputs: {_out_names}). Re-download the official "
                f"BAAI/bge-m3/onnx export via utils/install_deps.py."
            )
        self._output_name = "sentence_embedding"

    def __call__(self, input):
        """Embed a list of documents. Returns list[list[float]] (1024-dim each).

        ChromaDB calls this when adding documents to the collection and when
        querying. The input is a list of strings (documents or query text).
        """
        if not input:
            return []

        self._ensure_loaded()
        np = self._np
        all_embeddings = []

        # Process in batches capped at _BGE_M3_BATCH_SIZE to avoid OOM on
        # small hosts. The tokenizer pads each batch to its longest sequence,
        # so memory scales with the longest chunk in the batch, not with
        # _BGE_M3_MAX_SEQ_LEN.
        for start in range(0, len(input), _BGE_M3_BATCH_SIZE):
            batch = list(input[start:start + _BGE_M3_BATCH_SIZE])
            encodings = self._tokenizer.encode_batch(batch)
            input_ids = np.array([enc.ids for enc in encodings], dtype=np.int64)
            attention_mask = np.array([enc.attention_mask for enc in encodings], dtype=np.int64)

            # Build feed dict from the model's actual input names. bge-m3's
            # ONNX export uses input_ids + attention_mask; token_type_ids is
            # included defensively in case the export adds it.
            feed = {}
            for name in self._input_names:
                if name == "input_ids":
                    feed[name] = input_ids
                elif name == "attention_mask":
                    feed[name] = attention_mask
                elif name == "token_type_ids":
                    feed[name] = np.zeros_like(input_ids)
                else:
                    raise RuntimeError(
                        f"bge-m3 ONNX has unexpected input '{name}' — "
                        f"the model export may have changed."
                    )

            # Request only the pooled sentence vector (CLS, see _ensure_loaded);
            # skipping token_embeddings avoids copying a [batch, seq, 1024] tensor.
            outputs = self._session.run([self._output_name], feed)
            sentence_vecs = np.asarray(outputs[0], dtype=np.float32)  # [batch, 1024]

            # Already L2-normalised by the export; re-normalising is a cheap
            # guard so cosine distances stay correct regardless.
            norms = np.linalg.norm(sentence_vecs, axis=1, keepdims=True)
            normalized = sentence_vecs / np.maximum(norms, 1e-12)

            all_embeddings.extend(normalized.tolist())

        return all_embeddings

    def embed_documents(self, documents):
        """Embed a list of documents. Called by ChromaDB on Collection.add().

        ChromaDB's Collection._embed dispatches to embed_documents() for
        document ingestion (is_query=False). __call__ is the lower-level
        entry point but is NOT what Collection.add() invokes for a custom
        (non-DefaultEmbeddingFunction) embedding function.
        """
        return self.__call__(documents)

    def embed_query(self, input):
        """Embed query text for similarity search. Called by ChromaDB on
        Collection.query().

        ChromaDB's Collection._embed dispatches to embed_query() when
        is_query=True. ChromaDB normalizes a single query string into a
        list before calling this, so `input` is always list[str]. Returns
        list[list[float]] (one embedding per input string), matching the
        contract verified against DefaultEmbeddingFunction.
        """
        return self.__call__(input)

    def name(self):
        return "bge-m3-onnx"

# ── Constants ────────────────────────────────────────────────────────────────

_COLLECTION_NAME = "search_references"
_CHUNK_OVERLAP = _RECIPE_OVERLAP    # overlap chars between consecutive chunks (recipe field)

# A sync that needs to embed at most this many chunks runs in-process when the
# model is already loaded here (avoids spawning a second ~2.5-3GB model copy in
# a subprocess). Larger syncs / cold builds / recipe wipes still use the subprocess.
_IN_PROCESS_SYNC_MAX_CHUNKS = 16

# One embedding function (and therefore one ONNX session) per process. Creating
# a new instance every time a collection is reopened threw away the loaded model
# and forced a reload on the next search.
_shared_ef = None
_shared_ef_lock = threading.Lock()


def _get_embedding_function():
    """Return the process-wide BgeM3OnnxEmbeddingFunction (created on first use)."""
    global _shared_ef
    with _shared_ef_lock:
        if _shared_ef is None:
            _shared_ef = BgeM3OnnxEmbeddingFunction()
        return _shared_ef

_client = None
_collection = None
_chunk_size = 2000  # stored from init, used to estimate results for budget-based queries
_active_companion_name = None  # tracked dynamically to detect companion switches
_keyword_cache = None  # {"chunks": {(source, idx): doc}, "lower": {(source, idx): doc.lower()}}

# Guards the module-level store (_client/_collection/_chunk_size/
# _active_companion_name/_keyword_cache). search_vectors() holds it for the
# whole search; the init paths hold it ONLY for the instant they swap the
# globals (never during the slow subprocess embed), so a companion switch
# cannot change the store out from under a running search (which used to
# risk injecting one companion's reference text into another's prompt).
_store_lock = threading.RLock()


# ── Internal helpers ─────────────────────────────────────────────────────────

def _get_paths(companion_name):
    """Dynamically resolve persistent data paths for the active companion."""
    data_dir = Path(__file__).parent.parent / "databases" / companion_name / "search_vectors_data"
    manifest_file = data_dir / "manifest.txt"
    return data_dir, manifest_file

def _file_signature(path):
    """Return a hash of file mtime + size for change detection."""
    try:
        st = os.stat(path)
        raw = f"{path}|{st.st_mtime}|{st.st_size}"
        return hashlib.md5(raw.encode()).hexdigest()
    except OSError:
        return None


def _load_manifest(companion_name):
    """Load the manifest dict (filepath -> signature) from disk.

    Returns (manifest_dict, stored_recipe_hash). stored_recipe_hash is the
    INDEX RECIPE hash (see top of file) the collection was last built with;
    callers compare it to the current recipe hash to decide whether a full
    rebuild is needed. It is None for manifests written before recipe
    versioning (they carried a "__model__|<name>" line instead, which is
    deliberately ignored here so those stores rebuild once).
    """
    _, manifest_file = _get_paths(companion_name)
    manifest = {}
    stored_recipe = None
    if manifest_file.exists():
        for line in manifest_file.read_text(encoding="utf-8").splitlines():
            if "|" not in line:
                continue
            sig, fp = line.split("|", 1)
            if sig == "__recipe__":          # header written by _save_manifest
                stored_recipe = fp
                continue
            if fp == "__recipe__":           # tolerate the reversed spelling
                stored_recipe = sig
                continue
            if sig == "__model__" or fp == "__model__":
                continue                     # legacy header (either order) — ignore
            manifest[fp] = sig
    return manifest, stored_recipe


def _save_manifest(manifest, companion_name, chunk_size=None):
    """Write the manifest dict to disk, including the index recipe hash."""
    data_dir, manifest_file = _get_paths(companion_name)
    data_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"__recipe__|{_recipe_hash(_recipe(chunk_size))}"]
    lines.extend(f"{sig}|{fp}" for fp, sig in manifest.items())
    manifest_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _store_manifest_unchanged(reference_files, companion_name, chunk_size=None):
    """Fast-path predicate for init_vector_store: True when the subprocess
    sync would be a no-op.

    Requires the manifest to exist, its stored recipe hash to match the
    current recipe (a recipe change forces a full wipe + re-embed), and
    the {path: signature} manifest to exactly equal the current reference
    files' signatures — no added, removed, or modified files. On True the
    caller can reopen the collection in-process (~100ms) instead of paying
    subprocess startup + re-checksum cost (~seconds).
    """
    manifest, stored_recipe = _load_manifest(companion_name)
    if stored_recipe != _recipe_hash(_recipe(chunk_size)):
        return False
    current = {}
    for fp in reference_files:
        sig = _file_signature(str(fp))
        if sig is None:
            return False  # unreadable file — let the subprocess path report it
        current[str(fp)] = sig
    return current == manifest


def store_exists(companion_name, chunk_size=None):
    """Return True if a vector store for companion_name was previously built
    AND matches the current index recipe.

    Used by callers choosing a block_search value for init_vector_store:
    True means valid vectors already exist, so a resync can run non-blocking
    (block_search=False) with search staying live; False (cold build or
    recipe migration) means callers should keep search gated until usable
    vectors are ready.
    """
    _, manifest_file = _get_paths(companion_name)
    if not manifest_file.exists():
        return False
    _, stored_recipe = _load_manifest(companion_name)
    return stored_recipe == _recipe_hash(_recipe(chunk_size))


def _chunk_text(text, chunk_size, overlap=_CHUNK_OVERLAP):
    """Split text into overlapping chunks, preferring paragraph/sentence breaks.

    NOTE: any change to this function's splitting behaviour requires bumping
    _RECIPE_CHUNKER_VERSION (see INDEX RECIPE block at top of file).
    """
    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        if end >= len(text):
            chunks.append(text[start:].strip())
            break

        # Try to break at a paragraph boundary
        para = text.rfind("\n\n", start + chunk_size // 2, end)
        if para != -1:
            end = para + 2
        else:
            # Try to break at a sentence boundary
            sent = re.search(r'[.!?]\s', text[start + chunk_size // 2:end])
            if sent:
                end = start + chunk_size // 2 + sent.end()

        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        start = end - overlap if end - start > overlap else end

    return chunks


# Outcomes of _read_file (first element of its return tuple).
_READ_OK = "ok"                    # decoded cleanly (text may legitimately be empty)
_READ_UNREADABLE = "unreadable"    # OS-level read failure (e.g. offline cloud file): retry later
_READ_UNDECODABLE = "undecodable"  # bytes are not text we can decode safely: skip + warn once


def _read_file(path):
    """Read a reference file. Returns (status, text, codec) where status is
    one of _READ_OK / _READ_UNREADABLE / _READ_UNDECODABLE, text is "" unless
    OK, and codec is the encoding that decoded the text ("utf-8" or
    "cp1252") — "" unless OK. Callers use the codec to warn (once) when a
    file needed the legacy cp1252 fallback.
    """
    try:
        raw = Path(path).read_bytes()
    except Exception:
        return _READ_UNREADABLE, "", ""
    text, codec = decode_file_bytes(raw)
    if text is None:
        return _READ_UNDECODABLE, "", ""
    return _READ_OK, text, codec


def _build_keyword_cache():
    """Load the full collection into memory for keyword lookups.

    Keeps each chunk's original text plus a lowercased copy. The keyword pass
    scans these directly with regexes (see _keyword_term_matcher) so plurals,
    word forms and CJK substrings can match — an exact-token inverted index
    cannot. A full scan is milliseconds for a few thousand chunks; if a corpus
    ever grows to tens of thousands of chunks, switch to a prefix-lookup
    vocabulary index instead.
    """
    global _keyword_cache
    all_data = _collection.get(include=["documents", "metadatas"])
    all_chunks = {}
    lowered = {}
    for doc, meta in zip(all_data["documents"], all_data["metadatas"]):
        source = meta.get("source_file", "unknown")
        idx = meta.get("chunk_index", 0)
        key = (source, idx)
        all_chunks[key] = doc
        lowered[key] = doc.lower()
    _keyword_cache = {"chunks": all_chunks, "lower": lowered}


def _invalidate_keyword_cache():
    global _keyword_cache
    with _store_lock:
        _keyword_cache = None


def _close_quietly(client):
    """Close a chroma client, ignoring (but logging) failures.

    chromadb pins one System per persist-directory in a CLASS-level dict
    (SharedSystemClient._identifier_to_system) for every open
    PersistentClient — the System holds the resident HNSW index and the
    sqlite handle — and nothing releases it except an explicit close()
    (there is no __del__; a dropped client leaks its refcount forever).
    Every client this module opens must therefore be closed, or its
    companion's index stays resident in RAM for the process lifetime.
    close() is idempotent, and when several clients share a System it only
    decrements the refcount — the System stops when the LAST client
    closes. See the RECYCLE note in init_vector_store for why a stopped
    System must also be reopened fresh after subprocess writes.
    """
    if client is None:
        return
    try:
        client.close()
    except Exception as e:
        print(f"⚠️ vectors: closing chroma client failed "
              f"(its System may stay resident in RAM): {e}")


def _activate_store(client, collection, chunk_size, companion_name):
    """Atomically make (client, collection) the active store for queries.

    Also closes the OUTGOING active client (under the lock), so at most one
    chroma System — the active companion's — stays resident per process:
    when the companion changed, closing drops the old path's refcount to
    zero and frees its index + sqlite handle; when this is a refresh of the
    SAME companion, the incoming client already holds a refcount on the
    same System, so the close is a pure decrement and the System survives.
    A search in flight is safe: search_vectors holds _store_lock for the
    whole query, so the old client can never be closed underneath one.
    """
    global _client, _collection, _chunk_size, _active_companion_name, _keyword_cache
    with _store_lock:
        if _client is not None and _client is not client:
            _close_quietly(_client)
        _client = client
        _collection = collection
        _chunk_size = chunk_size
        _active_companion_name = companion_name
        _keyword_cache = None


def _deactivate_store():
    """Atomically clear the active store (init failure path).

    Closes the active client too, so a failed init also releases that
    companion's resident index/handle — search is down until the next
    successful init either way (see init_vector_store's except path).
    """
    global _client, _collection, _active_companion_name, _keyword_cache
    with _store_lock:
        _close_quietly(_client)
        _client = None
        _collection = None
        _active_companion_name = None
        _keyword_cache = None


# ── Public API ───────────────────────────────────────────────────────────────

def _run_init_in_subprocess(reference_files, chunk_size, companion_name):
    """Run _init_vector_store_inner in a subprocess to avoid GIL contention.

    The ONNX InferenceSession constructor (loading the 2.1GB bge-m3 model)
    holds the GIL for the entire duration — ~3s on warm cache, potentially
    much longer on cold cache. When run in a thread, this blocks the asyncio
    event loop on the main thread, making the bot unresponsive. A subprocess
    has its own GIL, so the main process's event loop is never blocked.

    The subprocess writes directly to ChromaDB's on-disk format (SQLite +
    vector data). After it finishes, the caller opens the collection in the
    main process for queries.

    Progress prints from the subprocess inherit the parent's stdout/stderr,
    so the user sees the same real-time embedding progress as before.
    """
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    script = (
        "import sys, os, json\n"
        f"sys.path.insert(0, {project_root!r})\n"
        "from modules.vectors import _init_vector_store_inner\n"
        "args = json.loads(os.environ['ALCOVE_VECTOR_INIT_ARGS'])\n"
        "_init_vector_store_inner(args['files'], args['chunk_size'], args['companion'])\n"
    )

    env = os.environ.copy()
    env['ALCOVE_VECTOR_INIT_ARGS'] = json.dumps({
        'files': [str(p) for p in reference_files],
        'chunk_size': chunk_size,
        'companion': companion_name,
    })

    result = subprocess.run(
        [sys.executable, '-u', '-c', script],
        env=env,
        cwd=project_root,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"vector init subprocess exited with code {result.returncode}"
        )


def _open_collection_for_queries(companion_name, chunk_size):
    """Open the ChromaDB collection in the main process for queries.

    Returns (client, collection) — it does NOT touch the module globals; the
    caller publishes the pair with _activate_store() so the swap is atomic.

    Lightweight: PersistentClient opens the SQLite DB,
    get_or_create_collection reads collection metadata. No ONNX model load
    here — the model loads lazily on the first search query.

    Raises RuntimeError when the collection exists but was built with a
    different INDEX RECIPE (callers fall back to the subprocess path, which
    wipes and rebuilds it).
    """
    data_dir, _ = _get_paths(companion_name)
    _ef = _get_embedding_function()
    client = chromadb.PersistentClient(path=str(data_dir))
    try:
        collection = client.get_or_create_collection(
            name=_COLLECTION_NAME,
            embedding_function=_ef,
            metadata=_collection_metadata(chunk_size),
        )
        stored_hash = (collection.metadata or {}).get("index_recipe_hash")
        expected_hash = _recipe_hash(_recipe(chunk_size))
        if stored_hash != expected_hash:
            raise RuntimeError(
                f"collection recipe mismatch (stored={stored_hash}, "
                f"expected={expected_hash}) — needs rebuild"
            )
        return client, collection
    except BaseException:
        # Close on every non-return exit: this raise is exactly the
        # recipe-mismatch path that falls back to a subprocess wipe +
        # rebuild, and a leaked client here would pin the OLD System
        # (and its stale in-memory index) for the process lifetime —
        # the post-rebuild reopen would then reuse the stale state.
        _close_quietly(client)
        raise


def _estimate_chunks_to_embed(reference_files, chunk_size, companion_name):
    """Read-only: how many chunks a sync would embed, or None when unsure.

    None means "use the subprocess": the store needs a recipe wipe / rebuild,
    the manifest is stale, or anything failed while checking. Mirrors the
    per-chunk checksum diff in _init_vector_store_inner (missing or changed
    chunk => embed); it does not modify the collection.
    """
    try:
        data_dir, _ = _get_paths(companion_name)
        current_hash = _recipe_hash(_recipe(chunk_size))
        manifest, stored_recipe = _load_manifest(companion_name)
        if stored_recipe != current_hash:
            return None
        client = chromadb.PersistentClient(path=str(data_dir))
        # This client must be closed on EVERY exit (see _close_quietly):
        # for the active companion it shares the active store's System (so
        # close is a pure refcount decrement), but for a NON-active one it
        # is the only thing keeping that path's System resident.
        try:
            collection = client.get_collection(
                name=_COLLECTION_NAME, embedding_function=_get_embedding_function())
            if (collection.metadata or {}).get("index_recipe_hash") != current_hash:
                return None
            if manifest and collection.count() == 0:
                return None

            total = 0
            for fp in sorted({str(p) for p in reference_files}):
                sig = _file_signature(fp)
                if sig is None or manifest.get(fp) == sig:
                    continue
                status, text, _codec = _read_file(fp)
                if status != _READ_OK:
                    continue
                chunks = _chunk_text(text, chunk_size=chunk_size) if text.strip() else []
                existing = collection.get(where={"source_file": fp}, include=["metadatas"])
                stored = {m.get("chunk_index"): m.get("chunk_checksum")
                          for m in existing["metadatas"]}
                for i, c in enumerate(chunks):
                    if stored.get(i) != hashlib.md5(c.encode("utf-8")).hexdigest():
                        total += 1
            return total
        finally:
            _close_quietly(client)
    except Exception:
        return None


def init_vector_store(reference_files, chunk_size=None, companion_name="default",
                      block_search=True):
    """Initialize or reopen the ChromaDB vector store and sync with reference_files.

    - Embeds new or changed chunks (per-chunk checksum diffing)
    - Removes chunks for files no longer in reference_files
    - Skips unchanged files (manifest-based change detection)
    - Fast path: when the manifest already matches reference_files and the
      index recipe, skips the subprocess entirely and just reopens the
      collection in-process (~100ms vs ~seconds)

    chunk_size=None resolves to state.SEARCH_REFERENCES_CHUNK_SIZE so every
    caller (boot, resync, !switchCompanion, search.py) uses the same value —
    chunk size is part of the INDEX RECIPE, so callers that disagreed would
    make the store rebuild back and forth.

    Thread-safe: acquires state._vector_init_lock so concurrent callers
    (boot, !switchCompanion, auto_discover_paths_task, search.py's dynamic
    companion-mismatch reload) serialize — two inits never overlap and
    corrupt ChromaDB state.

    block_search: when True (default, used by boot/cold-init/migration paths),
    sets state.SEARCH_INITIALIZING for the duration so search.inject_search_context
    skips the search step and keeps the bot responsive to prompts during long
    embeddings. When False (used by the periodic auto_discover_paths_task
    refresh and !switchCompanion resyncs of already-built stores), the flag is
    NOT set — search keeps using the existing vectors in
    the database while changed/new chunks are embedded in the background. This
    avoids blocking search during routine refreshes, since the
    collection already has usable vectors.

    The heavy embedding work (ONNX model load + per-chunk inference + ChromaDB
    writes) runs in a SUBPROCESS to avoid GIL contention with the main
    process's asyncio event loop. After the subprocess finishes, the main
    process opens the ChromaDB collection for queries (lightweight — SQLite
    open + metadata read, no ONNX model load; the model loads lazily on the
    first search query). The new (client, collection) pair is published with
    _activate_store(), which takes _store_lock only for the instant of the
    swap.

    After a SUBPROCESS sync of the ACTIVE companion, the resident chroma
    System is recycled (dropped + reopened) before publication: the
    subprocess wrote from outside this process, so the resident System's
    in-memory index is stale and would silently miss the new chunks. See
    the RECYCLE note at the recycle site. _activate_store also closes the
    outgoing active client, so at most one companion's System stays
    resident per process.
    """
    from . import state
    if chunk_size is None:
        chunk_size = _default_chunk_size()
    _ref_list = [str(p) for p in reference_files]
    print(f"🔎 vectors: init requested for companion '{companion_name}' "
          f"({len(_ref_list)} reference file(s))"
          f"{' — non-blocking, search stays live' if not block_search else ''}")
    with state._vector_init_lock:
        if block_search:
            state.SEARCH_INITIALIZING = True
        # Invalidate the in-memory keyword cache up front for non-blocking
        # refreshes so searches during the refresh rebuild it from the live
        # collection (tolerating momentary inconsistency) instead of using
        # stale data while chunks are deleted/added.
        if not block_search:
            _invalidate_keyword_cache()
        try:
            _opened = None  # (client, collection) once the fast path succeeds
            if _store_manifest_unchanged(_ref_list, companion_name, chunk_size):
                # Fast path: a subprocess sync would be a no-op, so reopen
                # the collection in-process instead. This is what makes
                # awaiting a companion switch in search.py cheap. If the
                # reopen fails (e.g. an embedding-function conflict or a
                # recipe mismatch the manifest couldn't predict) or the
                # collection is unexpectedly empty (e.g. chroma.sqlite3
                # deleted while manifest.txt was kept), fall through to the
                # full subprocess path below, which recovers.
                try:
                    _client_try, _coll_try = _open_collection_for_queries(companion_name, chunk_size)
                    if not _ref_list or _coll_try.count() > 0:
                        _opened = (_client_try, _coll_try)
                        print(f"🔎 vectors: fast reopen for companion "
                              f"'{companion_name}' — manifest unchanged, "
                              f"skipping subprocess sync")
                except Exception as _fast_err:
                    print(f"🔎 vectors: fast reopen failed for companion "
                          f"'{companion_name}' ({_fast_err}) — falling back "
                          f"to subprocess sync")
            if _opened is None:
                # Small syncs (e.g. one appended journal entry => 1-2 chunks)
                # run in-process when this process already holds the model, so
                # no second model copy is loaded in a subprocess. A sync that
                # embeds nothing never touches the model, so it also stays
                # in-process. Everything else (cold build, recipe wipe, large
                # change, model not loaded here) uses the subprocess.
                _ef_shared = _get_embedding_function()
                _n_embed = _estimate_chunks_to_embed(_ref_list, chunk_size, companion_name)
                _in_process = (
                    _n_embed is not None
                    and _n_embed <= _IN_PROCESS_SYNC_MAX_CHUNKS
                    and (_n_embed == 0 or _ef_shared.is_loaded())
                )
                _used_subprocess = False
                if _in_process:
                    print(f"🔎 vectors: in-process sync for companion "
                          f"'{companion_name}' ({_n_embed} chunk(s) to embed, "
                          f"model {'already loaded' if _ef_shared.is_loaded() else 'not needed'})")
                    try:
                        _init_vector_store_inner(_ref_list, chunk_size, companion_name,
                                                 ef=_ef_shared)
                    except Exception as _inproc_err:
                        print(f"🔎 vectors: in-process sync failed ({_inproc_err}) — "
                              f"falling back to subprocess sync")
                        _run_init_in_subprocess(_ref_list, chunk_size, companion_name)
                        _used_subprocess = True
                else:
                    _run_init_in_subprocess(_ref_list, chunk_size, companion_name)
                    _used_subprocess = True
                if _used_subprocess and _active_companion_name == companion_name:
                    # RECYCLE after a subprocess sync: the subprocess wrote
                    # the store from OUTSIDE this process, so the System
                    # resident for this path (the active store, when this
                    # is a refresh of the active companion) holds a STALE
                    # in-memory HNSW index that would never see the new
                    # chunks — searches would silently miss them until
                    # restart. Dropping the active store closes the last
                    # client on that path, which stops the System, so the
                    # reopen below loads a fresh index from disk. Reads of
                    # the module globals happen under _store_lock, so
                    # nothing can observe the (brief) absence but a
                    # skipped search. (In-process syncs need no recycle:
                    # they mutate the SAME System the active store uses.)
                    # _active_companion_name is read without _store_lock,
                    # but only init_vector_store (holding _vector_init_lock,
                    # which we hold) ever changes it.
                    print(f"🔎 vectors: recycling resident chroma System for "
                          f"'{companion_name}' after subprocess sync")
                    _deactivate_store()
                _opened = _open_collection_for_queries(companion_name, chunk_size)
            _activate_store(_opened[0], _opened[1], chunk_size, companion_name)
        except Exception as e:
            print(f"⚠️ vector store init failed for companion '{companion_name}' (search will be unavailable): {e}")
            _deactivate_store()
        finally:
            if block_search:
                state.SEARCH_INITIALIZING = False
    # Invalidate again at the end so the cache reflects the freshly written
    # chunks regardless of which path was taken.
    _invalidate_keyword_cache()


def _delete_collection_for_rebuild(client, companion_name):
    """Delete the existing collection so it can be rebuilt from scratch.

    A failed wipe must never be mistaken for a successful one: if the old
    collection survived but the caller still discarded the manifest and
    re-stamped it with the new recipe hash, every chunk's checksum would
    then "match" and nothing would re-embed — the store would permanently
    serve the OLD recipe's vectors while logging "rebuilding" on every
    boot. So on failure we log, retry once, and re-raise so init fails
    loudly (search visibly down) instead of silently serving stale
    vectors. The manifest is only reset after a confirmed successful
    delete (see _open_or_reset_collection).
    """
    for attempt in (1, 2):
        try:
            client.delete_collection(name=_COLLECTION_NAME)
            return
        except Exception as e:
            print(f"⚠️ vectors: delete_collection failed for companion "
                  f"'{companion_name}' (attempt {attempt}/2): {e}")
    raise RuntimeError(
        f"Could not delete the old vector collection for companion "
        f"'{companion_name}'. The store was NOT wiped and the manifest was "
        f"NOT re-stamped — refusing to rebuild on top of a possibly-live old "
        f"collection. This is often a concurrent ChromaDB lock (close other "
        f"Alcove processes that have the same store open) or a permissions "
        f"problem. Fix the underlying error and restart; search stays "
        f"disabled until the rebuild actually succeeds."
    )


def _open_or_reset_collection(client, ef, companion_name, chunk_size):
    """Subprocess-side: return (collection, wiped) for the current INDEX RECIPE.

    An existing collection whose stored recipe hash differs from the current
    one (or that has none — a store built before recipe versioning) is deleted
    and recreated empty, stamped with the current recipe. `wiped` tells the
    caller to discard the manifest. An embedding-function conflict (very old
    installs built with Chroma's DefaultEmbeddingFunction) is handled the same
    way — the old vectors are in an incompatible space, so rebuilding is
    always safe.
    """
    current = _recipe(chunk_size)
    current_hash = _recipe_hash(current)
    wiped = False

    existing = None
    try:
        existing = client.get_collection(name=_COLLECTION_NAME, embedding_function=ef)
    except Exception as _get_err:
        _msg = str(_get_err).lower()
        if "embedding function" in _msg and "conflict" in _msg:
            print(f"⚠️ Embedding function conflict detected — wiping old "
                  f"collection and rebuilding for companion '{companion_name}'.")
            _delete_collection_for_rebuild(client, companion_name)
            wiped = True
        # any other error => collection does not exist yet; created below.

    if existing is not None:
        meta = existing.metadata or {}
        if meta.get("index_recipe_hash") != current_hash:
            print(f"⚠️ Index recipe changed for companion '{companion_name}' — "
                  f"rebuilding vector store from scratch.")
            print(f"   what changed: {_describe_recipe_diff(meta.get('index_recipe'), current)}")
            _delete_collection_for_rebuild(client, companion_name)
            wiped = True
            existing = None

    if wiped:
        print(f"   ⏳ This may take a few minutes depending on how much reference data you have "
              f"and your hardware. Progress will be shown below.")

    if existing is not None:
        return existing, False
    collection = client.get_or_create_collection(
        name=_COLLECTION_NAME,
        embedding_function=ef,
        metadata=_collection_metadata(chunk_size),
    )
    return collection, wiped


def _init_vector_store_inner(reference_files, chunk_size, companion_name, ef=None):
    """Internal implementation of init_vector_store. Errors are caught by the caller.

    Normally runs inside the init subprocess (see _run_init_in_subprocess); for
    small syncs init_vector_store calls it in-process with the shared, already
    loaded embedding function (ef). Either way it uses local variables rather
    than the module-level query store.

    Opens its own PersistentClient and closes it on EVERY exit path (see
    _close_quietly): this also runs IN-PROCESS, where an unclosed client
    would pin the companion's System — index + sqlite handle — for the
    process lifetime. The body lives in
    _init_vector_store_inner_with_client so the close is a wrapper concern.
    """
    data_dir, _ = _get_paths(companion_name)
    data_dir.mkdir(parents=True, exist_ok=True)

    _ef = ef if ef is not None else _get_embedding_function()
    _client_local = chromadb.PersistentClient(path=str(data_dir))
    try:
        _init_vector_store_inner_with_client(
            _client_local, _ef, reference_files, chunk_size, companion_name)
    finally:
        _close_quietly(_client_local)


def _init_vector_store_inner_with_client(_client_local, _ef, reference_files,
                                         chunk_size, companion_name):
    """_init_vector_store_inner's body, on a caller-owned client.

    The caller opens the PersistentClient and closes it in a finally;
    everything below uses the passed-in client (never the module-level
    query store) and must not stash it anywhere that outlives this call.
    """
    manifest, stored_recipe = _load_manifest(companion_name)

    # Recipe check (see INDEX RECIPE block at top of file): wipes the
    # collection in place when the stored recipe differs from the current one.
    _collection_local, _wiped = _open_or_reset_collection(
        _client_local, _ef, companion_name, chunk_size)
    if _wiped:
        manifest = {}
    elif stored_recipe != _recipe_hash(_recipe(chunk_size)):
        # Collection recipe is current but the manifest is old/missing its
        # recipe line. Re-examine every file; unchanged chunks are still
        # skipped via their per-chunk checksums, so this costs no embedding.
        manifest = {}

    # Local alias keeps the rest of this (long) function unchanged.
    _collection = _collection_local

    # A non-empty manifest with an empty collection means the manifest is
    # stale — e.g. the ChromaDB database was deleted while manifest.txt was
    # kept. Reset it so the skip logic below re-embeds everything instead of
    # skipping every file against a wiped collection. Known benign edge: if
    # every reference file is empty/skipped (so the collection is legitimately
    # empty but the manifest records them), this resets the manifest on each
    # sync — it re-examines the files and embeds nothing, which is cheap.
    if manifest and _collection.count() == 0:
        print(f"  ⚠️  vectors: manifest lists {len(manifest)} file(s) but the "
              f"collection is empty — treating manifest as stale and "
              f"re-embedding from scratch")
        manifest = {}

    current_files = {str(p) for p in reference_files}

    # ── Remove stale chunks (files no longer in reference_files) ──
    existing_meta = _collection.get(include=["metadatas"])
    if existing_meta["ids"]:
        source_files_in_db = set()
        for meta in existing_meta["metadatas"]:
            sf = meta.get("source_file", "")
            source_files_in_db.add(sf)

        stale_sources = source_files_in_db - current_files
        if stale_sources:
            for stale_src in stale_sources:
                stale_ids = [
                    mid for mid, meta in zip(existing_meta["ids"], existing_meta["metadatas"])
                    if meta.get("source_file") == stale_src
                ]
                if stale_ids:
                    _collection.delete(ids=stale_ids)
                    print(f"  🗑️  vectors: removed stale chunks for {stale_src} "
                          f"({len(stale_ids)} chunk(s))")
            # Remove stale entries from manifest
            manifest = {fp: sig for fp, sig in manifest.items() if fp in current_files}

    # ── Embed new or changed files (chunk-level diffing) ──
    # First pass: identify which files need examination so we can show a
    # progress meter (file X of Y). Reading + chunking is cheap relative
    # to the ONNX embedding call, so we chunk upfront to get an accurate
    # chunk count. A file is examined when its file-signature (mtime+size)
    # differs from the manifest — but within an examined file, individual
    # chunks are only re-embedded when their chunk_checksum (md5 of the
    # chunk text) differs from the stored value, so a small edit to a
    # large file only re-embeds the changed chunks instead of the whole
    # file. Unchanged chunks are left untouched and never logged.
    files_to_embed = []
    skipped = 0
    for filepath in sorted(current_files):
        sig = _file_signature(filepath)
        if sig is None:
            print(f"  ⚠️  vectors: cannot stat {filepath}, skipping")
            continue
        if manifest.get(filepath) == sig:
            skipped += 1
            continue
        status, text, codec = _read_file(filepath)
        if status == _READ_UNREADABLE:
            # Transient OS-level failure (e.g. a cloud-synced file that is
            # offline). Leave the file's existing chunks AND its manifest
            # entry untouched so it is retried on the next sync — deleting
            # its chunks here would turn a flaky read into data loss.
            print(f"  ⚠️  vectors: cannot read {filepath}, skipping (existing chunks kept; will retry)")
            continue
        if status == _READ_UNDECODABLE:
            # Not valid UTF-8/16/32 or cp1252 text (or binary). Indexing a
            # lossy decode would put garbage in the store, so skip it. Existing
            # chunks are left alone. The signature IS recorded in the manifest
            # so this warning prints once per file change, not every sync.
            print(f"  ⚠️  vectors: {filepath} is not valid UTF-8/UTF-16 text — skipped "
                  f"(re-save it as UTF-8 to index it)")
            manifest[filepath] = sig
            continue
        if codec == CODEC_CP1252:
            # Decoded via the legacy fallback. Index it, but recommend
            # re-saving as UTF-8. Like the undecodable warning above, the
            # manifest signature keeps this to once per file change.
            print(f"  📊  vectors: {filepath} is Windows-1252 — indexed via "
                  f"legacy fallback; re-saving it as UTF-8 is recommended")
        # An empty / whitespace-only file legitimately has ZERO chunks. It is
        # NOT skipped: flowing through with chunks=[] makes the per-file diff
        # below delete every old chunk for it (so an edited-to-empty file stops
        # being retrieved) and records its signature in the manifest.
        chunks = _chunk_text(text, chunk_size=chunk_size) if text.strip() else []
        files_to_embed.append((filepath, sig, chunks))

    embedded_files = 0
    total_chunks_reembedded = 0
    _embed_start = time.time()

    if files_to_embed:
        print(f"  📊 vectors: {len(files_to_embed)} file(s) to examine, "
              f"{skipped} unchanged file(s) skipped")

    for file_idx, (filepath, sig, chunks) in enumerate(files_to_embed, 1):
        _basename = os.path.basename(filepath)
        _num_chunks = len(chunks)
        _file_start = time.time()

        # Compute checksums for the new chunking so we can diff against
        # the stored per-chunk checksums in ChromaDB metadata.
        new_checksums = [hashlib.md5(c.encode("utf-8")).hexdigest() for c in chunks]
        new_indices = set(range(_num_chunks))

        # Fetch existing chunks for this file so we can diff per chunk
        # rather than re-embedding the whole file. where= filters on
        # source_file, which every chunk carries.
        existing_for_file = _collection.get(
            where={"source_file": filepath},
            include=["metadatas"],
        )
        existing_by_index = {}  # chunk_index -> (id, stored_checksum)
        for mid, meta in zip(existing_for_file["ids"], existing_for_file["metadatas"]):
            idx = meta.get("chunk_index")
            if idx is None:
                continue
            existing_by_index[idx] = (mid, meta.get("chunk_checksum"))

        # Classify each new chunk index against the stored checksum.
        # A missing stored checksum (old chunk predating this feature)
        # is treated as changed, so the checksum gets backfilled on the
        # file's first change after this code ships.
        ids_to_delete = []
        chunks_to_embed = []  # list of (index, text, checksum)
        _new_count = 0
        _changed_count = 0
        _unchanged_in_file = 0
        for i, (text_chunk, chk) in enumerate(zip(chunks, new_checksums)):
            existing = existing_by_index.get(i)
            if existing is None:
                chunks_to_embed.append((i, text_chunk, chk))
                _new_count += 1
            elif existing[1] == chk:
                _unchanged_in_file += 1
            else:
                ids_to_delete.append(existing[0])
                chunks_to_embed.append((i, text_chunk, chk))
                _changed_count += 1

        # Chunks that existed in the DB but are no longer in the file
        # (file shrank, or chunking shifted). Delete by id; no re-embed.
        _removed_count = 0
        for i in existing_by_index:
            if i not in new_indices:
                ids_to_delete.append(existing_by_index[i][0])
                _removed_count += 1

        if ids_to_delete:
            _collection.delete(ids=ids_to_delete)

        # Embed only the changed/new chunks in sub-batches so we can
        # print chunk-level progress within each file. We call the
        # embedding function directly (_ef.embed_documents), then pass
        # the pre-computed embeddings to _collection.add(embeddings=...)
        # so ChromaDB doesn't re-embed. Unchanged chunks skip this entirely.
        all_ids = []
        all_docs = []
        all_metas = []
        all_embeddings = []

        # Print progress every _PROGRESS_EVERY_CHUNKS chunks, or on the
        # last batch of each file. Kept low (every 1-2 chunks) because
        # bge-m3 on CPU is slow (~0.5-1s per chunk) and the user needs
        # frequent feedback that the process is alive.
        _PROGRESS_EVERY_CHUNKS = 2
        _chunks_done_in_file = 0
        _last_printed_at = 0
        _batch_timer = time.time()

        for batch_start in range(0, len(chunks_to_embed), _BGE_M3_BATCH_SIZE):
            batch_end = min(batch_start + _BGE_M3_BATCH_SIZE, len(chunks_to_embed))
            batch = chunks_to_embed[batch_start:batch_end]
            batch_texts = [b[1] for b in batch]
            batch_ids = [f"{filepath}::chunk{b[0]}" for b in batch]
            batch_metas = [{"source_file": filepath,
                            "chunk_index": b[0],
                            "chunk_checksum": b[2]} for b in batch]

            batch_embeddings = _ef.embed_documents(batch_texts)

            all_ids.extend(batch_ids)
            all_docs.extend(batch_texts)
            all_metas.extend(batch_metas)
            all_embeddings.extend(batch_embeddings)

            _chunks_done_in_file += len(batch)
            _is_last_batch = batch_end >= len(chunks_to_embed)
            if (_chunks_done_in_file - _last_printed_at >= _PROGRESS_EVERY_CHUNKS
                    or _is_last_batch):
                _batch_elapsed = time.time() - _batch_timer
                _chunks_in_batch = _chunks_done_in_file - _last_printed_at
                _per_chunk = _batch_elapsed / max(_chunks_in_batch, 1)
                print(f"  📄 vectors: [{file_idx}/{len(files_to_embed)}] {_basename} "
                      f"— embedding {_chunks_done_in_file}/{len(chunks_to_embed)} "
                      f"({_per_chunk:.1f}s/chunk)")
                _last_printed_at = _chunks_done_in_file
                _batch_timer = time.time()

        if all_ids:
            _collection.add(
                ids=all_ids,
                documents=all_docs,
                metadatas=all_metas,
                embeddings=all_embeddings,
            )

        manifest[filepath] = sig
        embedded_files += 1
        total_chunks_reembedded += len(chunks_to_embed)
        _file_elapsed = time.time() - _file_start
        print(f"  ✅ vectors: [{file_idx}/{len(files_to_embed)}] {_basename} "
              f"done — {_changed_count} re-embedded, {_new_count} new, "
              f"{_removed_count} removed, {_unchanged_in_file} unchanged "
              f"in {_file_elapsed:.1f}s")

    _save_manifest(manifest, companion_name, chunk_size)

    total = _collection.count()
    if embedded_files:
        _elapsed = time.time() - _embed_start
        print(f"  🔎 vectors: store ready — {total} chunks total "
              f"({embedded_files} file(s) examined, "
              f"{total_chunks_reembedded} chunk(s) re-embedded, "
              f"{skipped} unchanged) "
              f"in {_elapsed:.1f}s")
    else:
        print(f"  🔎 vectors: store ready — {total} chunks total "
              f"({embedded_files} file(s) examined, {skipped} unchanged)")


# ── Keyword-pass term matching ───────────────────────────────────────────────
# The keyword pass used to look query words up in an exact-token inverted
# index. That could not match plurals/word forms ("parrot" vs "parrots") and
# was useless for CJK, where \w+ turns a whole run of characters into one
# "word". Terms are now compiled to small matchers that scan the lowercased
# chunk text directly:
#   * spaced scripts (Latin etc.): min length 3, a light suffix stem, matched
#     as a word-START prefix (\bstem) so plurals / -ing / -ed / possessives hit
#     without matching mid-word;
#   * CJK: overlapping 2-character substrings (bigrams); a term matches a chunk
#     when at least half of its bigrams occur in it. No word splitter needed.
# The keyword_selectivity filter still drops terms that match too many chunks,
# which also neutralises very common bigrams.

_CJK_RE = re.compile(
    r"[\u2e80-\u2fdf\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]+"
)


def _light_stem(w):
    """Very light English-ish stemmer used with word-start prefix matching.

    Deliberately conservative: it only needs to turn plural / -ing / -ed forms
    into a prefix the other forms share. Returns w unchanged when stripping
    would leave a stem too short to be discriminating.
    """
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"                      # studies -> study
    if w.endswith("ing"):
        base = w[:-3]
        if len(base) >= 4:                       # string -> (kept), walking -> walk
            if base[-1] == base[-2] and base[-1] not in "aeiou":
                base = base[:-1]                 # running -> run
            return base
        return w
    if w.endswith("ed") and len(w[:-2]) >= 4:
        return w[:-2]                            # walked -> walk
    if w.endswith("es") and len(w[:-2]) >= 3:
        return w[:-2]                            # boxes -> box
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]                            # parrots -> parrot
    return w


def _keyword_term_matcher(word):
    """Compile one query word to a predicate over a LOWERCASED chunk text.

    Returns None when the term is unusable (too short / only punctuation).
    """
    w = re.sub(r"^\W+|\W+$", "", word.strip().lower())   # strip edge punctuation
    if not w:
        return None

    cjk_runs = _CJK_RE.findall(w)
    if cjk_runs:
        grams = []
        for run in cjk_runs:
            for i in range(len(run) - 1):
                grams.append(run[i:i + 2])
        grams = list(dict.fromkeys(grams))
        if not grams:                  # only single CJK characters: too common
            return None
        need = max(1, (len(grams) + 1) // 2)
        return lambda doc, _g=grams, _n=need: sum(1 for g in _g if g in doc) >= _n

    if len(w) < 3:
        return None
    pattern = re.compile(r"\b" + re.escape(_light_stem(w)))
    return lambda doc, _p=pattern: _p.search(doc) is not None


def search_vectors(query, max_results=5, max_chars=0, maximize_context=False, max_distance=0.8, keyword_selectivity=0.10,
                   expected_companion=None, semantic_query=None):
    """Hybrid search: keyword pass (selective term matches) + vector pass
    (semantic neighbors). Returns (result_text, chunk_count, raw_chunks,
    raw_chars, collection_total, relevant_count), or ("", 0, 0, 0, 0, 0).
    result_text is the RAW joined chunks — the caller (search.inject_search_context)
    wraps it in the standard SEARCH CONTEXT fence exactly once via
    prompt_sections.wrap_search_context (the old double-wrap bug lived here).

    Keyword pass: each query word is compiled by _keyword_term_matcher (plural /
    word-form aware for spaced scripts, bigram substring for CJK) and matched
    against all chunks. Words that match more than keyword_selectivity
    fraction of the collection are considered too common (poor discriminators)
    and their chunks are only kept if the chunk also matches at least one
    selective keyword.

    Vector pass: queries ChromaDB embeddings and filters by max_distance.
    Catches semantically related chunks the keywords would miss (e.g.,
    searching "bird" finds "colorful parrot").

    Results are merged: keyword matches first (authoritative), then
    vector-only matches, deduplicated by (source_file, chunk_index).
    max_results=0 means determine automatically. max_chars=0 means unlimited.

    semantic_query: optional natural-language query for the VECTOR pass only.
    Dense embeddings match descriptive text far better than a bag of keywords,
    so callers that have both pass the keywords as `query` (lexical pass) and
    a one-sentence description as `semantic_query`. When None the vector pass
    embeds `query`, as before.

    expected_companion: when given, the search only runs if that companion's
    store is the active one. The whole search runs under _store_lock, so a
    concurrent companion switch (which swaps the store under the same lock)
    can never change the collection mid-search; on a mismatch we return empty
    rather than inject another companion's reference text into this prompt.
    """
    try:
        with _store_lock:
            if expected_companion is not None and _active_companion_name != expected_companion:
                print(f"🔎 vector search skipped — active store is "
                      f"'{_active_companion_name}', expected '{expected_companion}' "
                      f"(companion switched)")
                return "", 0, 0, 0, 0, 0
            if _collection is None or _collection.count() == 0:
                return "", 0, 0, 0, 0, 0
            return _search_vectors_inner(
                query, max_results, max_chars, maximize_context,
                max_distance, keyword_selectivity,
                semantic_query=semantic_query,
            )
    except Exception as e:
        print(f"⚠️ vector search failed (non-fatal): {e}")
        return "", 0, 0, 0, 0, 0


def _search_vectors_inner(query, max_results, max_chars, maximize_context, max_distance, keyword_selectivity,
                          semantic_query=None):
    """Internal implementation of search_vectors. Errors are caught by the caller."""
    collection_total = _collection.count()

    # ── Keyword pass ────────────────────────────────────────────────────────
    # Extract individual search words from the query, filtering out very
    # short or common words that would match almost everything.
    # _STOP_WORDS commented out — extract_search_keywords already sends concise
    # terms, and the keyword_selectivity filter demotes low-value matches
    # regardless. Re-enable if needed.
    # _STOP_WORDS = {
    #     "a", "an", "the", "and", "or", "but", "is", "are", "was", "were",
    #     "be", "been", "being", "have", "has", "had", "do", "does", "did",
    #     "will", "would", "could", "should", "may", "might", "shall", "can",
    #     "to", "of", "in", "for", "on", "with", "at", "by", "from", "as",
    #     "into", "through", "during", "before", "after", "above", "below",
    #     "between", "out", "off", "over", "under", "again", "further",
    #     "then", "once", "here", "there", "when", "where", "why", "how",
    #     "all", "each", "every", "both", "few", "more", "most", "other",
    #     "some", "such", "no", "nor", "not", "only", "own", "same", "so",
    #     "than", "too", "very", "just", "because", "if", "about", "up",
    #     "it", "its", "i", "me", "my", "we", "us", "our", "you", "your",
    #     "he", "him", "his", "she", "her", "they", "them", "their", "this",
    #     "that", "these", "those", "what", "which", "who", "whom",
    # }
    # Compile each distinct query word to a matcher (see _keyword_term_matcher).
    # Words that can't form a usable matcher (too short, only punctuation) drop out.
    term_matchers = {}   # display word -> predicate over lowercased chunk text
    _seen_terms = set()
    for w in re.split(r"\s+", query.strip()):
        _norm = re.sub(r"^\W+|\W+$", "", w.lower())
        if not _norm or _norm in _seen_terms:
            continue
        m = _keyword_term_matcher(w)
        if m is None:
            continue
        _seen_terms.add(_norm)
        term_matchers[w] = m
    query_words = list(term_matchers)

    keyword_hits = {}  # (source_file, chunk_index) -> document_text
    if query_words:
        if _keyword_cache is None:
            _build_keyword_cache()
        all_chunks = _keyword_cache["chunks"]
        lowered_chunks = _keyword_cache["lower"]

        # One pass per term over the in-memory lowercased chunks.
        word_chunk_sets = {}
        word_match_counts = {}
        for w in query_words:
            matcher = term_matchers[w]
            matched = {key for key, low in lowered_chunks.items() if matcher(low)}
            word_match_counts[w] = len(matched)
            if matched:
                word_chunk_sets[w] = matched

        max_common_hits = collection_total * keyword_selectivity
        selective_words = {w for w, c in word_match_counts.items() if c <= max_common_hits}
        common_words = {w for w, c in word_match_counts.items() if c > max_common_hits}

        if common_words:
            print(f"🔎 keyword pass: common words dropped (>{keyword_selectivity:.0%} of "
                  f"{collection_total}): "
                  + ", ".join(f"{w!r} ({word_match_counts[w]})" for w in common_words))

        selective_scores = {}
        for w in selective_words:
            for key in word_chunk_sets.get(w, ()):
                selective_scores[key] = selective_scores.get(key, 0) + 1

        # Keep chunks that match at least one selective keyword.
        # Chunks that ONLY match common keywords are dropped.
        kept_keys = set()
        for w in selective_words:
            if w in word_chunk_sets:
                kept_keys.update(word_chunk_sets[w])

        # Also keep chunks that match BOTH a common keyword AND a selective one
        # (they're already in kept_keys from the selective word above).
        # Chunks matching ONLY common words are excluded.

        # Cap keyword hits when not maximizing context (mirrors vector pass cap)
        keyword_cap = max(15, collection_total * 15 // 100) if not maximize_context else 0
        if keyword_cap and len(kept_keys) > keyword_cap:
            sorted_keys = sorted(kept_keys, key=lambda k: selective_scores.get(k, 0), reverse=True)
            kept_keys = set(sorted_keys[:keyword_cap])
            print(f"🔎 keyword pass: capped at {keyword_cap} (15% of {collection_total}), "
                  f"trimmed {len(sorted_keys) - keyword_cap} lowest-scoring chunks")

        for key in kept_keys:
            keyword_hits[key] = all_chunks[key]

        # Deduplicate for the "before" count
        all_matching_keys = set()
        for s in word_chunk_sets.values():
            all_matching_keys.update(s)

        print(f"🔎 keyword pass: {len(query_words)} search word(s), "
              f"{len(selective_words)} selective / {len(common_words)} common → "
              f"{len(keyword_hits)} chunk(s) kept "
              f"(of {len(all_matching_keys)} raw matches)")

    # ── Vector pass ─────────────────────────────────────────────────────────
    if max_results == 0:
        if maximize_context:
            max_results = collection_total
        else:
            max_results = max(15, collection_total * 15 // 100)

    results = _collection.query(
        query_texts=[semantic_query or query],
        n_results=min(max_results, collection_total),
        include=["documents", "metadatas", "distances"],
    )

    vector_hits = {}  # (source_file, chunk_index) -> (document_text, distance)
    vector_count_before_filter = 0
    if results["documents"] and results["documents"][0]:
        vector_count_before_filter = len(results["documents"][0])
        filtered_dists = []
        for doc, meta, dist in zip(
            results["documents"][0], results["metadatas"][0], results["distances"][0]
        ):
            if dist <= max_distance:
                source = meta.get("source_file", "unknown")
                idx = meta.get("chunk_index", 0)
                vector_hits[(source, idx)] = (doc, dist)
                filtered_dists.append(dist)
        if filtered_dists:
            print(f"🔎 vector pass: {len(vector_hits)}/{vector_count_before_filter} chunks "
                  f"passed distance ≤ {max_distance} "
                  f"(distances: min={min(filtered_dists):.3f} max={max(filtered_dists):.3f})")
        else:
            print(f"🔎 vector pass: 0/{vector_count_before_filter} chunks "
                  f"passed distance ≤ {max_distance}")
    else:
        print(f"🔎 vector pass: no results from ChromaDB")

    # ── Merge: keyword hits first, then vector-only ─────────────────────────
    # Tag each chunk with origin and scoring metadata for priority-ordered output.
    # Tier 0 = keyword (authoritative), Tier 1 = vector-only, Tier 2 = neighbor.
    # _ORIGIN_KEYWORD = 0
    # _ORIGIN_VECTOR = 1
    # _ORIGIN_NEIGHBOR = 2
    merged = {}  # (source_file, chunk_index) -> (doc, tier, score, distance)
    for key, doc in keyword_hits.items():
        score = selective_scores.get(key, 0)
        # Chunks found by both passes keep their real vector distance so
        # overlap chunks can still be ranked by semantic closeness.
        dist = vector_hits[key][1] if key in vector_hits else 0.0
        merged[key] = (doc, 0, score, dist)
    for key, (doc, dist) in vector_hits.items():
        if key not in merged:
            merged[key] = (doc, 1, 0, dist)

    overlap_count = len([k for k in keyword_hits if k in vector_hits])
    keyword_only_count = len(keyword_hits) - overlap_count
    vector_only_count = len([k for k in vector_hits if k not in keyword_hits])
    relevant_count = len(merged)

    print(f"🔎 hybrid merge: {keyword_only_count} keyword-only + "
          f"{overlap_count} both + "
          f"{vector_only_count} vector-only = {relevant_count} total primary chunks")

    if not merged:
        return "", 0, 0, 0, collection_total, 0

    # Collect matched chunks into per-file dicts with metadata
    file_chunks = {}  # source_file → {chunk_index: (doc, tier, score, distance)}
    for (source, idx), (doc, tier, score, dist) in merged.items():
        if source not in file_chunks:
            file_chunks[source] = {}
        file_chunks[source][idx] = (doc, tier, score, dist)

    # ── Neighbor expansion ──────────────────────────────────────────────────
    # Any primary hit can be cut mid-sentence at a chunk boundary, so neighbors
    # are considered for both keyword and vector hits. Keyword hits get priority
    # for neighbor slots since they're more likely to be mid-mention. Only pull
    # the next chunk forward (N+1) since information flows forward across
    # boundaries. Cap total neighbors at max(6, 25% of primary hits).
    _NEIGHBOR_RATIO = 0.25
    _NEIGHBOR_MIN = 6
    max_neighbors = max(_NEIGHBOR_MIN, int(relevant_count * _NEIGHBOR_RATIO))

    # Collect candidate neighbors: keyword hits first (priority), then vector-only
    neighbor_candidates = []  # list of (source, nidx) — keyword candidates first
    vector_only_hits = [k for k in vector_hits if k not in keyword_hits]

    for hit_list in [keyword_hits, vector_only_hits]:
        for (source, idx) in hit_list:
            nidx = idx + 1
            # Skip if already a primary hit or already a candidate
            if nidx in file_chunks.get(source, {}):
                continue
            candidate = (source, nidx)
            if candidate in neighbor_candidates:
                continue
            neighbor_candidates.append(candidate)

    # Trim to cap (keyword candidates are first, so they survive the cut)
    if len(neighbor_candidates) > max_neighbors:
        print(f"🔎 neighbor expansion: trimming {len(neighbor_candidates)} candidates "
              f"to cap of {max_neighbors} (primary={relevant_count}, "
              f"ratio={_NEIGHBOR_RATIO}, min={_NEIGHBOR_MIN})")
        neighbor_candidates = neighbor_candidates[:max_neighbors]

    # Fetch neighbors
    neighbors_fetched = 0
    for source, nidx in neighbor_candidates:
        nid = f"{source}::chunk{nidx}"
        try:
            fetched = _collection.get(ids=[nid], include=["documents"])
            if fetched["documents"]:
                file_chunks[source][nidx] = (fetched["documents"][0], 2, 0, 0.0)
                neighbors_fetched += 1
        except Exception:
            pass

    print(f"🔎 neighbor expansion: {neighbors_fetched} next-chunk neighbor(s) added "
          f"(cap={max_neighbors})")

    # Build result text in priority order so that when max_chars is hit,
    # the least valuable chunks are trimmed first:
    #   Tier 0 (keyword): sorted by selective score descending, then source/idx
    #   Tier 1 (vector):  sorted by distance ascending (closer = better), then source/idx
    #   Tier 2 (neighbor): sorted by source/idx
    raw_chunks = sum(len(chunks) for chunks in file_chunks.values())
    raw_chars = sum(len(v[0].encode("utf-8")) for chunks in file_chunks.values() for v in chunks.values())

    all_entries = []  # list of (tier, score, distance, source, idx, doc)
    for source, chunks in file_chunks.items():
        for idx, (doc, tier, score, dist) in chunks.items():
            all_entries.append((tier, score, dist, source, idx, doc))

    def _entry_sort_key(entry):
        tier, score, dist, source, idx, _ = entry
        if tier == 0:
            return (0, -score, source, idx)
        elif tier == 1:
            return (1, dist, source, idx)
        else:
            return (2, source, idx)

    all_entries.sort(key=_entry_sort_key)

    parts = []
    total_bytes = 0
    total_chunks_used = 0
    current_source = None
    chunk_parts = []

    for tier, score, dist, source, idx, doc in all_entries:
        chunk_bytes = len(doc.encode("utf-8"))
        if max_chars > 0 and total_bytes + chunk_bytes > max_chars:
            if chunk_parts and current_source is not None:
                parts.append(f"[{current_source}]\n" + "\n".join(chunk_parts))
                chunk_parts = []
                current_source = None
            break
        if source != current_source:
            if chunk_parts and current_source is not None:
                parts.append(f"[{current_source}]\n" + "\n".join(chunk_parts))
            chunk_parts = []
            current_source = source
        chunk_parts.append(doc)
        total_bytes += chunk_bytes
        total_chunks_used += 1

    if chunk_parts and current_source is not None:
        parts.append(f"[{current_source}]\n" + "\n".join(chunk_parts))

    if not parts:
        return "", 0, 0, 0, 0, 0

    result = "\n\n".join(parts)
    return result, total_chunks_used, raw_chunks, raw_chars, collection_total, relevant_count


def is_available():
    """Return True if the vector store is initialized and ready for queries.

    Returns False while a (re)build is in progress (state.SEARCH_INITIALIZING),
    even if _collection is non-None, since the collection may be mid-write.
    """
    from . import state
    if state.SEARCH_INITIALIZING:
        return False
    coll = _collection  # snapshot: _activate_store may swap the global at any time
    try:
        return coll is not None and coll.count() > 0
    except Exception:
        # The snapshot can lose a race with a companion switch:
        # _activate_store/_deactivate_store close the outgoing client
        # under _store_lock, and closing stops its System, after which
        # any use of the old collection object raises. A store that
        # closed mid-check is simply not available — report False and
        # let the next message re-init (search.py's companion-mismatch
        # path). Deliberately NOT taking _store_lock here: this runs on
        # the event loop (search.inject_search_context), and a search
        # thread holds that lock for the whole query.
        return False
