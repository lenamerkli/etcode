"""The read-only knowledge image that every VM mounts at ``/home/agent/knowledge``.

The backend is the source of truth (``GET /knowledge`` and ``GET /knowledge/image``). The manager:

* fetches the image with the backend URL and token from the settings,
* verifies the SHA-256 against the metadata before the file is used,
* stores it in the manager's state directory under ``<name>.iso`` (``<name>`` is the SHA-256, so the
  cache never mixes versions), written atomically with mode 0600,
* and reports which version each VM has, so the user knows when a VM needs a restart to see new material.

A VM gets the image as a third virtio drive with ``readonly=on``. It is attached at start, so updating the
image takes effect on the next start of the VM (the manager never restarts a VM by itself).

This module needs only the standard library, so the manager gains no new dependency.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .config import Settings

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# QEMU user-mode networking's alias for the host, as seen from inside a guest VM.
_QEMU_HOST_ALIAS = "10.0.2.2"
# Starting a VM must not hang the UI: the check of the newest version gets a short timeout. A download of the
# image itself gets a longer one.
CHECK_TIMEOUT_SECONDS = 5.0
TIMEOUT_SECONDS = 120.0
CHUNK = 1024 * 1024
# A sanity ceiling: the image is about 100 MB today. Refuse anything far larger than that.
MAX_IMAGE_BYTES = 2 * 1024 * 1024 * 1024


class KnowledgeError(RuntimeError):
    """The knowledge image could not be fetched, verified or cached. The message is safe to show to the user."""


@dataclass(frozen=True)
class KnowledgeInfo:
    sha256: str
    size: int
    version: str
    file_count: int
    generated_at: str
    path: Path


def cache_dir(settings: Settings) -> Path:
    return settings.knowledge_cache_dir


def cached_path(settings: Settings, sha256: str) -> Path:
    if not _SHA256.fullmatch(sha256):
        raise KnowledgeError("Invalid knowledge hash.")
    return cache_dir(settings) / f"{sha256}.iso"


def _host_backend_url(url: str) -> str:
    """Rewrite QEMU's guest-side host alias (``10.0.2.2``) to ``127.0.0.1`` for host-side fetches."""
    parts = urlsplit(url)
    if parts.hostname != _QEMU_HOST_ALIAS:
        return url
    host = "127.0.0.1"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    if parts.username is not None:
        auth = parts.username if parts.password is None else f"{parts.username}:{parts.password}"
        netloc = f"{auth}@{netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _endpoint(settings: Settings, path: str) -> str:
    base = settings.backend_url.strip().rstrip("/")
    if not base:
        raise KnowledgeError("No backend URL is configured. Set it in Settings.")
    return _host_backend_url(base) + path


def _request(url: str, token: str, *, accept: str = "application/json", timeout: float = TIMEOUT_SECONDS):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": accept})
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 (the URL is the user's backend)


def _describe(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 401:
            return "The backend rejected the token (401)."
        if exc.code == 503:
            return "The backend has no knowledge image (503). Check its logs."
        return f"The backend answered with HTTP {exc.code}."
    if isinstance(exc, urllib.error.URLError):
        return f"Could not reach the backend: {exc.reason}."
    return f"Could not fetch the knowledge image: {exc}."


def fetch_info(settings: Settings) -> KnowledgeInfo:
    """Read ``GET /knowledge`` and validate it. Does not download the image."""
    try:
        with _request(_endpoint(settings, "/knowledge"), settings.backend_token,
                      timeout=CHECK_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise KnowledgeError(_describe(exc)) from exc
    try:
        sha = str(data["sha256"]).lower()
        size = int(data["size"])
        if not _SHA256.fullmatch(sha) or not 0 < size <= MAX_IMAGE_BYTES:
            raise ValueError("implausible metadata")
        return KnowledgeInfo(
            sha256=sha,
            size=size,
            version=str(data.get("version", "")),
            file_count=int(data.get("file_count", 0)),
            generated_at=str(data.get("generated_at", "")),
            path=cached_path(settings, sha),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise KnowledgeError("The backend sent knowledge metadata that could not be used.") from exc


def ensure_image(settings: Settings) -> KnowledgeInfo:
    """Return the verified cached image, downloading it first if it is not cached (or is corrupt)."""
    info = fetch_info(settings)
    if info.path.is_file() and verify_file(info.path, info.sha256, info.size):
        return info
    _download(settings, info)
    return info


def verify_file(path: Path, sha256: str, size: int) -> bool:
    """True if *path* has the announced size and SHA-256."""
    if path.stat().st_size != size:
        return False
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest() == sha256


def _download(settings: Settings, info: KnowledgeInfo) -> None:
    directory = cache_dir(settings)
    directory.mkdir(parents=True, exist_ok=True)
    tmp = info.path.with_name(info.path.name + ".part")
    digest = hashlib.sha256()
    written = 0
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as out:
                with _request(_endpoint(settings, "/knowledge/image"), settings.backend_token,
                              accept="application/x-iso9660-image") as response:
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > info.size:
                            raise KnowledgeError("The knowledge download is larger than announced.")
                        digest.update(chunk)
                        out.write(chunk)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if written != info.size or digest.hexdigest() != info.sha256:
            tmp.unlink(missing_ok=True)
            raise KnowledgeError("The knowledge download did not match the announced hash. It was discarded.")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass  # not every file system has modes (Windows)
        os.replace(tmp, info.path)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        tmp.unlink(missing_ok=True)
        if isinstance(exc, KnowledgeError):
            raise
        raise KnowledgeError(_describe(exc)) from exc
    _prune(settings, keep=info.path)


def _prune(settings: Settings, keep: Path) -> None:
    """Remove cached images that no VM refers to. A running VM keeps reading its image through the open file."""
    directory = keep.parent
    in_use = _images_in_use(settings) | {keep.name}
    for old in directory.glob("*.iso"):
        if old.name not in in_use:
            try:
                old.unlink()
            except OSError:
                pass  # locked on Windows while a VM still runs; it goes away on a later refresh


def _images_in_use(settings: Settings) -> set[str]:
    """File names of the images that VMs were last started with, so that a stopped VM can boot without a download."""
    names: set[str] = set()
    vms = settings.vms_dir
    for meta in vms.glob("*/vm.json") if vms.is_dir() else ():
        try:
            sha = json.loads(meta.read_text(encoding="utf-8")).get("knowledge_sha256", "")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(sha, str) and _SHA256.fullmatch(sha):
            names.add(sha + ".iso")
    return names
