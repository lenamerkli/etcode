"""Read-only reference material for the managers: a versioned ISO 9660 image built from a directory.

The backend is the source of truth. At startup it scans ``Settings.knowledge_dir``, computes a content version
(SHA-256 over every file's relative path, size and digest, plus the generated notice) and, if the image for that
version does not exist yet, builds ``<data_dir>/knowledge/<version>.iso``. The image is written to a temporary
file and renamed into place, so concurrent Gunicorn workers building the same version are safe.

The manager downloads the image, verifies its SHA-256 from ``GET /knowledge`` and attaches it to the VM as a
read-only drive. The VM mounts it at ``/home/agent/knowledge``.

Rules:
* Only regular files are included. Hidden files and directories and symbolic links are skipped and reported.
* Paths are relative to the knowledge directory; the image keeps the directory tree. Names are stored with Rock
  Ridge, so the VM sees the original file names.
* The image is generated from the directory only. Nothing is read from the request.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pycdlib

from .config import Settings

log = logging.getLogger(__name__)

# Bump when the image layout changes; it is part of the version, so old images are not reused.
IMAGE_FORMAT = "etcode-knowledge-iso-1"
VOLUME_ID = "ETCODE_KNOWLEDGE"
MOUNT_PATH = "/home/agent/knowledge"
MEDIA_TYPE = "application/x-iso9660-image"
NOTICE_NAME = "NOTICE.txt"

NOTICE_TEXT = """\
etcode knowledge base
=====================

This image contains reference material copied from wikis. Each page keeps the license of the wiki it
comes from. The pages are published under one or more of these licenses:

  * Creative Commons Attribution-NonCommercial-ShareAlike 3.0 Unported (CC BY-NC-SA 3.0)
  * Creative Commons Attribution-ShareAlike 3.0 Unported (CC BY-SA 3.0)
  * Creative Commons Attribution-ShareAlike 4.0 International (CC BY-SA 4.0)

Use and redistribution of a page must follow the license that applies to it. Pages are not individually
labelled in this image. The Minecraft Wiki and the Create Mod wiki are the sources, and their pages are
attributed to their contributors. Text and images are provided as they are, without warranty.

