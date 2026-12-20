"""Minimal read-only tool server for the etcode knowledge base sandbox.

Exposes only:
  GET  /
  POST /bash           (runs as unprivileged user ``agent``; cannot write index/cache)
  POST /read_file      (read-only, restricted to KNOWLEDGE_ROOT)
  POST /index_folder   (restricted to KNOWLEDGE_ROOT)
  POST /search_folder  (restricted to KNOWLEDGE_ROOT)
  POST /cancel         (kills running /bash or stops running /index_folder)
"""
from __future__ import annotations

import hmac
import importlib.util
import os
import pwd
import signal
import subprocess
import sys
import threading
from pathlib import Path

from flask import Flask, request

ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "")
KNOWLEDGE_ROOT = Path(os.environ.get("KNOWLEDGE_ROOT", "/home/agent/knowledge")).resolve()
BASH_USER = os.environ.get("BASH_USER", "agent")

app = Flask(__name__)

_running_lock = threading.Lock()
_running_commands: dict[str, subprocess.Popen] = {}
_running_indexes: dict[str, threading.Event] = {}

_OPT_DIRS = [Path("/opt/knowledge_rag"), Path(__file__).resolve().parent / "opt"]
_document_index = None


def document_index():
    global _document_index
    if _document_index is None:
        path = next(d / "document_index.py" for d in _OPT_DIRS if (d / "document_index.py").is_file())
        spec = importlib.util.spec_from_file_location("document_index", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _document_index = module
    return _document_index


def _resolve_knowledge_path(path_str: str) -> Path:
    if not path_str:
        raise ValueError("Missing path")
    root = KNOWLEDGE_ROOT
    candidate = Path(path_str)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if resolved != root and not resolved.is_relative_to(root):
        raise ValueError(f"Path must be inside {root}: {path_str}")
    return resolved


def _kill_process(process: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError, AttributeError):
        try:
            process.kill()
        except (ProcessLookupError, OSError):
            pass


def _bash_user_kwargs() -> dict:
    """Drop privileges to ``BASH_USER`` when running as root (Option A isolation)."""
    if not BASH_USER or os.geteuid() != 0:
        return {}
    try:
        pw = pwd.getpwnam(BASH_USER)
    except KeyError:
        return {}
    return {
        "user": pw.pw_uid,
        "group": pw.pw_gid,
        "env": {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": pw.pw_dir,
            "USER": pw.pw_name,
            "LANG": "C.UTF-8",
        },
    }


@app.before_request
def check_access():
    if not ACCESS_TOKEN:
        return {"error": "Server access token not configured"}, 500
    token = request.headers.get("Authorization", "")
    if not hmac.compare_digest(token, f"Bearer {ACCESS_TOKEN}"):
        return {"error": "Unauthorized"}, 401


@app.route("/", methods=["GET"])
def index():
    return {"status": "ok", "knowledge_root": str(KNOWLEDGE_ROOT)}


@app.route("/bash", methods=["POST"])
def bash():
    data = request.get_json(silent=True) or {}
    command = data.get("command", "")
    timeout = data.get("timeout", 60)
    directory = data.get("directory") or str(KNOWLEDGE_ROOT)
    venv = data.get("venv") or None
    max_chars = data.get("max_chars", 100000)
    request_id = data.get("request_id")
    if not command:
        return {"error": "Missing command"}, 400
    if venv:
        command = f"source {venv}/bin/activate && {command}"
    try:
        cwd = _resolve_knowledge_path(directory)
        if not cwd.is_dir():
            return {"error": f"Directory not found: {directory}"}, 400
    except ValueError as e:
        return {"error": str(e)}, 400

    try:
        process = subprocess.Popen(
            command,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(cwd),
            start_new_session=True,
            **_bash_user_kwargs(),
        )
    except Exception as e:
        return {"error": str(e)}, 500
    if request_id:
        with _running_lock:
            _running_commands[request_id] = process
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return {
            "stdout": stdout[:max_chars] if max_chars and len(stdout) > max_chars else stdout,
            "stderr": stderr[:max_chars] if max_chars and len(stderr) > max_chars else stderr,
            "returncode": process.returncode,
        }
    except subprocess.TimeoutExpired:
        _kill_process(process)
        process.communicate()
        return {"error": f"Command timed out after {timeout} second(s)."}, 500
    except Exception as e:
        return {"error": str(e)}, 500
    finally:
        if request_id:
            with _running_lock:
                _running_commands.pop(request_id, None)


@app.route("/cancel", methods=["POST"])
def cancel():
    data = request.get_json(silent=True) or {}
    request_id = data.get("request_id")
    if not request_id:
        return {"error": "Missing request_id"}, 400
    with _running_lock:
        process = _running_commands.pop(request_id, None)
        stop = _running_indexes.get(request_id)
    if stop is not None:
        stop.set()
        return {"status": "cancelled"}
    if process is None:
        return {"status": "not_running"}
    _kill_process(process)
    return {"status": "cancelled"}


def _indexing_response(call):
    try:
        module = document_index()
    except Exception as e:
        return {"error": f"Indexing is not available: {e}"}, 500
    try:
        return call(module)
    except module.IndexingError as e:
        return {"error": str(e)}, 400
    except ValueError as e:
        return {"error": str(e)}, 400
    except Exception as e:
        return {"error": str(e)}, 500


@app.route("/index_folder", methods=["POST"])
def index_folder():
    data = request.get_json(silent=True) or {}
    request_id = data.get("request_id")
    stop = threading.Event()
    if request_id:
        with _running_lock:
            _running_indexes[request_id] = stop
    try:
        path = _resolve_knowledge_path(data.get("path") or str(KNOWLEDGE_ROOT))
        return _indexing_response(
            lambda module: module.index_folder(
                str(path),
                data.get("embedding") or {},
                convert=bool(data.get("convert")),
                force=bool(data.get("force")),
                should_stop=stop.is_set,
            )
        )
    except ValueError as e:
        return {"error": str(e)}, 400
    finally:
        if request_id:
            with _running_lock:
                _running_indexes.pop(request_id, None)


@app.route("/search_folder", methods=["POST"])
def search_folder():
    data = request.get_json(silent=True) or {}
    try:
        path = _resolve_knowledge_path(data.get("path") or str(KNOWLEDGE_ROOT))
    except ValueError as e:
        return {"error": str(e)}, 400
    return _indexing_response(
        lambda module: module.search_folder(
            str(path),
            data.get("query", ""),
            data.get("embedding") or {},
            mode=data.get("mode") or "hybrid",
            top_k=data.get("top_k") or 10,
            glob=data.get("glob"),
            max_per_file=data.get("max_per_file") or 3,
            raw=bool(data.get("raw")),
        )
    )


@app.route("/read_file", methods=["POST"])
def read_file():
    data = request.get_json(silent=True) or {}
    path_str = data.get("path", "")
    if not path_str:
        return {"error": "Missing path"}, 400
    start_line = data.get("start_line", 1) or 1
    end_line = data.get("end_line", 1000)
    max_chars = data.get("max_chars", 1000000)
    start_char = data.get("start_char", 0) or 0
    end_char = data.get("end_char", 100000)
    try:
        path = _resolve_knowledge_path(path_str)
        if not path.exists():
            return {"error": f"File not found: {path_str}"}, 404
        if not path.is_file():
            return {"error": f"Not a file: {path_str}"}, 400
        content = path.read_text(encoding="utf-8", errors="replace")
        lines = content.splitlines(keepends=True)

        line_start_offset = sum(len(line) for line in lines[: max(start_line - 1, 0)])
        offset = max(line_start_offset, max(start_char, 0))

        line_end_offset = sum(len(line) for line in lines[:end_line])
        char_end_offset = offset + max(end_char, 0)
        end_offset = max(line_end_offset, char_end_offset)

        text = content[offset:end_offset]
        if len(text) > max_chars:
            text = text[:max_chars]

        line_starts = []
        cursor = 0
        for line in lines:
            line_starts.append(cursor)
            cursor += len(line)

        def line_of(char_offset):
            low, high = 0, len(line_starts) - 1
            while low < high:
                mid = (low + high + 1) // 2
                if line_starts[mid] <= char_offset:
                    low = mid
                else:
                    high = mid - 1
            return low + 1

        read_end = offset + len(text)
        first_line = line_of(offset) if lines else 0
        last_line = line_of(read_end - 1) if text else None
        return {
            "content": text,
            "first_char": offset,
            "last_char": read_end - 1 if text else None,
            "first_line": first_line,
            "last_line": last_line,
            "total_lines": len(lines),
            "unread_chars": max(len(content) - read_end, 0),
            "unread_lines": max(len(lines) - (last_line if last_line is not None else first_line), 0),
        }
    except ValueError as e:
        return {"error": str(e)}, 400
    except Exception as e:
        return {"error": str(e)}, 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=50000, threaded=True)
