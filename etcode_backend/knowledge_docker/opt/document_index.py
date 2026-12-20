"""Index a read-only knowledge folder for keyword (FTS5/BM25) and late-interaction (ColBERT/MaxSim) search.

Adapted from agentic-rag's ``document_index.py`` for the fixed text-only embedding model
``bigdawg003/pplx-embed-v2-late-0.6b-GGUF`` (``pplx-late-Q8_0.gguf``) served by ``llama-server``
with ``--embeddings --pooling none``.

For ``pplx-embed-v2-late-0.6b``:
* Queries are prefixed with ``[Q] `` (token id 248077); documents with ``[D] `` (token id 248078).
* When ``llama-server`` exposes ``/tokenize`` and ``/embeddings``, document punctuation tokens in
  the model's ``MultiVectorMask`` skiplist (ids 0..14, 25..31, 58..63, 90..93) are dropped.
* Each token produces a 128-d vector, L2-normalised and stored as packed float32 (or float16).
* Query-document similarity is scored with MaxSim:
  ``sum_{q in query_tokens} max_{d in doc_tokens} (q . d)``.

Single-vector OpenAI-compatible ``/embeddings`` responses are still supported automatically if a
configured endpoint returns one vector per text (e.g. for tests or custom overrides), storing a
1-token matrix where MaxSim reduces to cosine similarity.

``convert`` / ``document_to_markdown`` / ``image_analysis`` are intentionally excluded.
"""
from __future__ import annotations

import array
import bisect
import fnmatch
import functools
import hashlib
import importlib.util
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

try:
    import numpy
except ImportError:
    numpy = None

SCHEMA_VERSION = "2"
DEFAULT_INDEX_ROOT = "/var/lib/etcode-index"

#: Fixed embedding model for the knowledge base.
PPLX_MODEL_ID = "bigdawg003/pplx-embed-v2-late-0.6b-GGUF"
PPLX_QUERY_PREFIX_ID = 248077
PPLX_DOC_PREFIX_ID = 248078
#: MultiVectorMask punctuation skiplist for documents (per model card).
PPLX_DOC_SKIPLIST = frozenset(
    list(range(0, 15)) + list(range(25, 32)) + list(range(58, 64)) + list(range(90, 94))
)

WIKI_EXTENSIONS = {".wiki", ".mediawiki"}
MARKDOWN_EXTENSIONS = {".md", ".markdown", ".mdx"}
TEXT_EXTENSIONS = {".txt", ".rst", ".adoc", ".org", ".tex", ".csv", ".tsv", ".log"}
CODE_EXTENSIONS = {
    ".py", ".pyi", ".java", ".kt", ".kts", ".groovy", ".gradle", ".scala", ".js", ".mjs", ".cjs", ".ts", ".tsx",
    ".jsx", ".vue", ".svelte", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".go", ".rs", ".rb", ".php", ".swift",
    ".dart", ".lua", ".pl", ".r", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".sql", ".html", ".htm", ".css", ".scss",
    ".less", ".xml", ".xsd", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties",
}
CODE_FILE_NAMES = {"Dockerfile", "DOCKERFILE", "Makefile", "Jenkinsfile", "Vagrantfile"}
IGNORED_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache",
                ".pytest_cache", ".tox", ".idea", ".gradle", ".agenticrag"}
IGNORE_FILES = (".gitignore", ".indexignore")

MAX_FILE_BYTES = 10 * 1024 * 1024
MIN_CHUNK_LENGTH = 100
EMBEDDING_BATCH = 8
EMBEDDING_TIMEOUT_S = 300
EMBEDDING_ATTEMPTS = 2
RETRY_DELAY_S = 5
MAX_LISTED = 20
RRF_K = 60
MAX_TOP_K = 50
SNIPPET_CHARS = 300

BREAKS = {
    "markdown": [re.compile(r"\n(?=#{1,6} )"), re.compile(r"\n[ \t\r]*\n"), re.compile(r"\n"), re.compile(r"\s")],
    "wiki": [re.compile(r"\n(?=={2,6}[^=])"), re.compile(r"\n[ \t\r]*\n"), re.compile(r"\n"), re.compile(r"\s")],
    "code": [re.compile(r"\n[ \t\r]*\n(?=\S)"), re.compile(r"\n[ \t\r]*\n"), re.compile(r"\n"), re.compile(r"\s")],
    "text": [re.compile(r"\n[ \t\r]*\n"), re.compile(r"\n"), re.compile(r"(?<=[.!?])\s"), re.compile(r"\s")],
}
MD_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*\r?$", re.MULTILINE)
WIKI_HEADING = re.compile(r"^(={2,6})[ \t]*(.+?)[ \t]*\1[ \t]*\r?$", re.MULTILINE)
WORD = re.compile(r"\w+")
WHITESPACE = re.compile(r"\s")

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


