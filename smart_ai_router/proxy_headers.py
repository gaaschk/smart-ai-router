"""Shared helpers for assembling the X-… routing/diagnostic headers.

Anything that wants to surface the router's decision (voice endpoints, future
batch endpoints, etc.) should call `build_routing_headers`.  The function is a
thin wrapper around the exact logic that used to live inline in api.proxy.  It
accepts simple primitives so callers don't need to import half the proxy
module and risk a cycle.
"""

from __future__ import annotations

from typing import List, Dict

from smart_ai_router.taxonomy import PromptProfile

__all__ = ["header_safe", "build_routing_headers"]


def header_safe(text: str, limit: int = 400) -> str:  # moved from api.proxy
    """Make *text* safe for HTTP header value (latin-1, single-line, max *limit*)."""
    collapsed = " ".join(text.split())
    return collapsed.encode("ascii", "replace").decode("ascii")[:limit]


def build_routing_headers(
    *,
    memory_mode: str,
    routed_model: str,
    domain: str,
    complexity: str,
    escalated: bool,
    classifier_used: str,
    user: str,
    profile: PromptProfile,
    output_limit: int,
    search_plugin_present: bool,
    dropped_params: List[str],
    cache_breakpoints: int,
    routing_decision_explanation: str,
    underqualified: bool,
    canary_used: bool,
    explored: bool = False,
) -> Dict[str, str]:
    """Return the dict of X-… headers matching previous proxy behaviour."""

    headers: Dict[str, str] = {
        "X-Smart-Router-Memory": memory_mode,
        "X-Routed-Model": routed_model,
        "X-Domain": domain,
        "X-Complexity": complexity,
        "X-Escalated": "true" if escalated else "false",
        "X-Classifier": classifier_used,
        "X-User": user or "",
        "X-Prompt-Profile": header_safe(profile.describe()),
        "X-Output-Limit": str(output_limit or 0),
        "X-Web-Search": "true" if search_plugin_present else "false",
        "X-Dropped-Params": ",".join(dropped_params),
        "X-Cache-Breakpoints": str(cache_breakpoints),
        "X-Routing-Why": header_safe(routing_decision_explanation),
        "X-Qualified": "false" if underqualified else "true",
    }
    if canary_used:
        headers["X-Canary"] = "true"
    if explored:
        headers["X-Explore"] = "true"
    return headers
