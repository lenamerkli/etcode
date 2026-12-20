"""Dedicated knowledge-base sub-agent executed by the ``search_knowledge`` backend tool.

Runs inside the backend against the read-only Docker sandbox managed by :mod:`knowledge_sandbox`.
The sub-agent has access to **only** 4 tools:
  * ``read_file``
  * ``bash``
  * ``index_folder``
  * ``search_folder``

There is no ``write_to_file``, ``replace_in_file``, ``view_image``, ``websearch``,
``confluence_sync``, ``document_to_markdown``, ``image_analysis``, ``webpage_to_markdown``,
or ``skills``.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .catalog import ModelInfo, get_model
from .config import Settings
from .errors import ProviderError
from .knowledge_sandbox import FIXED_EMBEDDING_MODEL, KNOWLEDGE_MOUNT, KnowledgeSandbox, KnowledgeSandboxError
from .providers import CancelToken, get_provider

log = logging.getLogger("etcode.knowledge_agent")

MAX_RESULT_CHARS = 100_000
MAX_FINAL_CHARS = 100_000

KNOWLEDGE_AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Execute a read-only bash shell command inside /home/agent/knowledge. Returns stdout, stderr and exit code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The command to execute"},
                    "timeout": {"type": "integer", "description": "The timeout for the command in seconds", "default": 60},
                    "directory": {
                        "type": "string",
                        "description": "The working directory inside /home/agent/knowledge",
                        "default": KNOWLEDGE_MOUNT,
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "The maximum number of characters of output.",
                        "default": 100000,
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read the contents of a file inside /home/agent/knowledge. If both start_line and start_char "
                "are provided, the one further from the start will be used. If both end_line and end_char "
                "are provided, the one further from the end will be used."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "The path to the file to read"},
                    "start_line": {"type": "integer", "description": "The line to start reading from, 1-indexed", "default": 1},
                    "end_line": {"type": "integer", "description": "The line to end reading at", "default": 1000},
                    "max_chars": {"type": "integer", "description": "The maximum number of characters to read", "default": 1000000},
                    "start_char": {"type": "integer", "description": "The character to start reading from, 0-indexed", "default": 0},
                    "end_char": {"type": "integer", "description": "The character to end reading at", "default": 100000},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "index_folder",
            "description": (
                "Index a folder under /home/agent/knowledge and all its subfolders for search_folder. "
                "The knowledge base is automatically indexed at startup; only call this if search_folder "
                "reports that an index is missing or stale. Returns a summary as JSON."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "The folder to index", "default": KNOWLEDGE_MOUNT},
                    "force": {"type": "boolean", "description": "Rebuild the index from scratch", "default": False},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_folder",
            "description": (
                "Search an indexed folder under /home/agent/knowledge. Returns the best matching passages "
                "with their path, line range, heading and snippet; read full passages with read_file afterwards."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "The indexed folder", "default": KNOWLEDGE_MOUNT},
                    "query": {"type": "string", "description": "What to search for, as keywords or a question"},
                    "mode": {
                        "type": "string",
                        "enum": ["hybrid", "keyword", "semantic"],
                        "description": "'keyword' matches words (bm25), 'semantic' matches meaning (late-interaction embeddings), 'hybrid' combines both",
                        "default": "hybrid",
                    },
                    "top_k": {"type": "integer", "description": "The number of results, at most 50", "default": 20},
                    "glob": {
                        "type": "string",
                        "description": "Only search paths (relative to the folder) matching this pattern, e.g. '**/*.wiki' or 'minecraft/*'",
                    },
                    "max_per_file": {"type": "integer", "description": "The maximum number of results from one file", "default": 3},
                    "raw": {
                        "type": "boolean",
                        "description": 'Pass the query to SQLite FTS5 unchanged for keyword search, allowing "exact phrases", AND, OR, NOT and NEAR',
                        "default": False,
                    },
                },
                "required": ["path", "query"],
            },
        },
    },
]

KNOWLEDGE_AGENT_TOOL_NAMES = frozenset(t["function"]["name"] for t in KNOWLEDGE_AGENT_TOOLS)

KNOWLEDGE_SYSTEM_PROMPT = f"""\
You are a dedicated research assistant operating inside a read-only Docker sandbox.
Your sole job is to answer the caller's question accurately using the reference material in `{KNOWLEDGE_MOUNT}`.