class IndexingError(Exception):
    """A problem the caller should see, e.g. a missing folder or an unreachable model."""


# -- configuration and locations ------------------------------------------------------

def check_config(config: dict | None) -> dict:
    """Validate embedding settings.

    Keys: ``base_url``, ``api_key``, ``model``, ``length``, ``overlap``, ``mode`` (optional:
    ``"pplx_late"`` default when ``model`` is set, or ``"openai"``).
    Empty ``model`` means keyword-only indexing.
    """
    config = dict(config or {})
    config["base_url"] = (config.get("base_url") or "").rstrip("/")
    config["api_key"] = config.get("api_key") or ""
    config["model"] = (config.get("model") or "").strip()
    length, overlap = config.get("length"), config.get("overlap")
    if not isinstance(length, int) or isinstance(length, bool) or length < MIN_CHUNK_LENGTH:
        raise IndexingError(f"The chunk length must be an integer of at least {MIN_CHUNK_LENGTH}")
    if not isinstance(overlap, int) or isinstance(overlap, bool) or not 0 <= overlap < length:
        raise IndexingError("The chunk overlap must be an integer from 0 to less than the chunk length")
    if config["model"] and not config["base_url"]:
        raise IndexingError("An embedding model needs a base URL")
    mode = (config.get("mode") or "pplx_late").strip().lower()
    if mode not in ("pplx_late", "openai"):
        raise IndexingError(f"Unknown embedding mode: {mode!r}")
    config["mode"] = mode
    return config


def index_root() -> Path:
    return Path(os.environ.get("AGENTICRAG_INDEX_DIR") or DEFAULT_INDEX_ROOT)


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "-", value).strip("-.")[:40] or "x"


def folder_id(folder: Path) -> str:
    return hashlib.sha256(str(folder).encode("utf-8")).hexdigest()[:16]


def model_id(config: dict) -> str:
    if not config["model"]:
        return "keyword-only"
    digest = hashlib.sha256(f"{config['base_url']}\n{config['model']}\n{config['mode']}".encode("utf-8")).hexdigest()[:6]
    return f"{_slug(urlparse(config['base_url']).hostname or 'local')}_{_slug(config['model'])}_{digest}"


def database_path(folder: Path, config: dict) -> Path:
    return index_root() / folder_id(folder) / f"{model_id(config)}.sqlite"


def _resolve_folder(path: str) -> Path:
    if not path:
        raise IndexingError("Missing path")
    folder = Path(path).resolve()
    if not folder.exists():
        raise IndexingError(f"Folder not found: {path}")
    if not folder.is_dir():
        raise IndexingError(f"Not a folder: {path}")
    return folder


def _lock_for(database: Path) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(str(database), threading.Lock())


# -- discovery ------------------------------------------------------------------------

class _IgnoreRules:
    def __init__(self, patterns: tuple = ()):
        self.patterns = patterns

    def extended(self, directory: Path, relative: str) -> "_IgnoreRules":
        added = []
        for name in IGNORE_FILES:
            try:
                lines = (directory / name).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.strip()
                if not line or line.startswith(("#", "!")):
                    continue
                dir_only = line.endswith("/")
                line = line.strip("/")
                if line:
                    added.append((relative, line, dir_only, "/" in line))
        return _IgnoreRules(self.patterns + tuple(added)) if added else self

    def ignores(self, relative: str, is_dir: bool) -> bool:
        name = relative.rsplit("/", 1)[-1]
        for base, pattern, dir_only, anchored in self.patterns:
            if dir_only and not is_dir:
                continue
            if anchored:
                prefix = base + "/" if base else ""
                if relative.startswith(prefix) and _glob_match(relative[len(prefix):], pattern):
                    return True
            elif fnmatch.fnmatchcase(name, pattern):
                return True
        return False


def _kind(name: str) -> str | None:
    suffix = os.path.splitext(name)[1].lower()
    if suffix in WIKI_EXTENSIONS:
        return "wiki"
    if suffix in MARKDOWN_EXTENSIONS:
        return "markdown"
    if suffix in TEXT_EXTENSIONS:
        return "text"
    if suffix in CODE_EXTENSIONS or name in CODE_FILE_NAMES:
        return "code"
    return None


def _is_hidden_non_wiki(name: str) -> bool:
    """Match etcode_backend.knowledge._hidden: skip dotfiles except .wiki pages."""
    return name.startswith(".") and os.path.splitext(name)[1].lower() not in WIKI_EXTENSIONS


