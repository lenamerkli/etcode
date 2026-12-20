"""Manages the read-only knowledge base Docker sandbox and automatic startup indexing.

The sandbox is a single long-lived container (``etcode_knowledge_sandbox``) running
``knowledge_docker/app.py`` with:
  * ``--read-only`` root filesystem + ``--tmpfs /tmp``
  * ``settings.knowledge_dir`` mounted read-only at ``/home/agent/knowledge``
  * ``settings.knowledge_index_dir`` mounted rw at ``/var/lib/etcode-index`` (mode 0700, owned by server)
  * ``settings.knowledge_embedding_cache_dir`` mounted rw at ``/var/cache/etcode-embeddings``
  * ``/bash`` executed as unprivileged user ``agent`` so bash cannot touch the index or cache

Multiple backend processes (Gunicorn workers + the generation worker) coordinate through
``fcntl.flock`` on ``<data_dir>/knowledge_sandbox.lock`` and share the active URL/token via
``<data_dir>/knowledge_sandbox.json``.

The embedding model is fixed to ``bigdawg003/pplx-embed-v2-late-0.6b-GGUF`` (text-only) served
by ``llama.cpp`` (``llama-server --embeddings --pooling none``).
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import secrets
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import requests

from .config import Settings

log = logging.getLogger("etcode.knowledge_sandbox")

KNOWLEDGE_MOUNT = "/home/agent/knowledge"
INDEX_MOUNT = "/var/lib/etcode-index"
CACHE_MOUNT = "/var/cache/etcode-embeddings"
INTERNAL_PORT = 50000
SOURCES_LABEL = "etcode.knowledge.sources"
STOP_TIMEOUT_S = 5

FIXED_EMBEDDING_MODEL = "bigdawg003/pplx-embed-v2-late-0.6b-GGUF"
FIXED_EMBEDDING_MODE = "pplx_late"


class KnowledgeSandboxError(RuntimeError):
    """Raised when the knowledge sandbox container cannot be built, started, or reached."""


def _run_docker(args: list[str], *, timeout: float = 300) -> str:
    try:
        completed = subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise KnowledgeSandboxError("The Docker CLI could not be found on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise KnowledgeSandboxError(f"`docker {args[0]}` timed out after {timeout:.0f}s") from exc
    if completed.returncode != 0:
        details = completed.stderr.strip()
        raise KnowledgeSandboxError(
            f"`docker {' '.join(args[:2])}` failed with exit code {completed.returncode}"
            + (f" — {details}" if details else "")
        )
    return completed.stdout


def hash_docker_context(directory: Path) -> str:
    digest = hashlib.sha256()

    def walk(current: Path) -> None:
        for entry in sorted(current.iterdir(), key=lambda p: p.name):
            if entry.name == "__pycache__" or entry.suffix == ".pyc":
                continue
            if entry.is_dir():
                digest.update(f"dir:{entry.name}\n".encode())
                walk(entry)
            elif entry.is_file():
                digest.update(f"file:{entry.name}\n".encode())
                digest.update(entry.read_bytes().replace(b"\r\n", b"\n"))

    walk(directory)
    return digest.hexdigest()


class KnowledgeSandbox:
    """HTTP client + Docker lifecycle manager for the backend's shared knowledge container."""

    def __init__(self, settings: Settings, *, base_url: str | None = None, access_token: str | None = None):
        self.settings = settings
        self.base_url = base_url.rstrip("/") if base_url else None
        self.access_token = access_token
        self._state_lock = threading.Lock()
        self._index_lock = threading.Lock()
        self._indexed_once = False
        self._last_index_error: str | None = None
        self._last_index_summary: dict[str, Any] | None = None

    # -- fixed embedding config ---------------------------------------------------------

    def embedding_config(self) -> dict[str, Any]:
        """Fixed embedding settings sent on every /index_folder and /search_folder call.

        API key stays on the host and is never baked into the container image or environment.
        """
        return {
            "base_url": (self.settings.embedding_base_url or "").rstrip("/"),
            "api_key": self.settings.embedding_api_key or "",
            "model": FIXED_EMBEDDING_MODEL if self.settings.embedding_base_url else "",
            "mode": FIXED_EMBEDDING_MODE,
            "length": self.settings.embedding_length,
            "overlap": self.settings.embedding_overlap,
        }

    # -- file-backed coordination across gunicorn + worker processes --------------------

    @property
    def _state_file(self) -> Path:
        return self.settings.data_dir / "knowledge_sandbox.json"

    @property
    def _lock_file(self) -> Path:
        return self.settings.data_dir / "knowledge_sandbox.lock"

    @property
    def _token_file(self) -> Path:
        return self.settings.data_dir / "knowledge_sandbox_token"

    @contextlib.contextmanager
    def _file_lock(self):
        self.settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self._lock_file, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _get_or_create_token(self) -> str:
        if self._token_file.is_file():
            tok = self._token_file.read_text(encoding="utf-8").strip()
            if tok:
                return tok
        tok = "ks-" + secrets.token_hex(32)
        self._token_file.write_text(tok, encoding="utf-8")
        try:
            self._token_file.chmod(0o600)
        except OSError:
            pass
        return tok

    def _load_state(self) -> tuple[str, str] | None:
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        url = data.get("base_url")
        tok = data.get("access_token")
        if isinstance(url, str) and url and isinstance(tok, str) and tok:
            return url.rstrip("/"), tok
        return None

    def _save_state(self, base_url: str, access_token: str) -> None:
        tmp = self._state_file.with_name(f"{self._state_file.name}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"base_url": base_url, "access_token": access_token}), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(self._state_file)

    # -- HTTP client --------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        if not self.access_token:
            raise KnowledgeSandboxError("Knowledge sandbox access token is not configured")
        return {"Authorization": f"Bearer {self.access_token}", "Content-Type": "application/json"}

    def check_health(self, timeout: float = 2.0) -> bool:
        if not self.base_url or not self.access_token:
            return False
        try:
            resp = requests.get(f"{self.base_url}/", headers=self._headers(), timeout=timeout)
            return resp.status_code == 200 and resp.json().get("status") == "ok"
        except Exception:
            return False

    def wait_until_healthy(self, attempts: int = 60, delay: float = 0.5) -> bool:
        for _ in range(attempts):
            if self.check_health():
                return True
            time.sleep(delay)
        return False

    def post(self, endpoint: str, payload: dict[str, Any], *, timeout: float = 120.0) -> dict[str, Any]:
        if not self.base_url:
            raise KnowledgeSandboxError("Knowledge sandbox is not running")
        try:
            resp = requests.post(
                f"{self.base_url}{endpoint}",
                headers=self._headers(),
                json=payload,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise KnowledgeSandboxError(f"Knowledge sandbox request {endpoint} failed: {exc}") from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise KnowledgeSandboxError(f"Knowledge sandbox {endpoint} returned invalid JSON (HTTP {resp.status_code})") from exc
        if not isinstance(data, dict):
            raise KnowledgeSandboxError(f"Knowledge sandbox {endpoint} returned unexpected JSON")
        return data

    def cancel_request(self, request_id: str) -> None:
        if not request_id or not self.base_url:
            return
        try:
            self.post("/cancel", {"request_id": request_id}, timeout=5.0)
        except Exception as exc:
            log.debug("Failed to cancel knowledge sandbox request %s: %s", request_id, exc)

    # -- Docker lifecycle ---------------------------------------------------------------

    def _ensure_image(self) -> None:
        context = self.settings.knowledge_docker_dir
        if not context.is_dir() or not (context / "DOCKERFILE").is_file():
            raise KnowledgeSandboxError(f"Knowledge Docker context not found: {context}")
        image = self.settings.knowledge_docker_image
        sources = hash_docker_context(context)
        if _run_docker(["images", "-q", image]).strip():
            try:
                label = _run_docker(
                    ["image", "inspect", "-f", '{{index .Config.Labels "' + SOURCES_LABEL + '"}}', image]
                ).strip()
            except KnowledgeSandboxError:
                label = ""
            if label == sources:
                return
            log.info("Knowledge sandbox sources changed, rebuilding %s...", image)
        else:
            log.info("Building knowledge sandbox image %s from %s...", image, context)
        _run_docker(
            ["build", "--label", f"{SOURCES_LABEL}={sources}", "-t", image,
             "-f", str(context / "DOCKERFILE"), str(context)],
            timeout=900,
        )

    def _container_exists(self, name: str) -> bool:
        return bool(_run_docker(["ps", "-aq", "--filter", f"name=^/?{name}$"]).strip())

    def _container_running(self, name: str) -> bool:
        return bool(_run_docker(["ps", "-q", "--filter", f"name=^/?{name}$"]).strip())

    def ensure_started(self) -> None:
        """Start (or reuse) the shared read-only Docker container. Safe across processes."""
        if self.check_health():
            return
        if not self.settings.knowledge_agent_enabled:
            raise KnowledgeSandboxError("Knowledge agent is disabled (ETCODE_KNOWLEDGE_AGENT_ENABLED=false)")
        if not self.settings.knowledge_dir.is_dir():
            raise KnowledgeSandboxError(f"Knowledge directory not found: {self.settings.knowledge_dir}")

        with self._file_lock():
            saved = self._load_state()
            if saved is not None:
                self.base_url, self.access_token = saved
                if self.check_health():
                    return

            self._ensure_image()
            token = self._get_or_create_token()
            name = self.settings.knowledge_container_name
            image = self.settings.knowledge_docker_image

            self.settings.knowledge_index_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.settings.knowledge_embedding_cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

            if self._container_exists(name):
                if not self._container_running(name):
                    log.info("Starting knowledge sandbox container %s...", name)
                    _run_docker(["start", name])
            else:
                args = [
                    "run", "-d",
                    "--name", name,
                    "--read-only",
                    "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                    "--cap-drop=ALL",
                    # SETUID/SETGID allow the Flask server to drop privileges to `agent` for /bash.
                    # DAC_OVERRIDE allows the root server to write the host-owned 0700 index/cache mounts.
                    "--cap-add=SETUID", "--cap-add=SETGID", "--cap-add=DAC_OVERRIDE",
                    "--security-opt=no-new-privileges",
                    "--pids-limit=256",
                    "--memory=1g",
                    "-p", f"127.0.0.1::{INTERNAL_PORT}",
                    "--add-host", "host.docker.internal:host-gateway",
                    "-v", f"{self.settings.knowledge_dir.resolve()}:{KNOWLEDGE_MOUNT}:ro",
                    "-v", f"{self.settings.knowledge_index_dir.resolve()}:{INDEX_MOUNT}:rw",
                    "-v", f"{self.settings.knowledge_embedding_cache_dir.resolve()}:{CACHE_MOUNT}:rw",
                    "-e", f"ACCESS_TOKEN={token}",
                    "-e", f"KNOWLEDGE_ROOT={KNOWLEDGE_MOUNT}",
                    "-e", f"AGENTICRAG_INDEX_DIR={INDEX_MOUNT}",
                    "-e", f"AGENTICRAG_CACHE_DIR={CACHE_MOUNT}",
                    "-e", "BASH_USER=agent",
                    image,
                ]
                log.info("Creating read-only knowledge sandbox container %s...", name)
                _run_docker(args)

            try:
                mapping = _run_docker(["port", name, f"{INTERNAL_PORT}/tcp"]).strip().splitlines()[0]
                port = int(mapping.rsplit(":", 1)[1])
            except (IndexError, ValueError, KnowledgeSandboxError) as exc:
                raise KnowledgeSandboxError("Could not determine published port of knowledge sandbox") from exc

            self.base_url = f"http://127.0.0.1:{port}"
            self.access_token = token
            if not self.wait_until_healthy():
                raise KnowledgeSandboxError(f"Knowledge sandbox container {name} did not become healthy on {self.base_url}")
            self._save_state(self.base_url, self.access_token)
            log.info("Knowledge sandbox container %s ready on %s", name, self.base_url)

    def ensure_indexed(self, *, force: bool = False, timeout: float = 3600.0) -> dict[str, Any]:
        """Incrementally index ``/home/agent/knowledge`` with the fixed embedding model."""
        with self._index_lock:
            self.ensure_started()
            with self._file_lock():
                payload = {
                    "path": KNOWLEDGE_MOUNT,
                    "convert": False,
                    "force": force,
                    "embedding": self.embedding_config(),
                    "request_id": str(uuid.uuid4()),
                }
                result = self.post("/index_folder", payload, timeout=timeout)
                if result.get("error"):
                    self._last_index_error = str(result["error"])
                    raise KnowledgeSandboxError(self._last_index_error)
                if result.get("embedding_error"):
                    log.warning("Knowledge index embedding warning: %s", result["embedding_error"])
                self._indexed_once = True
                self._last_index_error = None
                self._last_index_summary = result
                return result

    def start_background_indexing(self) -> threading.Thread | None:
        """Start container + automatic indexing in a daemon thread so API boot isn't blocked."""
        if not self.settings.knowledge_agent_enabled:
            return None

        def _run():
            try:
                summary = self.ensure_indexed()
                log.info(
                    "Knowledge index ready: files=%s chunks=%s embedded=%s missing=%s (%.2fs)",
                    summary.get("files"), summary.get("chunks"),
                    summary.get("embedded_chunks"), summary.get("missing_vectors"),
                    summary.get("seconds", 0.0),
                )
            except Exception as exc:
                self._last_index_error = str(exc)
                log.warning("Automatic knowledge indexing unavailable: %s", exc)

        thread = threading.Thread(target=_run, daemon=True, name="knowledge-indexer")
        thread.start()
        return thread

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.settings.knowledge_agent_enabled,
            "running": self.check_health(timeout=1.0),
            "indexed": self._indexed_once,
            "embedding_model": FIXED_EMBEDDING_MODEL,
            "embedding_base_url": self.settings.embedding_base_url or None,
            "last_index_error": self._last_index_error,
            "last_index_summary": self._last_index_summary,
        }

    # -- tool call helpers --------------------------------------------------------------

    def read_file(self, payload: dict[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
        return self.post("/read_file", payload, timeout=timeout)

    def bash(self, payload: dict[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
        return self.post("/bash", payload, timeout=timeout)

    def index_folder(self, payload: dict[str, Any], *, timeout: float = 600.0) -> dict[str, Any]:
        body = {**payload, "embedding": self.embedding_config()}
        return self.post("/index_folder", body, timeout=timeout)

    def search_folder(self, payload: dict[str, Any], *, timeout: float = 120.0) -> dict[str, Any]:
        body = {**payload, "embedding": self.embedding_config()}
        return self.post("/search_folder", body, timeout=timeout)