# Available tools
You have ONLY four tools:
- `search_folder`: hybrid keyword + semantic search over the indexed knowledge base (`{FIXED_EMBEDDING_MODEL}`).
- `index_folder`: rebuild or update the index if `search_folder` reports a missing or stale index (the index is normally built automatically at startup).
- `read_file`: read exact lines/characters from files under `{KNOWLEDGE_MOUNT}`.
- `bash`: run read-only shell commands (e.g. `rg`, `grep`, `ls`) inside `{KNOWLEDGE_MOUNT}`.

# Environment rules
- `{KNOWLEDGE_MOUNT}` is read-only. You cannot create or modify files.
- Some subdirectories contain over 10,000 `.wiki` files. Prefer `search_folder` (and `rg` when needed) over broad `ls` or `find`.
- Always verify snippets by reading the relevant file sections with `read_file` before answering.

# Output
- Provide a concise, factual answer tailored for a coding agent.
- Cite exact file paths, headings, and line ranges for every important fact.
- Quote exact formulas, syntax, IDs, recipes, or parameters verbatim when relevant.
- If the knowledge base does not contain the answer, say so clearly instead of guessing.
"""


@dataclass
class KnowledgeSearchResult:
    text: str
    cost: Decimal | None = None
    unpriced_generations: int = 0
    turns: int = 0
    tool_calls: int = 0
    usage_entries: list[dict[str, Any]] = field(default_factory=list)


def _null(value: Any) -> str:
    return "null" if value is None else str(value)


def format_read_result(path: str, meta: dict[str, Any], text: str) -> str:
    return (
        f"<path>{path}</path>\n"
        f"<first_char>{meta.get('first_char')}</first_char>\n"
        f"<last_char>{_null(meta.get('last_char'))}</last_char>\n"
        f"<first_line>{meta.get('first_line', 0)}</first_line>\n"
        f"<last_line>{_null(meta.get('last_line'))}</last_line>\n"
        f"<total_lines>{meta.get('total_lines', 0)}</total_lines>\n"
        f"<unread_chars>{meta.get('unread_chars', 0)}</unread_chars>\n"
        f"<unread_lines>{meta.get('unread_lines', 0)}</unread_lines>\n"
        f"<content>{text}</content>"
    )


def format_search_result(response: dict[str, Any]) -> str:
    output = f"<query>{response.get('query', '')}</query>\n<mode>{response.get('mode', '')}</mode>\n"
    output += "".join(f"<note>{note}</note>\n" for note in response.get("notes") or [])
    hits = response.get("hits") or []
    if not hits:
        return output + "<note>No results found.</note>\n"
    for hit in hits:
        output += f"<result>\n<path>{hit['path']}</path>\n"
        output += f"<lines>{hit['start_line']}-{hit['end_line']}</lines>\n"
        if hit.get("heading"):
            output += f"<heading>{hit['heading']}</heading>\n"
        output += (
            f"<score>{hit['score']}</score>\n"
            f"<matched>{','.join(hit['matched'])}</matched>\n"
            f"<snippet>{hit['snippet']}</snippet>\n</result>\n"
        )
    return output


def _execute_sandbox_tool(
    name: str,
    arguments: dict[str, Any],
    sandbox: KnowledgeSandbox,
    cancel: CancelToken,
) -> str:
    if cancel.cancelled:
        return "Error: cancelled."
    if name not in KNOWLEDGE_AGENT_TOOL_NAMES:
        return f"Error: `{name}` is not available in the knowledge base sandbox."
    request_id = str(uuid.uuid4())
    unregister = cancel.on_cancel(lambda: sandbox.cancel_request(request_id))
    try:
        if name == "bash":
            command = arguments.get("command")
            if not isinstance(command, str) or not command:
                return 'Error: the parameter "command" is required'
            timeout = int(arguments.get("timeout", 60) or 60)
            directory = arguments.get("directory") or KNOWLEDGE_MOUNT
            max_chars = int(arguments.get("max_chars", MAX_RESULT_CHARS) or MAX_RESULT_CHARS)
            resp = sandbox.bash(
                {
                    "command": command,
                    "timeout": timeout,
                    "directory": directory,
                    "max_chars": max_chars,
                    "request_id": request_id,
                },
                timeout=max(timeout + 15.0, 30.0),
            )
            if resp.get("error"):
                return f"Error: {resp['error']}"
            out = (
                f"<returncode>{resp.get('returncode')}</returncode>\n"
                f"<stderr>{resp.get('stderr', '')}</stderr>\n"
                f"<stdout>{resp.get('stdout', '')}</stdout>"
            )
            return out[:max_chars] + "<truncated>" if len(out) > max_chars else out

        if name == "read_file":
            path = arguments.get("path")
            if not isinstance(path, str) or not path:
                return 'Error: the parameter "path" is required'
            payload = {
                "path": path,
                "start_line": int(arguments.get("start_line", 1) or 1),
                "end_line": int(arguments.get("end_line", 1000) or 1000),
                "start_char": int(arguments.get("start_char", 0) or 0),
                "end_char": int(arguments.get("end_char", 100000) or 100000),
                "max_chars": int(arguments.get("max_chars", 1_000_000) or 1_000_000),
            }
            resp = sandbox.read_file(payload)
            if resp.get("error"):
                return f"Error: {resp['error']}"
            return format_read_result(path, resp, resp.get("content", ""))

        if name == "index_folder":
            path = arguments.get("path") or KNOWLEDGE_MOUNT
            if not isinstance(path, str):
                return 'Error: the parameter "path" must be a string'
            resp = sandbox.index_folder(
                {
                    "path": path,
                    "convert": False,
                    "force": bool(arguments.get("force", False)),
                    "request_id": request_id,
                },
                timeout=600.0,
            )
            if resp.get("error"):
                return f"Error: {resp['error']}"
            return json.dumps(resp, ensure_ascii=False)

        if name == "search_folder":
            path = arguments.get("path") or KNOWLEDGE_MOUNT
            query = arguments.get("query")
            if not isinstance(query, str) or not query.strip():
                return 'Error: the parameter "query" is required'
            mode = arguments.get("mode") or "hybrid"
            if mode not in ("hybrid", "keyword", "semantic"):
                return 'Error: the parameter "mode" must be "hybrid", "keyword" or "semantic"'
            payload = {
                "path": path,
                "query": query,
                "mode": mode,
                "top_k": min(max(int(arguments.get("top_k", 20) or 20), 1), 50),
                "glob": arguments.get("glob") or None,
                "max_per_file": max(int(arguments.get("max_per_file", 3) or 3), 1),
                "raw": bool(arguments.get("raw", False)),
            }
            resp = sandbox.search_folder(payload)
            if resp.get("error"):
                return f"Error: {resp['error']}"
            return format_search_result(resp)

        return f"Error: unknown tool `{name}`"
    except KnowledgeSandboxError as exc:
        return f"Error: {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"Error executing `{name}`: {exc}"
    finally:
        unregister()


def _normalize_call(raw: dict[str, Any], index: int) -> dict[str, Any]:
    call_id = raw.get("id") or f"kcall_{uuid.uuid4().hex[:16]}"
    raw_args = raw.get("arguments") or "{}"
    try:
        parsed = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else (
            raw_args if isinstance(raw_args, dict) else {}
        )
        if not isinstance(parsed, dict):
            raise ValueError("arguments must be an object")
    except ValueError:
        parsed = {}
    return {"id": call_id, "name": raw.get("name", ""), "arguments": parsed}


def _no_images(_hash: str) -> tuple[str, bytes]:
    raise ProviderError("unsupported_media", "Knowledge agent does not support images")


def _resolve_model(knowledge_model: str | None, parent_model: str | None, settings: Settings) -> ModelInfo:
    for candidate in (knowledge_model, settings.knowledge_default_model, parent_model):
        if candidate:
            info = get_model(candidate)
            if info is not None:
                return info
    raise ValueError(f"Unknown knowledge model: {knowledge_model!r}")


def run_knowledge_search(
    query: str,
    *,
    knowledge_model: str | None,
    parent_model: str | None = None,
    settings: Settings,
    sandbox: KnowledgeSandbox | None = None,
    cancel: CancelToken | None = None,
) -> KnowledgeSearchResult:
    """Run the read-only knowledge base sub-agent to answer ``query``."""
    if not query or not query.strip():
        return KnowledgeSearchResult(text='Error: the parameter "query" is required.')

    cancel = cancel or CancelToken()
    model = _resolve_model(knowledge_model, parent_model, settings)
    provider = get_provider(model.provider, settings)
    sandbox = sandbox or KnowledgeSandbox(settings)

    try:
        sandbox.ensure_started()
    except KnowledgeSandboxError as exc:
        return KnowledgeSearchResult(text=f"Error: knowledge base sandbox is unavailable: {exc}")

    history: list[dict[str, Any]] = [
        {"role": "system", "content": [{"type": "text", "text": KNOWLEDGE_SYSTEM_PROMPT}]},
        {"role": "user", "content": [{"type": "text", "text": query.strip()}]},
    ]
    total_cost: Decimal | None = None
    unpriced = 0
    usage_entries: list[dict[str, Any]] = []
    tool_calls_count = 0
    turns = 0
    deadline = time.monotonic() + settings.knowledge_agent_timeout
    last_text = ""

    max_turns = max(1, settings.knowledge_agent_max_turns)
    for turn in range(max_turns):
        if cancel.cancelled:
            return KnowledgeSearchResult(
                text="Error: knowledge search was cancelled.",
                cost=total_cost,
                unpriced_generations=unpriced,
                turns=turns,
                tool_calls=tool_calls_count,
                usage_entries=usage_entries,
            )
        if time.monotonic() >= deadline:
            break
        turns = turn + 1
        text_parts: list[str] = []
        raw_calls: list[dict[str, Any]] = []
        usage: dict[str, Any] | None = None

        try:
            for event in provider.stream(model, history, KNOWLEDGE_AGENT_TOOLS, {}, _no_images, cancel):
                if event.kind == "text":
                    text_parts.append(event.data)
                elif event.kind == "tool_call":
                    raw_calls.append(event.data)
                elif event.kind == "usage":
                    usage = event.data
        except Exception as exc:  # noqa: BLE001
            log.warning("Knowledge agent generation failed on turn %d: %s", turns, exc)
            return KnowledgeSearchResult(
                text=f"Error: knowledge agent LLM call failed: {exc}",
                cost=total_cost,
                unpriced_generations=unpriced,
                turns=turns,
                tool_calls=tool_calls_count,
                usage_entries=usage_entries,
            )

        if usage is not None:
            usage_entries.append(usage)
        cost = provider.extract_cost(usage or {}, model) if usage else None
        if cost is not None:
            total_cost = (total_cost or Decimal(0)) + cost
        elif usage or text_parts or raw_calls:
            unpriced += 1

        text = "".join(text_parts)
        calls = [_normalize_call(c, i) for i, c in enumerate(raw_calls)]
        last_text = text or last_text

        history.append({
            "role": "assistant",
            "text": {"type": "text", "text": text},
            "reasoning": {"type": "text", "text": ""},
            "tool_calls": calls,
            "status": "complete",
            "error": None,
        })

        if not calls:
            final = text.strip() or "(Knowledge agent returned an empty answer.)"
            return KnowledgeSearchResult(
                text=final[:MAX_FINAL_CHARS],
                cost=total_cost,
                unpriced_generations=unpriced,
                turns=turns,
                tool_calls=tool_calls_count,
                usage_entries=usage_entries,
            )

        for call in calls:
            if cancel.cancelled or time.monotonic() >= deadline:
                result_text = "Error: knowledge search stopped before this tool call completed."
            else:
                tool_calls_count += 1
                result_text = _execute_sandbox_tool(call["name"], call["arguments"], sandbox, cancel)
            history.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": [{"type": "text", "text": result_text[:MAX_RESULT_CHARS]}],
            })

    summary = last_text.strip()
    note = f"\n\n[Note: knowledge search stopped after {turns} turn(s) / timeout.]"
    final = (summary + note) if summary else f"Error: knowledge search reached its turn/time limit after {turns} turn(s) without a final answer."
    return KnowledgeSearchResult(
        text=final[:MAX_FINAL_CHARS],
        cost=total_cost,
        unpriced_generations=unpriced,
        turns=turns,
        tool_calls=tool_calls_count,
        usage_entries=usage_entries,
    )
