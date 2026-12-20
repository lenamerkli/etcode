"""Read-only knowledge image: content versioning, ISO contents, HTTP access and rules."""
import hashlib
import io
from pathlib import Path

import pycdlib
import pytest

from etcode_backend.api import create_app
from etcode_backend.config import Settings, parse_tokens
from etcode_backend.knowledge import KnowledgeService, content_version, scan

A = {"Authorization": "Bearer tok-a"}
B = {"Authorization": "Bearer tok-b"}


@pytest.fixture
def tree(tmp_path):
    src = tmp_path / "knowledge"
    (src / "minecraft" / "vanilla" / "wiki").mkdir(parents=True)
    (src / "minecraft" / "vanilla" / "wiki" / "Creeper.wiki").write_text("Creeper page\n", encoding="utf-8")
    (src / "minecraft" / "vanilla" / "wiki" / ".minecraft.wiki").write_text("dot-titled page\n", encoding="utf-8")
    (src / "minecraft" / "create_mod" / "wiki").mkdir(parents=True)
    (src / "minecraft" / "create_mod" / "wiki" / "Gearshift.wiki").write_text("Gearshift\n", encoding="utf-8")
    (src / ".git").mkdir()
    (src / ".git" / "config").write_text("secret-looking", encoding="utf-8")
    (src / "notes.txt").write_text("not a wiki page\n", encoding="utf-8")
    return src


@pytest.fixture
def settings(tmp_path, tree):
    return Settings(
        api_tokens=parse_tokens("alice:tok-a,bob:tok-b"),
        data_dir=tmp_path / "data",
        knowledge_dir=tree,
    )


@pytest.fixture
def client(settings):
    return create_app(settings).test_client()


def _read_iso(path: Path, rr: str) -> bytes:
    iso = pycdlib.PyCdlib()
    iso.open(str(path))
    buf = io.BytesIO()
    try:
        iso.get_file_from_iso_fp(buf, rr_path=rr)
    finally:
        iso.close()
    return buf.getvalue()


def test_scan_keeps_wiki_pages_including_dot_titles_and_skips_hidden_dirs(tree):
    files, directories, skipped = scan(tree)
    rels = [f.rel for f in files]
    assert "minecraft/vanilla/wiki/.minecraft.wiki" in rels
    assert "minecraft/vanilla/wiki/Creeper.wiki" in rels
    assert "notes.txt" in rels  # only dot-files are hidden; other files are kept
    assert not any(r.startswith(".git") for r in rels)
    assert ".git" in skipped
    assert "minecraft/create_mod/wiki" in directories


def test_version_depends_only_on_content(tree):
    first = content_version(scan(tree)[0])
    assert first == content_version(scan(tree)[0])
    (tree / "minecraft" / "vanilla" / "wiki" / "Creeper.wiki").write_text("changed\n", encoding="utf-8")
    assert content_version(scan(tree)[0]) != first


def test_image_is_byte_stable_for_the_same_content(settings):
    first = KnowledgeService(settings).image
    digest = first.sha256
    # Rebuild from scratch: same content must give the same bytes.
    for child in settings.knowledge_image_dir.iterdir():
        child.unlink()
    second = KnowledgeService(settings).image
    assert second.version == first.version
    assert second.sha256 == digest == hashlib.sha256(second.path.read_bytes()).hexdigest()


def test_iso_contains_every_file_with_original_name_and_bytes(settings, tree):
    image = KnowledgeService(settings).image
    assert _read_iso(image.path, "/minecraft/vanilla/wiki/Creeper.wiki") == b"Creeper page\n"
    assert _read_iso(image.path, "/minecraft/vanilla/wiki/.minecraft.wiki") == b"dot-titled page\n"
    assert _read_iso(image.path, "/minecraft/create_mod/wiki/Gearshift.wiki") == b"Gearshift\n"
    notice = _read_iso(image.path, "/NOTICE.txt").decode()
    assert "CC BY-NC-SA 3.0" in notice and "CC BY-SA 4.0" in notice and "read-only" in notice
    assert image.file_count == 5  # four files plus NOTICE.txt
    with pytest.raises(Exception):
        _read_iso(image.path, "/.git/config")


def test_missing_directory_reports_unavailable(tmp_path):
    service = KnowledgeService(Settings(data_dir=tmp_path / "d", knowledge_dir=tmp_path / "nope"))
    with pytest.raises(Exception, match="knowledge directory not found"):
        service.image


def test_info_requires_token_and_reports_hash(client, settings):
    assert client.get("/knowledge").status_code == 401
    assert client.get("/knowledge", headers={"Authorization": "Bearer wrong"}).status_code == 401
    body = client.get("/knowledge", headers=A).json
    assert body["media_type"] == "application/x-iso9660-image"
    assert body["mount_path"] == "/home/agent/knowledge"
    assert len(body["sha256"]) == 64 and len(body["version"]) == 64
    assert "path" not in body and str(settings.data_dir) not in str(body)


def test_download_matches_advertised_hash(client):
    info = client.get("/knowledge", headers=A).json
    response = client.get("/knowledge/image", headers=A)
    assert response.status_code == 200
    assert hashlib.sha256(response.data).hexdigest() == info["sha256"]
    assert response.headers["X-Knowledge-Sha256"] == info["sha256"]
    assert response.headers["Content-Type"] == "application/x-iso9660-image"
    assert len(response.data) == info["size"]


def test_download_supports_conditional_requests(client):
    first = client.get("/knowledge/image", headers=A)
    etag = first.headers["ETag"]
    again = client.get("/knowledge/image", headers={**A, "If-None-Match": etag})
    assert again.status_code == 304


def test_knowledge_is_read_only_over_http(client):
    assert client.post("/knowledge", headers=A).status_code == 405
    assert client.put("/knowledge/image", headers=A).status_code == 405
    assert client.delete("/knowledge/image", headers=A).status_code == 405


def test_any_valid_token_may_read_knowledge(client):
    assert client.get("/knowledge", headers=B).status_code == 200


def test_unavailable_when_directory_missing(tmp_path):
    settings = Settings(api_tokens=parse_tokens("alice:tok-a"), data_dir=tmp_path / "d",
                        knowledge_dir=tmp_path / "missing", knowledge_agent_enabled=False)
    client = create_app(settings).test_client()
    response = client.get("/knowledge", headers=A)
    assert response.status_code == 503
    assert response.json["error"]["code"] == "knowledge_unavailable"
    assert client.get("/knowledge/image", headers=A).status_code == 503