def discover(folder: Path) -> dict[str, tuple[Path, str]]:
    """``{relative path: (absolute path, kind)}`` of every supported file."""
    found = {}
    stack = [(folder, "", _IgnoreRules())]
    while stack:
        directory, relative, rules = stack.pop()
        rules = rules.extended(directory, relative)
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            child = f"{relative}/{entry.name}" if relative else entry.name
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_symlink = entry.is_symlink()
            except OSError:
                continue
            if is_symlink:
                continue
            if is_dir:
                if entry.name in IGNORED_DIRS or entry.name.startswith(".") or rules.ignores(child, True):
                    continue
                stack.append((Path(entry.path), child, rules))
                continue
            if _is_hidden_non_wiki(entry.name):
                continue
            kind = _kind(entry.name)
            if kind is None or rules.ignores(child, False):
                continue
            found[child] = (Path(entry.path), kind)
    return found


def _signature(path: Path) -> tuple[str, int, int]:
    try:
        info = path.stat()
    except OSError:
        return str(path), -1, -1
    return str(path), info.st_size, info.st_mtime_ns


# -- chunking ---------------------------------------------------------------------------

def _best_break(text: str, low: int, high: int, kind: str) -> int:
    window = text[low:high]
    for pattern in BREAKS[kind]:
        last = None
        for last in pattern.finditer(window):
            pass
        if last is not None and last.end() > 0:
            return low + last.end()
    return high


