"""Response cache for embedding requests, shared across container restarts.

Stores gzipped JSON entries under ``<AGENTICRAG_CACHE_DIR>/<kind>/<key[:2]>/<key>.json.gz``.
"""
import gzip
import hashlib
import json
import os
import sys
import time
from pathlib import Path

DIR_ENV = "AGENTICRAG_CACHE_DIR"
SWITCH_ENV = "AGENTICRAG_CACHE"
MAX_GB_ENV = "AGENTICRAG_CACHE_MAX_GB"

FORMAT_VERSION = "2"
SUFFIX = ".json.gz"
PRUNE_MARKER = ".last-prune"
PRUNE_INTERVAL_S = 3600


def directory() -> Path | None:
    if os.environ.get(SWITCH_ENV, "").strip().lower() in ("off", "false", "0", "no"):
        return None
    raw = os.environ.get(DIR_ENV, "").strip()
    return Path(raw) if raw else None


def enabled() -> bool:
    return directory() is not None


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cache_key(kind: str, **parts) -> str:
    canonical = json.dumps(
        {"kind": kind, "format": FORMAT_VERSION, **parts},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return sha256_hex(canonical.encode("utf-8"))


def _entry(root: Path, kind: str, key: str) -> Path:
    return root / kind / key[:2] / f"{key}{SUFFIX}"


def get(kind: str, key: str):
    root = directory()
    if root is None:
        return None
    path = _entry(root, kind, key)
    try:
        with gzip.open(path, "rt", encoding="utf-8") as file:
            value = json.load(file)
        os.utime(path)
        return value
    except FileNotFoundError:
        return None
    except (OSError, EOFError, ValueError):
        return None


def put(kind: str, key: str, value) -> None:
    root = directory()
    if root is None:
        return
    path = _entry(root, kind, key)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=3) as file:
            json.dump(value, file, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary, path)
    except (OSError, TypeError, ValueError) as error:
        print(f"Warning: could not write the cache entry {path}: {error}", file=sys.stderr, flush=True)
        try:
            temporary.unlink()
        except OSError:
            pass
        return
    _prune_if_due(root)


def _prune_if_due(root: Path) -> None:
    raw = os.environ.get(MAX_GB_ENV, "").strip()
    if not raw:
        return
    try:
        limit = int(float(raw) * (1 << 30))
        marker = root / PRUNE_MARKER
        if time.time() - marker.stat().st_mtime < PRUNE_INTERVAL_S:
            return
    except FileNotFoundError:
        pass
    except (ValueError, OSError):
        return
    try:
        (root / PRUNE_MARKER).touch()
        entries = []
        for path in root.rglob(f"*{SUFFIX}"):
            stat = path.stat()
            entries.append((stat.st_mtime, stat.st_size, path))
        total = sum(size for _, size, _ in entries)
        for _, size, path in sorted(entries):
            if total <= limit:
                break
            path.unlink()
            total -= size
    except OSError:
        pass