This image is read-only.
"""


class KnowledgeUnavailable(RuntimeError):
    """The knowledge directory is missing or the image could not be built."""


@dataclass(frozen=True)
class KnowledgeFile:
    rel: str       # POSIX path relative to the knowledge directory
    path: Path     # absolute local path
    size: int
    sha256: str


@dataclass(frozen=True)
class KnowledgeImage:
    version: str
    path: Path
    size: int
    sha256: str      # SHA-256 of the ISO file (what the manager verifies)
    file_count: int
    directory_count: int
    generated_at: str
    skipped: tuple[str, ...] = field(default_factory=tuple)

    def metadata(self) -> dict:
        return {
            "version": self.version,
            "sha256": self.sha256,
            "size": self.size,
            "media_type": MEDIA_TYPE,
            "mount_path": MOUNT_PATH,
            "file_count": self.file_count,
            "directory_count": self.directory_count,
            "generated_at": self.generated_at,
        }


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _hidden(name: str) -> bool:
    """Dot-files are left out, except wiki pages: some page titles start with a dot (e.g. ``.minecraft``)."""
    return name.startswith(".") and not name.endswith(".wiki")


def scan(root: Path) -> tuple[list[KnowledgeFile], list[str], list[str]]:
    """Return ``(files, directories, skipped)`` below *root*, sorted, with hidden entries and symlinks left out."""
    if not root.is_dir():
        raise KnowledgeUnavailable(f"knowledge directory not found: {root}")
    files: list[KnowledgeFile] = []
    directories: list[str] = []
    skipped: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept_dirs = []
        for name in sorted(dirnames):
            rel = (current / name).relative_to(root).as_posix()
            if _hidden(name) or (current / name).is_symlink():
                skipped.append(rel)
                continue
            kept_dirs.append(name)
            directories.append(rel)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            full = current / name
            rel = full.relative_to(root).as_posix()
            if _hidden(name) or full.is_symlink() or not full.is_file():
                skipped.append(rel)
                continue
            if len(name.encode("utf-8")) > 240:
                raise KnowledgeUnavailable(f"file name too long for the image: {rel}")
            digest, size = _sha256_file(full)
            files.append(KnowledgeFile(rel=rel, path=full, size=size, sha256=digest))
    files.sort(key=lambda f: f.rel)
    directories.sort()
    return files, directories, sorted(skipped)


def content_version(files: list[KnowledgeFile]) -> str:
    """Hash of everything the image contains, so that any change yields a new version."""
    h = hashlib.sha256()
    h.update(IMAGE_FORMAT.encode() + b"\n")
    h.update(NOTICE_TEXT.encode("utf-8") + b"\n")
    for f in files:
        h.update(f"{f.rel}\0{f.size}\0{f.sha256}\n".encode("utf-8"))
    return h.hexdigest()


def _build_iso(files: list[KnowledgeFile], directories: list[str], out: Path) -> None:
    """Write the ISO to *out*. Directories are stored with 8.3 names, real names go in Rock Ridge."""
    iso = pycdlib.PyCdlib()
    iso.new(vol_ident=VOLUME_ID, rock_ridge="1.09")
    dir_paths: dict[str, str] = {"": "/"}
    for index, rel in enumerate(directories, start=1):
        parent_rel, _, name = rel.rpartition("/")
        parent_iso = dir_paths[parent_rel]
        iso_path = f"{parent_iso.rstrip('/')}/D{index:06d}"
        iso.add_directory(iso_path, rr_name=name)
        dir_paths[rel] = iso_path
    for index, f in enumerate(files, start=1):
        parent_rel, _, name = f.rel.rpartition("/")
        parent_iso = dir_paths[parent_rel]
        iso_path = f"{parent_iso.rstrip('/')}/F{index:06d}.;1"
        iso.add_file(str(f.path), iso_path=iso_path, rr_name=name)
    notice = NOTICE_TEXT.encode("utf-8")
    iso.add_fp(io.BytesIO(notice), len(notice), iso_path="/NOTICE.;1", rr_name=NOTICE_NAME)
    # A unique temporary name: several Gunicorn workers may build the same version at once.
    tmp = out.with_name(f"{out.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        iso.write(str(tmp))
    finally:
        iso.close()
    os.replace(tmp, out)


PRUNE_AFTER_SECONDS = 24 * 3600


def _prune_old_images(out_dir: Path, keep: Path) -> None:
    """Delete superseded images that have not been written for a day.

    A recent image is kept on purpose: another worker process may still be serving it until it restarts.
    """
    cutoff = datetime.now(timezone.utc).timestamp() - PRUNE_AFTER_SECONDS
    for old in out_dir.glob("*.iso"):
        if old != keep and old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)


class KnowledgeService:
    """Holds the current image. Building happens once per version, at construction and on refresh."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.Lock()
        self._image: KnowledgeImage | None = None
        self._error: str | None = None
        try:
            self.refresh()
        except KnowledgeUnavailable as exc:
            self._error = str(exc)
            log.warning("knowledge image unavailable: %s", exc)

    @property
    def image(self) -> KnowledgeImage:
        if self._image is None:
            raise KnowledgeUnavailable(self._error or "knowledge image not built")
        return self._image

    def refresh(self) -> KnowledgeImage:
        """Rescan the directory and build the image if its version is new. Safe to call from several workers."""
        with self._lock:
            files, directories, skipped = scan(self.settings.knowledge_dir)
            version = content_version(files)
            out_dir = self.settings.knowledge_image_dir
            out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = out_dir / f"{version}.iso"
            if not path.is_file():
                log.info("building knowledge image %s (%d files)", version[:12], len(files))
                _build_iso(files, directories, path)
            _prune_old_images(out_dir, keep=path)
            digest, size = _sha256_file(path)
            self._image = KnowledgeImage(
                version=version,
                path=path,
                size=size,
                sha256=digest,
                file_count=len(files) + 1,  # + NOTICE.txt
                directory_count=len(directories),
                generated_at=datetime.now(timezone.utc).isoformat(),
                skipped=tuple(skipped),
            )
            self._error = None
            return self._image