def chunk_spans(text: str, length: int, overlap: int, kind: str) -> list[tuple[int, int]]:
    kind = kind if kind in BREAKS else "text"
    spans = []
    start, size = 0, len(text)
    while start < size:
        if size - start <= length:
            end = size
        else:
            end = _best_break(text, start + length // 2, start + length, kind)
        if text[start:end].strip():
            spans.append((start, end))
        if end >= size:
            break
        next_start = end - overlap
        if overlap:
            space = WHITESPACE.search(text, next_start, end)
            next_start = space.end() if space else next_start
        start = max(next_start, start + max(1, min(length - overlap, (end - start) // 2)))
    return spans


def _headings(text: str, kind: str) -> list[tuple[int, int, str]]:
    if kind == "wiki":
        return [(m.start(), len(m.group(1)), m.group(2).strip()) for m in WIKI_HEADING.finditer(text)]
    if kind == "markdown":
        return [(m.start(), len(m.group(1)), m.group(2).strip()) for m in MD_HEADING.finditer(text)]
    return []


def _heading_path(headings: list, offset: int) -> str:
    stack: list[tuple[int, str]] = []
    for position, level, title in headings:
        if position > offset:
            break
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
    return " > ".join(title for _, title in stack)


def make_chunks(text: str, kind: str, config: dict) -> list[dict]:
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
    headings = _headings(text, kind)
    chunks = []
    for start, end in chunk_spans(text, config["length"], config["overlap"], kind):
        chunks.append({
            "start_char": start,
            "end_char": end,
            "start_line": bisect.bisect_right(line_starts, start),
            "end_line": bisect.bisect_right(line_starts, max(end - 1, start)),
            "heading": _heading_path(headings, start),
            "text": text[start:end],
        })
    return chunks


def _embedding_input(path: str, chunk: dict) -> str:
    return "\n".join(part for part in (path, chunk["heading"]) if part) + "\n\n" + chunk["text"]


# -- HTTP helpers & embeddings ----------------------------------------------------------

def _post_json(url: str, payload: dict, api_key: str = "") -> dict | list:
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    for attempt in range(1, EMBEDDING_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=EMBEDDING_TIMEOUT_S) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")[:500]
            raise IndexingError(f"The embedding server rejected {url}: HTTP {error.code} {detail}") from error
        except (urllib.error.URLError, OSError) as error:
            if attempt == EMBEDDING_ATTEMPTS:
                raise IndexingError(f"The embedding server could not be reached at {url}: {error}") from error
            time.sleep(RETRY_DELAY_S)
        except ValueError as error:
            raise IndexingError(f"The embedding server at {url} returned invalid JSON") from error
    raise AssertionError("unreachable")


def _root_url(base_url: str) -> str:
    """Strip a trailing ``/v1`` so llama-server's native ``/tokenize`` and ``/embeddings`` work
    whether the caller passed ``http://host:8080`` or ``http://host:8080/v1``."""
    base = base_url.rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _is_vector(value) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, (int, float)) for v in value)


def _is_matrix(value) -> bool:
    return isinstance(value, list) and bool(value) and all(_is_vector(row) for row in value)


def _normalise_matrix(matrix: list[list[float]]) -> list[list[float]]:
    out = []
    for row in matrix:
        norm = math.sqrt(sum(v * v for v in row)) or 1.0
        out.append([v / norm for v in row])
    return out


def _tokenize_llama(text: str, config: dict, prefix_id: int) -> list[int]:
    """Tokenize with llama-server's ``/tokenize`` and prepend the PPLX role token id."""
    url = _root_url(config["base_url"]) + "/tokenize"
    payload = _post_json(url, {"content": text, "add_special": False}, config["api_key"])
    tokens = payload.get("tokens") if isinstance(payload, dict) else None
    if not isinstance(tokens, list) or not all(isinstance(t, int) for t in tokens):
        raise IndexingError(f"Unexpected /tokenize response from {url}")
    return [prefix_id] + tokens


def _extract_matrix_from_llama(item) -> list[list[float]]:
    if isinstance(item, dict):
        emb = item.get("embedding")
    else:
        emb = item
    if _is_vector(emb):
        return [emb]
    if _is_matrix(emb):
        return emb
    raise IndexingError("The embedding server returned an embedding in an unexpected format")


def post_pplx_late_embeddings(texts: list[str], config: dict, *, is_query: bool) -> list[list[list[float]]]:
    """Encode ``texts`` with ``pplx-embed-v2-late-0.6b-GGUF`` via llama-server ``/embeddings``.

    Each text returns a list of L2-normalised token vectors ``list[list[float]]``.
    For documents, punctuation tokens in ``PPLX_DOC_SKIPLIST`` are masked out.
    """
    if not texts:
        return []
    root = _root_url(config["base_url"])
    prefix_id = PPLX_QUERY_PREFIX_ID if is_query else PPLX_DOC_PREFIX_ID

    token_lists: list[list[int]] = []
    try:
        for text in texts:
            token_lists.append(_tokenize_llama(text, config, prefix_id))
        raw_content: list = token_lists
    except IndexingError as error:
        # Fallback to text prefix if /tokenize is unavailable on a mock or older server.
        prefix_text = "[Q] " if is_query else "[D] "
        raw_content = [prefix_text + text for text in texts]
        token_lists = []
        if "rejected" in str(error) and "404" not in str(error):
            raise

    payload = _post_json(root + "/embeddings", {"content": raw_content}, config["api_key"])
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict) and isinstance(payload.get("data"), list):
        items = sorted(payload["data"], key=lambda it: it.get("index", 0) if isinstance(it, dict) else 0)
    else:
        raise IndexingError("The llama-server /embeddings endpoint returned an unexpected response")
    if len(items) != len(texts):
        raise IndexingError(f"Expected {len(texts)} embedding result(s), got {len(items)}")

    matrices: list[list[list[float]]] = []
    for i, item in enumerate(items):
        matrix = _extract_matrix_from_llama(item)
        if not is_query and token_lists and len(matrix) == len(token_lists[i]):
            kept = [vec for tid, vec in zip(token_lists[i], matrix) if tid not in PPLX_DOC_SKIPLIST]
            if kept:
                matrix = kept
        matrices.append(_normalise_matrix(matrix))
    return matrices


def post_openai_embeddings(texts: list[str], config: dict) -> list[list[list[float]]]:
    """Encode via an OpenAI-compatible ``/v1/embeddings`` endpoint (1 vector per text)."""
    url = config["base_url"].rstrip("/") + "/embeddings"
    payload = _post_json(url, {"model": config["model"], "input": texts}, config["api_key"])
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or len(data) != len(texts):
        raise IndexingError("The embedding model returned an unexpected number of embeddings")
    data = sorted(data, key=lambda item: item.get("index", 0))
    out = []
    for item in data:
        emb = item.get("embedding")
        if _is_vector(emb):
            out.append(_normalise_matrix([emb]))
        elif _is_matrix(emb):
            out.append(_normalise_matrix(emb))
        else:
            raise IndexingError("The embedding model returned an invalid embedding")
    return out


@functools.lru_cache(maxsize=1)
def _response_cache():
    spec = importlib.util.spec_from_file_location("knowledge_response_cache", Path(__file__).with_name("response_cache.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cached_matrices(texts: list[str], config: dict, *, is_query: bool) -> list[list[list[float]]]:
    cache = _response_cache()
    role = "query" if is_query else "doc"
    keys = [
        cache.cache_key("embedding", mode=config["mode"], model=config["model"],
                        base_url=config["base_url"], role=role, text=text)
        for text in texts
    ]
    matrices = [cache.get("embedding", key) for key in keys]
    missing = [i for i, m in enumerate(matrices) if not _is_matrix(m)]
    if missing:
        sub = [texts[i] for i in missing]
        if config["mode"] == "pplx_late":
            fetched = post_pplx_late_embeddings(sub, config, is_query=is_query)
        else:
            fetched = post_openai_embeddings(sub, config)
        for i, matrix in zip(missing, fetched):
            matrices[i] = matrix
            if _is_matrix(matrix):
                cache.put("embedding", keys[i], matrix)
    return matrices


def _pack_matrix(matrix: list[list[float]], dimension: int | None) -> tuple[bytes, int, int]:
    """Pack a normalised token matrix as float32 bytes -> ``(blob, token_count, dim)``."""
    if not _is_matrix(matrix):
        raise IndexingError("The embedding model returned an invalid token embedding matrix")
    dim = len(matrix[0])
    if dimension is not None and dim != dimension:
        raise IndexingError(
            f"The model returned {dim}-d vectors, but this index has {dimension}-d; "
            "the embedding model changed - index again with force"
        )
    flat = array.array("f")
    for row in matrix:
        if len(row) != dim:
            raise IndexingError("Inconsistent vector dimensions in a multi-vector embedding")
        flat.extend(row)
    return flat.tobytes(), len(matrix), dim


def embed_matrices(texts: list[str], config: dict, dimension: int | None, *, is_query: bool) -> list[tuple[bytes, int, int]]:
    matrices = _cached_matrices(texts, config, is_query=is_query)
    out = []
    for matrix in matrices:
        blob, count, dim = _pack_matrix(matrix, dimension)
        dimension = dim
        out.append((blob, count, dim))
    return out


# -- database -------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, sha256 TEXT, status TEXT NOT NULL, error TEXT);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    start_char INTEGER NOT NULL, end_char INTEGER NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
    heading TEXT NOT NULL, text TEXT NOT NULL, input_sha256 TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_file ON chunks(file_id);
CREATE TABLE IF NOT EXISTS vectors (
    chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
    token_count INTEGER NOT NULL,
    vector BLOB NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text, heading, path, tokenize = 'unicode61 remove_diacritics 2');
"""
TABLES = ("chunks_fts", "vectors", "chunks", "files", "meta")


def _connect(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database, timeout=60)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.create_function(
        "path_matches", 2, lambda path, pattern: _glob_match(path, pattern) if pattern else 1,
        deterministic=True,
    )
    return connection


def _meta(connection: sqlite3.Connection) -> dict:
    try:
        return dict(connection.execute("SELECT key, value FROM meta"))
    except sqlite3.OperationalError:
        return {}


def _open_for_indexing(folder: Path, config: dict, force: bool) -> tuple[sqlite3.Connection, Path, str | None]:
    database = database_path(folder, config)
    database.parent.mkdir(parents=True, exist_ok=True)
    (database.parent / "folder.json").write_text(json.dumps({"path": str(folder)}), encoding="utf-8")
    connection = _connect(database)
    meta = _meta(connection)
    rebuild = None
    if force:
        rebuild = "force"
    elif meta and meta.get("schema_version") != SCHEMA_VERSION:
        rebuild = "the index format changed"
    elif meta and meta.get("chunk_length") != str(config["length"]):
        rebuild = f"EMBEDDING_LENGTH changed from {meta.get('chunk_length')} to {config['length']}"
    elif meta and meta.get("chunk_overlap") != str(config["overlap"]):
        rebuild = f"EMBEDDING_OVERLAP changed from {meta.get('chunk_overlap')} to {config['overlap']}"
    if rebuild:
        with connection:
            for table in TABLES:
                connection.execute(f"DROP TABLE IF EXISTS {table}")
    connection.executescript(SCHEMA)
    with connection:
        connection.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", [
            ("schema_version", SCHEMA_VERSION),
            ("folder", str(folder)),
            ("model", config["model"]),
            ("mode", config["mode"]),
            ("base_url", config["base_url"]),
            ("chunk_length", str(config["length"])),
            ("chunk_overlap", str(config["overlap"])),
        ])
    return connection, database, rebuild


def _delete_file(connection: sqlite3.Connection, file_id: int) -> None:
    connection.execute("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE file_id = ?)", (file_id,))
    connection.execute("DELETE FROM files WHERE id = ?", (file_id,))


def _store_file(connection: sqlite3.Connection, relative: str, kind: str, signature: tuple,
                sha: str | None, status: str, error: str | None, chunks: list[dict]) -> None:
    reusable = {}
    old = connection.execute("SELECT id FROM files WHERE path = ?", (relative,)).fetchone()
    if old:
        reusable = {
            r[0]: (r[1], r[2])
            for r in connection.execute(
                "SELECT c.input_sha256, v.token_count, v.vector FROM chunks c JOIN vectors v ON v.chunk_id = c.id "
                "WHERE c.file_id = ?",
                (old[0],),
            )
        }
        _delete_file(connection, old[0])
    _, size, mtime_ns = signature
    file_id = connection.execute(
        "INSERT INTO files (path, kind, size, mtime_ns, sha256, status, error) VALUES (?,?,?,?,?,?,?)",
        (relative, kind, size, mtime_ns, sha, status, error),
    ).lastrowid
    for chunk in chunks:
        input_sha = hashlib.sha256(_embedding_input(relative, chunk).encode("utf-8")).hexdigest()
        chunk_id = connection.execute(
            "INSERT INTO chunks (file_id, start_char, end_char, start_line, end_line, heading, text, input_sha256) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (file_id, chunk["start_char"], chunk["end_char"], chunk["start_line"], chunk["end_line"],
             chunk["heading"], chunk["text"], input_sha),
        ).lastrowid
        connection.execute(
            "INSERT INTO chunks_fts (rowid, text, heading, path) VALUES (?,?,?,?)",
            (chunk_id, chunk["text"], chunk["heading"], relative),
        )
        if input_sha in reusable:
            token_count, blob = reusable[input_sha]
            connection.execute(
                "INSERT INTO vectors (chunk_id, token_count, vector) VALUES (?, ?, ?)",
                (chunk_id, token_count, blob),
            )


# -- indexing -------------------------------------------------------------------------------

def _read_text(source: Path) -> str:
    if source.stat().st_size > MAX_FILE_BYTES:
        raise IndexingError(f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
    data = source.read_bytes()
    if b"\0" in data[:8192]:
        raise IndexingError("looks like a binary file")
    return data.decode("utf-8", errors="replace")


def _index_file(connection: sqlite3.Connection, relative: str, path: Path, kind: str,
                signature: tuple, config: dict) -> tuple[str, str | None]:
    try:
        text = _read_text(path)
    except (OSError, IndexingError) as error:
        with connection:
            _store_file(connection, relative, kind, signature, None, "error", str(error), [])
        return "error", str(error)
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    row = connection.execute("SELECT sha256, status FROM files WHERE path = ?", (relative,)).fetchone()
    if row and row == (sha, "ok"):
        with connection:
            connection.execute(
                "UPDATE files SET size = ?, mtime_ns = ? WHERE path = ?",
                (signature[1], signature[2], relative),
            )
        return "unchanged", None
    chunks = make_chunks(text, kind, config)
    with connection:
        _store_file(connection, relative, kind, signature, sha, "ok", None, chunks)
    return "indexed", None


def _embed_missing(connection: sqlite3.Connection, config: dict, should_stop) -> tuple[bool, str | None]:
    while True:
        if should_stop():
            return True, None
        rows = connection.execute(
            "SELECT c.id, f.path, c.heading, c.text FROM chunks c JOIN files f ON f.id = c.file_id "
            "LEFT JOIN vectors v ON v.chunk_id = c.id WHERE v.chunk_id IS NULL ORDER BY c.id LIMIT ?",
            (EMBEDDING_BATCH,),
        ).fetchall()
        if not rows:
            return False, None
        dimension = _meta(connection).get("dimension")
        try:
            packed = embed_matrices(
                [_embedding_input(path, {"heading": heading, "text": text}) for _, path, heading, text in rows],
                config,
                int(dimension) if dimension else None,
                is_query=False,
            )
        except IndexingError as error:
            return False, str(error)
        with connection:
            if not dimension:
                connection.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('dimension', ?)",
                    (str(packed[0][2]),),
                )
            connection.executemany(
                "INSERT INTO vectors (chunk_id, token_count, vector) VALUES (?, ?, ?)",
                [(row[0], count, blob) for row, (blob, count, _) in zip(rows, packed)],
            )


def index_folder(path: str, config: dict, convert: bool = False, force: bool = False, should_stop=None) -> dict:
    """Bring the folder/model index up to date and return a summary."""
    if convert:
        raise IndexingError("Document conversion (convert=true) is not enabled in the knowledge base sandbox")
    started = time.monotonic()
    should_stop = should_stop or (lambda: False)
    folder = _resolve_folder(path)
    config = check_config(config)
    database = database_path(folder, config)
    with _lock_for(database):
        connection, database, rebuilt = _open_for_indexing(folder, config, force)
        try:
            return _index(connection, database, folder, config, should_stop, rebuilt, started)
        finally:
            connection.close()


def _index(connection, database, folder, config, should_stop, rebuilt, started) -> dict:
    counts = {"indexed": 0, "unchanged": 0, "removed": 0, "failed": 0}
    errors, cancelled = [], False
    found = discover(folder)
    stored = {
        row[0]: (row[1], (str(folder / row[0]), row[2], row[3]), row[4])
        for row in connection.execute("SELECT path, id, size, mtime_ns, status FROM files")
    }

    for relative in sorted(set(stored) - set(found)):
        with connection:
            _delete_file(connection, stored[relative][0])
        counts["removed"] += 1

    for relative in sorted(found):
        if should_stop():
            cancelled = True
            break
        path, kind = found[relative]
        signature = _signature(path)
        previous = stored.get(relative)
        if previous and previous[1] == signature:
            status = previous[2]
            if status == "ok":
                counts["unchanged"] += 1
            else:
                counts["failed"] += 1
                error = connection.execute("SELECT error FROM files WHERE path = ?", (relative,)).fetchone()[0]
                errors.append({"path": relative, "error": error})
            continue
        status, error = _index_file(connection, relative, path, kind, signature, config)
        counts["failed" if status == "error" else status] += 1
        if error:
            errors.append({"path": relative, "error": error})

    embedding_error = None
    if config["model"] and not cancelled:
        cancelled, embedding_error = _embed_missing(connection, config, should_stop)

    meta = _meta(connection)
    total_chunks = connection.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    embedded = connection.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]
    return {
        "folder": str(folder),
        "database": str(database),
        "model": config["model"] or None,
        "mode": config["mode"],
        "dimension": int(meta["dimension"]) if meta.get("dimension") else None,
        "chunk_length": config["length"],
        "chunk_overlap": config["overlap"],
        "files": {**counts, "total": connection.execute("SELECT COUNT(*) FROM files").fetchone()[0]},
        "chunks": total_chunks,
        "embedded_chunks": embedded,
        "missing_vectors": total_chunks - embedded if config["model"] else 0,
        "errors": errors[:MAX_LISTED],
        "rebuilt": rebuilt,
        "cancelled": cancelled,
        "embedding_error": embedding_error,
        "seconds": round(time.monotonic() - started, 2),
    }


# -- search ---------------------------------------------------------------------------------

@functools.lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern:
    parts, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        elif pattern[i] == "[" and "]" in pattern[i + 2:]:
            end = pattern.index("]", i + 2)
            body = pattern[i + 1:end]
            parts.append("[" + ("^" + body[1:] if body.startswith("!") else body) + "]")
            i = end + 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(parts))


def _glob_match(path: str, pattern: str) -> bool:
    return _glob_regex(pattern).fullmatch(path) is not None


def _fts_query(query: str, raw: bool) -> str:
    if raw:
        return query
    return " OR ".join(f'"{word}"' for word in WORD.findall(query))


def _keyword_hits(connection, query: str, raw: bool, glob: str | None, limit: int) -> list[tuple[int, float, str]]:
    expression = _fts_query(query, raw)
    if not expression:
        return []
    try:
        return connection.execute(
            "SELECT chunks_fts.rowid, -bm25(chunks_fts, 1.0, 2.0, 1.0), "
            "snippet(chunks_fts, 0, '[', ']', '...', 24) FROM chunks_fts "
            "JOIN chunks c ON c.id = chunks_fts.rowid JOIN files f ON f.id = c.file_id "
            "WHERE chunks_fts MATCH ? AND path_matches(f.path, ?) ORDER BY bm25(chunks_fts, 1.0, 2.0, 1.0) LIMIT ?",
            (expression, glob, limit),
        ).fetchall()
    except sqlite3.OperationalError as error:
        raise IndexingError(f"Invalid keyword query: {error}") from error


def _maxsim_python(query_rows: list[list[float]], doc_blob: bytes, doc_tokens: int, dim: int) -> float:
    flat = array.array("f")
    flat.frombytes(doc_blob)
    total = 0.0
    for q in query_rows:
        best = -1e9
        for t in range(doc_tokens):
            base = t * dim
            dot = sum(q[j] * flat[base + j] for j in range(dim))
            if dot > best:
                best = dot
        total += best
    return total


def _semantic_hits(connection, query: str, config: dict, glob: str | None, limit: int) -> list[tuple[int, float]]:
    dimension = int(_meta(connection)["dimension"])
    q_blob, q_tokens, q_dim = embed_matrices([query], config, dimension, is_query=True)[0]
    if numpy is not None:
        q_mat = numpy.frombuffer(q_blob, dtype=numpy.float32).reshape(q_tokens, q_dim)
    else:
        q_flat = array.array("f")
        q_flat.frombytes(q_blob)
        q_rows = [list(q_flat[i * q_dim:(i + 1) * q_dim]) for i in range(q_tokens)]

    cursor = connection.execute(
        "SELECT v.chunk_id, v.token_count, v.vector FROM vectors v JOIN chunks c ON c.id = v.chunk_id "
        "JOIN files f ON f.id = c.file_id WHERE path_matches(f.path, ?)",
        (glob,),
    )
    scored: list[tuple[int, float]] = []
    for chunk_id, doc_tokens, blob in cursor:
        if doc_tokens <= 0:
            continue
        if numpy is not None:
            d_mat = numpy.frombuffer(blob, dtype=numpy.float32).reshape(doc_tokens, dimension)
            sim = d_mat @ q_mat.T  # (doc_tokens, q_tokens)
            score = float(sim.max(axis=0).sum())
        else:
            score = _maxsim_python(q_rows, blob, doc_tokens, dimension)
        scored.append((chunk_id, score))
    scored.sort(key=lambda item: -item[1])
    return scored[:limit]


def _count_stale(connection, folder: Path) -> int:
    found = discover(folder)
    stored = {
        row[0]: (str(folder / row[0]), row[1], row[2])
        for row in connection.execute("SELECT path, size, mtime_ns FROM files")
    }
    stale = len(set(stored) - set(found))
    for relative, (path, _) in found.items():
        if stored.get(relative) != _signature(path):
            stale += 1
    return stale


def _snippet(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= SNIPPET_CHARS else text[:SNIPPET_CHARS] + "..."


def search_folder(path: str, query: str, config: dict, mode: str = "hybrid", top_k: int = 10,
                  glob: str | None = None, max_per_file: int = 3, raw: bool = False) -> dict:
    folder = _resolve_folder(path)
    config = check_config(config)
    if not query or not query.strip():
        raise IndexingError("Missing query")
    if mode not in ("hybrid", "keyword", "semantic"):
        raise IndexingError('The mode must be "hybrid", "keyword" or "semantic"')
    top_k = min(max(int(top_k), 1), MAX_TOP_K)
    max_per_file = max(int(max_per_file), 1)
    database = database_path(folder, config)
    if not database.exists():
        model = f'model "{config["model"]}"' if config["model"] else "keyword-only indexing"
        raise IndexingError(f"{folder} has no index for {model}; call index_folder first")
    connection = _connect(database)
    try:
        return _search(connection, folder, query, config, mode, top_k, glob or None, max_per_file, raw)
    finally:
        connection.close()


def _search(connection, folder, query, config, mode, top_k, glob, max_per_file, raw) -> dict:
    notes = []
    has_vectors = bool(config["model"]) and _meta(connection).get("dimension") \
        and connection.execute("SELECT 1 FROM vectors LIMIT 1").fetchone()
    if mode != "keyword" and not has_vectors:
        notes.append(
            "This index has no embeddings, so keyword search was used"
            + ("" if config["model"] else " (no embedding model is configured)")
        )
        mode = "keyword"
    candidates = max(top_k * max_per_file * 4, 50)
    keyword = _keyword_hits(connection, query, raw, glob, candidates) if mode != "semantic" else []
    semantic = _semantic_hits(connection, query, config, glob, candidates) if mode != "keyword" else []

    scores: dict[int, float] = {}
    matched: dict[int, list[str]] = {}
    snippets = {chunk_id: snippet for chunk_id, _, snippet in keyword}
    for name, hits in (("keyword", keyword), ("semantic", semantic)):
        for rank, hit in enumerate(hits):
            chunk_id = hit[0]
            matched.setdefault(chunk_id, []).append(name)
            if mode == "hybrid":
                scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank + 1)
            else:
                scores[chunk_id] = hit[1]
    ranked = sorted(scores, key=lambda chunk_id: -scores[chunk_id])

    hits, per_file = [], {}
    for chunk_id in ranked:
        row = connection.execute(
            "SELECT f.path, c.start_line, c.end_line, c.heading, c.text "
            "FROM chunks c JOIN files f ON f.id = c.file_id WHERE c.id = ?",
            (chunk_id,),
        ).fetchone()
        if per_file.get(row[0], 0) >= max_per_file:
            continue
        per_file[row[0]] = per_file.get(row[0], 0) + 1
        hits.append({
            "path": str(folder / row[0]),
            "start_line": row[1],
            "end_line": row[2],
            "heading": row[3] or None,
            "score": float(f"{scores[chunk_id]:.4g}"),
            "matched": matched[chunk_id],
            "snippet": _snippet(snippets.get(chunk_id) or row[4]),
        })
        if len(hits) >= top_k:
            break
    stale = _count_stale(connection, folder)
    if stale:
        notes.append(f"{stale} file(s) changed since the last index_folder call")
    return {"folder": str(folder), "query": query, "mode": mode, "hits": hits, "stale_files": stale, "notes": notes}
