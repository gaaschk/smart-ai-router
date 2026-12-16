"""Hermes cost comparison harness: smart-auto vs one pinned strong model.

Runs each task in a throwaway Hermes container on the mini, checks the result,
and totals the router's usage_log rows for the bench key over the run's window.
See docs/superpowers/specs/2026-12-16-hermes-cost-comparison-design.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import sqlite3


@dataclass
class RunUsage:
    calls: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0
    models: dict[str, int] = field(default_factory=dict)


def run_usage(
    db_path: Path, key_prefix: str, start: datetime, end: datetime
) -> RunUsage:
    """Usage for one key between start and end (inclusive), read-only."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT ts, routed_model, prompt_tokens, completion_tokens,"
            " COALESCE(cached_tokens, 0), cost_usd, status FROM usage_log WHERE key_prefix = ?",
            (key_prefix,),
        ).fetchall()
    finally:
        con.close()
    u = RunUsage()
    for ts, model, prompt, completion, cached, cost, status in rows:
        # Parsed, not compared as text: the router's ISO strings omit zero microseconds.
        if not start <= datetime.fromisoformat(ts) <= end:
            continue
        u.calls += 1
        u.errors += status != 200
        u.prompt_tokens += prompt or 0
        u.completion_tokens += completion or 0
        u.cached_tokens += cached or 0
        u.cost_usd += cost or 0.0
        if model:
            u.models[model] = u.models.get(model, 0) + 1
    return u


def next_run_allowed(spent: float, cap: float, est_next: float) -> bool:
    return spent + est_next <= cap


def estimate_next(costs_so_far: list[float], default: float = 0.50) -> float:
    return max(costs_so_far, default=default)
