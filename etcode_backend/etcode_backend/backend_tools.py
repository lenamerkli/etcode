"""Executors for tools that run on the backend (``websearch``, ``search_knowledge``, and future backend tools).

The backend no longer runs these tools by itself when a generation finishes. The client
runs every call of an assistant message in the order the model gave them and asks the
backend to execute the backend-owned ones through the tool-call endpoint. That keeps
client tools and backend tools in one strict order.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Any

from .config import Settings
from .knowledge_agent import KnowledgeSearchResult, run_knowledge_search
from .knowledge_sandbox import KnowledgeSandbox
from .providers import CancelToken
from .search import SearchQuery, get_search_provider

log = logging.getLogger("etcode.backend_tools")

MAX_SEARCH_RESULT_CHARS = 100_000


def execute_backend_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    websearch_enabled: bool,
    settings: Settings,
    knowledge_search_enabled: bool = False,
    knowledge_model: str | None = None,
    parent_model: str | None = None,
    knowledge_sandbox: KnowledgeSandbox | None = None,
    cancel: CancelToken | None = None,
) -> str | list[dict[str, Any]] | KnowledgeSearchResult:
    """Run one backend-owned tool and return its result (text, content parts, or ``KnowledgeSearchResult``).

    Errors are results, not exceptions: the session barrier must always be able to move on.
    """
    if name == "websearch":
        return _run_search(arguments, websearch_enabled, settings)
    if name == "search_knowledge":
        return _run_knowledge_search(
            arguments,
            knowledge_search_enabled,
            knowledge_model=knowledge_model,
            parent_model=parent_model,
            settings=settings,
            sandbox=knowledge_sandbox,
            cancel=cancel,
        )
    raise ValueError(f"unknown backend tool '{name}'")


def _run_search(arguments: dict[str, Any], enabled: bool, settings: Settings) -> str:
    if not enabled:
        return "Error: websearch is not enabled for this session."
    try:
        query = SearchQuery.model_validate(arguments)
        results = get_search_provider(settings).search(query)
        text = json.dumps(results, ensure_ascii=False, indent=1)
        return text[:MAX_SEARCH_RESULT_CHARS]
    except Exception as exc:  # noqa: BLE001 - reported to the model as a tool result
        log.warning("websearch failed: %s", exc)
        detail = str(exc) if exc.__class__.__name__ in ("ValidationError", "RuntimeError") else type(exc).__name__
        return f"Error: web search failed ({detail[:500]})"


def _run_knowledge_search(
    arguments: dict[str, Any],
    enabled: bool,
    *,
    knowledge_model: str | None,
    parent_model: str | None,
    settings: Settings,
    sandbox: KnowledgeSandbox | None,
    cancel: CancelToken | None,
) -> KnowledgeSearchResult | str:
    if not enabled:
        return "Error: search_knowledge is not enabled for this session."
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        return 'Error: invalid call of search_knowledge: parameter "query" must be a non-empty string.'
    try:
        return run_knowledge_search(
            query,
            knowledge_model=knowledge_model,
            parent_model=parent_model,
            settings=settings,
            sandbox=sandbox,
            cancel=cancel,
        )
    except Exception as exc:  # noqa: BLE001 - reported to the model as a tool result
        log.warning("search_knowledge failed: %s", exc)
        detail = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
        return f"Error: knowledge search failed ({detail[:500]})"
