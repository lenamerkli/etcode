"""Tests for the read-only knowledge Docker tool server, pplx-embed-v2-late indexing,
and the ``search_knowledge`` backend tool / sub-agent.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from etcode_backend.knowledge_agent import (
    KNOWLEDGE_AGENT_TOOL_NAMES,
    KNOWLEDGE_AGENT_TOOLS,
    run_knowledge_search,
)
from etcode_backend.knowledge_sandbox import FIXED_EMBEDDING_MODEL, KnowledgeSandbox
from etcode_backend.tools import BACKEND_TOOLS, tool_names, tools_for

from conftest import A, FakeUpstream, messages, new_session, say, wait_for, wait_status

KNOWLEDGE_DOCKER_DIR = Path(__file__).resolve().parents[1] / "knowledge_docker"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# --- Docker tool server (knowledge_docker/app.py) -----------------------------------------

def test_knowledge_docker_app_exposes_only_allowed_routes(tmp_path, monkeypatch):
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "note.wiki").write_text("== Crafting ==\nIron pickaxe requires 3 iron ingots.\n", encoding="utf-8")
    (kb / ".minecraft.wiki").write_text("Dot prefixed wiki page about minecraft.\n", encoding="utf-8")
    (kb / ".secret").write_text("should be skipped\n", encoding="utf-8")
    idx_dir = tmp_path / "idx"
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("ACCESS_TOKEN", "test-tok")
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(kb))
    monkeypatch.setenv("AGENTICRAG_INDEX_DIR", str(idx_dir))
    monkeypatch.setenv("AGENTICRAG_CACHE_DIR", str(cache_dir))

    app_mod = _load_module("knowledge_docker_app_test", KNOWLEDGE_DOCKER_DIR / "app.py")
    app_mod.BASH_USER = ""  # run as current test user
    client = app_mod.app.test_client()
    hdrs = {"Authorization": "Bearer test-tok"}

    # Auth required
    assert client.get("/").status_code == 401
    assert client.get("/", headers=hdrs).status_code == 200

    # Excluded routes must not exist
    for excluded in (
        "/write_to_file", "/replace_in_file", "/view_image", "/upload", "/download",
        "/list_dir", "/bash_stream", "/pending_documents", "/skills", "/scripts",
    ):
        assert client.post(excluded, json={}, headers=hdrs).status_code in (404, 405), excluded
        assert client.get(excluded, headers=hdrs).status_code in (404, 405), excluded

    # Path escape rejected
    assert client.post("/read_file", json={"path": "/etc/passwd"}, headers=hdrs).status_code == 400
    assert client.post("/bash", json={"command": "pwd", "directory": "/etc"}, headers=hdrs).status_code == 400

    # read_file works inside knowledge root
    r = client.post("/read_file", json={"path": str(kb / "note.wiki")}, headers=hdrs)
    assert r.status_code == 200
    assert "Iron pickaxe" in r.json["content"]

    # bash works inside knowledge root
    r = client.post("/bash", json={"command": "cat note.wiki"}, headers=hdrs)
    assert r.status_code == 200 and r.json["returncode"] == 0
    assert "Iron pickaxe" in r.json["stdout"]

    # index_folder + search_folder (keyword mode) index .wiki and dot-prefixed .wiki, skip .secret
    r = client.post(
        "/index_folder",
        json={"path": str(kb), "embedding": {"model": "", "length": 1200, "overlap": 150}},
        headers=hdrs,
    )
    assert r.status_code == 200, r.json
    assert r.json["files"]["total"] == 2  # note.wiki + .minecraft.wiki; .secret skipped

    r = client.post(
        "/search_folder",
        json={
            "path": str(kb),
            "query": "Iron pickaxe",
            "mode": "keyword",
            "embedding": {"model": "", "length": 1200, "overlap": 150},
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.json
    assert len(r.json["hits"]) == 1
    assert r.json["hits"][0]["path"].endswith("note.wiki")
    assert r.json["hits"][0]["heading"] == "Crafting"

    # convert=True is refused
    r = client.post(
        "/index_folder",
        json={"path": str(kb), "convert": True, "embedding": {"model": "", "length": 1200, "overlap": 150}},
        headers=hdrs,
    )
    assert r.status_code == 400


def test_pplx_late_interaction_indexing_and_maxsim(tmp_path, monkeypatch):
    """Fake llama-server serving /tokenize and /embeddings (pooling none, multi-vector)."""
    calls = {"tokenize": [], "embeddings": []}

    def _vec(text_or_ids):
        # Simple deterministic 4-d vectors based on presence of keywords / token ids.
        if isinstance(text_or_ids, list):
            return [[1.0, 0.0, 0.0, 0.0] if tid == 100 else
                    [0.0, 1.0, 0.0, 0.0] if tid == 200 else
                    [0.0, 0.0, 1.0, 0.0] if tid == 300 else
                    [0.0, 0.0, 0.0, 1.0]
                    for tid in text_or_ids]
        return [[0.0, 0.0, 0.0, 1.0]]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/tokenize":
                content = body["content"].lower()
                calls["tokenize"].append(content)
                toks = []
                # Include punctuation token id 5 (in PPLX_DOC_SKIPLIST) to verify masking.
                toks.append(5)
                if "redstone" in content:
                    toks.append(100)
                if "furnace" in content:
                    toks.append(200)
                if not toks:
                    toks.append(300)
                resp = json.dumps({"tokens": toks}).encode()
            elif self.path == "/embeddings":
                contents = body["content"]
                calls["embeddings"].append(contents)
                resp = json.dumps([{"embedding": _vec(c)} for c in contents]).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        kb = tmp_path / "kb"
        kb.mkdir()
        (kb / "redstone.wiki").write_text("== Redstone ==\nRedstone dust transmits power.\n", encoding="utf-8")
        (kb / "furnace.wiki").write_text("== Furnace ==\nA furnace smelts ores.\n", encoding="utf-8")
        monkeypatch.setenv("AGENTICRAG_INDEX_DIR", str(tmp_path / "idx"))
        monkeypatch.setenv("AGENTICRAG_CACHE_DIR", str(tmp_path / "cache"))

        doc_idx = _load_module("knowledge_doc_idx_test", KNOWLEDGE_DOCKER_DIR / "opt" / "document_index.py")
        cfg = {
            "base_url": f"http://127.0.0.1:{server.server_port}",
            "api_key": "",
            "model": FIXED_EMBEDDING_MODEL,
            "mode": "pplx_late",
            "length": 1200,
            "overlap": 150,
        }
        summary = doc_idx.index_folder(str(kb), cfg)
        assert summary["dimension"] == 4
        assert summary["embedded_chunks"] == 2
        assert summary["missing_vectors"] == 0
        # Documents must have been prefixed with PPLX_DOC_PREFIX_ID (248078)
        assert any(batch[0][0] == doc_idx.PPLX_DOC_PREFIX_ID for batch in calls["embeddings"])

        result = doc_idx.search_folder(str(kb), "redstone", cfg, mode="semantic", top_k=5)
        assert result["hits"][0]["path"].endswith("redstone.wiki")
        # Queries must have been prefixed with PPLX_QUERY_PREFIX_ID (248077)
        assert any(batch[0][0] == doc_idx.PPLX_QUERY_PREFIX_ID for batch in calls["embeddings"])
    finally:
        server.shutdown()


# --- Sub-agent & backend tool wiring -------------------------------------------------------

def test_knowledge_agent_has_only_four_tools():
    assert KNOWLEDGE_AGENT_TOOL_NAMES == {"bash", "read_file", "index_folder", "search_folder"}
    for forbidden in (
        "write_to_file", "replace_in_file", "view_image", "websearch",
        "confluence_sync", "document_to_markdown", "image_analysis", "webpage_to_markdown", "skills",
    ):
        assert forbidden not in KNOWLEDGE_AGENT_TOOL_NAMES
    assert len(KNOWLEDGE_AGENT_TOOLS) == 4


def test_search_knowledge_tool_is_backend_tool_and_gated():
    assert "search_knowledge" in BACKEND_TOOLS
    assert "search_knowledge" not in tool_names(tools_for(False, False, knowledge_search=False))
    assert "search_knowledge" in tool_names(tools_for(False, False, knowledge_search=True))


def test_knowledge_agent_runs_multi_turn_loop_and_accumulates_cost(settings, upstream):
    class FakeSandbox:
        def __init__(self):
            self.calls = []

        def ensure_started(self):
            pass

        def search_folder(self, payload):
            self.calls.append(("search_folder", payload))
            return {
                "query": payload["query"],
                "mode": "hybrid",
                "hits": [{"path": "/home/agent/knowledge/iron.wiki", "start_line": 1, "end_line": 5,
                          "heading": "Smelting", "score": 0.9, "matched": ["keyword", "semantic"],
                          "snippet": "Smelt raw iron in a furnace."}],
                "notes": [],
            }

        def read_file(self, payload):
            self.calls.append(("read_file", payload))
            return {
                "content": "== Smelting ==\nSmelt raw iron in a furnace to get iron ingots.\n",
                "first_char": 0, "last_char": 54, "first_line": 1, "last_line": 2,
                "total_lines": 2, "unread_chars": 0, "unread_lines": 0,
            }

        def bash(self, payload, timeout=60.0):
            raise AssertionError("not expected")

        def index_folder(self, payload, timeout=600.0):
            raise AssertionError("not expected")

        def cancel_request(self, request_id):
            pass

    upstream.script = [
        FakeUpstream.tool_reply(
            [("k1", "search_folder", {"path": "/home/agent/knowledge", "query": "smelt iron"})],
            usage={"cost": 0.001},
        ),
        FakeUpstream.tool_reply(
            [("k2", "read_file", {"path": "/home/agent/knowledge/iron.wiki"})],
            usage={"cost": 0.002},
        ),
        FakeUpstream.text_reply(
            "Smelt raw iron in a furnace (`/home/agent/knowledge/iron.wiki:1-2`).",
            usage={"cost": 0.003},
        ),
    ]
    sandbox = FakeSandbox()
    res = run_knowledge_search(
        "How do you smelt iron?",
        knowledge_model="claude-haiku-5.5",
        settings=settings,
        sandbox=sandbox,
    )
    assert "iron.wiki" in res.text
    assert res.turns == 3
    assert res.tool_calls == 2
    assert float(res.cost) == pytest.approx(0.006)
    assert [c[0] for c in sandbox.calls] == ["search_folder", "read_file"]
    # Verify only the 4 allowed tools were sent to the LLM
    sent_names = {t["function"]["name"] for t in upstream.requests[0]["body"]["tools"]}
    assert sent_names == {"bash", "read_file", "index_folder", "search_folder"}


def test_session_knowledge_settings_and_backend_tool_execution(client, worker, upstream, settings):
    # Unknown knowledge_model rejected
    r = client.post(
        "/session",
        json={"model": "arena-coding-router", "knowledge_search": True, "knowledge_model": "nope"},
        headers=A,
    )
    assert r.status_code == 400 and r.json["error"]["code"] == "unknown_model"

    # Valid session carries knowledge fields & fixed embedding model
    sid = new_session(client, model="claude-sonnet-5.5", knowledge_search=True, knowledge_model="claude-haiku-5.5")
    meta = client.get(f"/session/{sid}", headers=A).json
    assert meta["knowledge_search"] is True
    assert meta["knowledge_model"] == "claude-haiku-5.5"
    assert meta["knowledge_embedding_model"] == FIXED_EMBEDDING_MODEL

    # PATCH /session/<sid>/knowledge updates settings while idle
    r = client.patch(f"/session/{sid}/knowledge", json={"knowledge_model": "gpt-6-luna"}, headers=A)
    assert r.status_code == 200 and r.json["knowledge_model"] == "gpt-6-luna"

    # Main model sees search_knowledge tool; calling it invokes backend tool runner
    upstream.script = [
        FakeUpstream.tool_reply([("call_k", "search_knowledge", {"query": "how do pistons work"})]),
        FakeUpstream.text_reply("Pistons push up to 12 blocks."),
    ]
    say(client, sid, "explain pistons")
    wait_status(client, sid, "awaiting_tools")
    main_tools = {t["function"]["name"] for t in upstream.requests[0]["body"]["tools"]}
    assert "search_knowledge" in main_tools

    pending = client.get(f"/session/{sid}", headers=A).json["pending_tool_calls"]
    assert pending == [{
        "id": "call_k",
        "name": "search_knowledge",
        "arguments": {"query": "how do pistons work"},
        "resolved": False,
        "backend": True,
    }]

    # Running without Docker returns a clean error tool result rather than crashing
    r = client.post(f"/session/{sid}/tool-calls/call_k/run", headers=A)
    assert r.status_code == 200
    assert r.json["tool_call_id"] == "call_k"
    assert r.json["content"][0]["type"] == "text"
    wait_status(client, sid, "idle")
    assert any(m["message"]["role"] == "tool" for m in messages(client, sid))


def test_knowledge_sandbox_adds_dac_override_for_host_owned_mounts(tmp_path, monkeypatch):
    kb = tmp_path / "kb"
    kb.mkdir()
    docker_dir = tmp_path / "docker"
    docker_dir.mkdir()
    (docker_dir / "DOCKERFILE").write_text("FROM scratch\n", encoding="utf-8")

    from etcode_backend.config import Settings as BackendSettings

    settings = BackendSettings(
        data_dir=tmp_path / "data",
        knowledge_dir=kb,
        knowledge_docker_dir=docker_dir,
    )
    sandbox = KnowledgeSandbox(settings)
    commands: list[list[str]] = []

    def fake_run_docker(args, *, timeout=300):
        commands.append(args)
        if args[0] == "ps":
            return ""
        if args[0] == "port":
            return "127.0.0.1:45678\n"
        return ""

    monkeypatch.setattr("etcode_backend.knowledge_sandbox._run_docker", fake_run_docker)
    monkeypatch.setattr(sandbox, "_ensure_image", lambda: None)
    monkeypatch.setattr(sandbox, "check_health", lambda timeout=2.0: False)
    monkeypatch.setattr(sandbox, "wait_until_healthy", lambda attempts=60, delay=0.5: True)

    sandbox.ensure_started()
    run_cmd = next(cmd for cmd in commands if cmd[0] == "run")
    assert "--cap-drop=ALL" in run_cmd
    assert "--cap-add=SETUID" in run_cmd
    assert "--cap-add=SETGID" in run_cmd
    assert "--cap-add=DAC_OVERRIDE" in run_cmd
