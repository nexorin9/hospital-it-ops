"""P1 multi-tool collaborative identification tool set.

Each tool implements the :class:`BaseTool` contract and returns a
``(result, metadata)`` tuple. ``get_tools`` is the single factory used by
``cli.py`` and (later) the dashboard / ``main.py`` ``initialize_agent()``
hook; it is the SSOT of "which tools are currently enabled for a given
run". The subset names map 1:1 to ``config/tools.yaml#subsets``.

This module is *the* import path that ``itops.ticket.cli.cmd_ingest``
consumes; tests use :func:`get_tools` with an explicit subset to keep
the surface deterministic.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable

import yaml

from itops.ticket.tools.base import BaseTool, ToolMetadata
from itops.ticket.tools.dedupe import Dedupe
from itops.ticket.tools.nlu import NluClassifier
from itops.ticket.tools.ocr import OcrTool
from itops.ticket.tools.priority import PriorityScorer
from itops.ticket.tools.vendor_infer import VendorInfer

# ---------------------------------------------------------------------------
# Tool registry — single source of truth for "which classes exist for which
# short name". Mirrors config/tools.yaml#tools.optional / defaults.
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, type[BaseTool]] = {
    "nlu": NluClassifier,
    "ocr": OcrTool,
    "vendor_infer": VendorInfer,
    "priority": PriorityScorer,
    "dedupe": Dedupe,
}


def available_tool_names() -> tuple[str, ...]:
    """Return the canonical short names of all registered tools."""

    return tuple(_REGISTRY.keys())


def _load_yaml_subset(name: str) -> list[str]:
    """Load a subset's tool list from ``config/tools.yaml``.

    Returns an empty list if the file is missing or the subset is not
    declared — both are non-fatal so unit tests can run without a config.
    """

    try:
        config_path = Path(__file__).resolve().parents[3] / "config" / "tools.yaml"
        if not config_path.exists():
            return []
        with open(config_path, "r", encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
        subsets = doc.get("subsets") or {}
        sub = subsets.get(name) or {}
        tools = sub.get("tools") or []
        if not isinstance(tools, list):
            return []
        return [str(t) for t in tools]
    except (OSError, yaml.YAMLError):
        return []


def get_tools(
    subsets: str | Iterable[str] | None = None,
    *,
    gateway: Any | None = None,
    repo: Any | None = None,
) -> list[BaseTool]:
    """Build the list of enabled tool instances for the given subset(s).

    Parameters
    ----------
    subsets:
        Either a single subset name (``"draft_mode"``, ``"full"``,
        ``"minimal"`` — see ``config/tools.yaml#subsets``), an iterable
        of names, or ``None`` to auto-pick. Auto-pick rules:

        * ``ITOOLS_DRAFT_MODE=1`` env var → ``draft_mode``
        * otherwise → ``full`` if the model is reachable, else ``draft_mode``
    gateway:
        Optional :class:`itops.common.model.ModelGateway` for LLM-backed
        tools. ``None`` (default) constructs a fresh gateway from env.
    repo:
        Optional :class:`itops.ticket.store.TicketRepository` for the
        ``dedupe`` tool. ``None`` (default) constructs a fresh one.

    Returns
    -------
    list[BaseTool]
        Concrete tool instances in canonical order: ``nlu``, ``ocr``,
        ``vendor_infer``, ``priority``, ``dedupe`` (the registry order).
        Unknown tool names are silently skipped — they may be registered
        by future tasks.
    """

    if subsets is None:
        if os.environ.get("ITOOLS_DRAFT_MODE") == "1":
            subset_names: list[str] = ["draft_mode"]
        else:
            # Heuristic: if MODEL_API_KEY is set AND not the placeholder,
            # assume the model is reachable; default to ``draft_mode``
            # otherwise. The actual LLM call still goes through the
            # gateway's normal failure handling.
            api_key = os.environ.get("MODEL_API_KEY") or ""
            if api_key and api_key != "sk-no-key":
                subset_names = ["full"]
            else:
                subset_names = ["draft_mode"]
    elif isinstance(subsets, str):
        subset_names = [subsets]
    else:
        subset_names = [str(s) for s in subsets]

    # Union of all subset tool lists.
    tool_names: list[str] = []
    seen: set[str] = set()
    for name in subset_names:
        for tool_name in _load_yaml_subset(name):
            if tool_name in seen:
                continue
            seen.add(tool_name)
            tool_names.append(tool_name)

    # Allow direct override via env: ``ITOOLS_SUBSET=dedupe,vendor_infer``.
    override = os.environ.get("ITOOLS_SUBSET")
    if override:
        tool_names = [t.strip() for t in override.split(",") if t.strip()]
        seen = set(tool_names)

    out: list[BaseTool] = []
    for name in _REGISTRY.keys():  # canonical order
        if name in seen:
            cls = _REGISTRY[name]
            if name in ("nlu", "vendor_infer", "priority"):
                # nlu needs ``repo`` to write model_calls rows on schema_failed
                # (vendor_infer/priority don't audit to model_calls today).
                if name == "nlu" and repo is not None:
                    out.append(cls(gateway=gateway, repo=repo))
                else:
                    out.append(cls(gateway=gateway))
            elif name == "dedupe":
                out.append(cls(repo=repo))
            else:
                out.append(cls())
    return out


__all__ = [
    "available_tool_names",
    "get_tools",
    "BaseTool",
    "ToolMetadata",
]
