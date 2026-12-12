"""Price a candidate max_requirement_bump against real traffic, read-only.

Replays every logged auto-routed request from the last N days through the real
selection function twice: once with the deployment's live max_requirement_bump
and once with a candidate cap (default 0.06). Requests whose pick moves are
re-priced at the new model's list price with the same token counts, and the
difference is the estimated saving.

Only requests whose live-cap replay reproduces the model actually logged are
counted. Anything else (a pinned model, a key scope, a failover retry, a model
that has since left the catalog, reject routing or exploration) is reported as
"not reproduced" and left out, so the estimate never rests on a replay that
already disagrees with what happened.

Nothing is written: the database is opened with SQLite's read-only URI mode,
migrations are skipped, and no provider is called.

    python3 -m scripts.replay_routing_savings --days 30 --bump 0.06
    python3 -m scripts.replay_routing_savings --db ~/.smart_ai_router.db --json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smart_ai_router import router as _router  # noqa: E402
from smart_ai_router import settings  # noqa: E402
from smart_ai_router.pricing import cost_for  # noqa: E402
from smart_ai_router.store.sqlite_store import SqliteStore  # noqa: E402
from smart_ai_router import taxonomy as _taxonomy  # noqa: E402


def open_read_only(path: str) -> SqliteStore:
    """A SqliteStore over a read-only connection, skipping __init__'s migrations."""
    resolved = Path(path).expanduser().resolve()
    conn = sqlite3.connect(
        f"file:{resolved}?mode=ro", uri=True, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    store = SqliteStore.__new__(SqliteStore)
    store._path = resolved
    store._conn = conn
    store._lock = threading.Lock()
    store._performance_cache = None
    return store


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(usage_log)")}


def _billable_prompt(prompt_tokens: int, cached_tokens: int) -> int:
    # Same rule as api/proxy.py: cache reads cost 10% of the input rate.
    if cached_tokens <= 0:
        return prompt_tokens
    return max(0, prompt_tokens - cached_tokens) + int(cached_tokens * 0.1)


def replay(store: SqliteStore, days: int, bump: float = 0.06) -> dict:
    conn = store._conn
    cols = _columns(conn)
    cached_col = "cached_tokens" if "cached_tokens" in cols else "0"
    tools_col = "tools_offered" if "tools_offered" in cols else "0"
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = conn.execute(
        f"""SELECT routed_model, profile_json, prompt_tokens, completion_tokens,
                   cost_usd, {tools_col} AS tools_offered, {cached_col} AS cached_tokens
            FROM usage_log
            WHERE ts >= ? AND kind = 'proxy' AND status BETWEEN 200 AND 299
              AND profile_json != ''""",
        (since,),
    ).fetchall()

    models = store.all_models()
    by_value = {m.value: m for m in models}
    weighted = settings.get_bool("weighted_model_routing")
    live_cap = _taxonomy.max_bump_setting()
    performance = store.performance_summaries() if weighted else None

    totals = defaultdict(float)
    flips: dict[tuple[str, str], dict] = {}
    for row in rows:
        totals["requests"] += 1
        totals["logged_cost"] += row["cost_usd"] or 0.0
        try:
            profile = _taxonomy.normalize_profile(json.loads(row["profile_json"]))
        except (TypeError, ValueError):
            profile = None
        if profile is None:
            totals["unparsed"] += 1
            continue
        kw = dict(
            described_as=profile.describe(),
            needs_tools=bool(row["tools_offered"]),
            needs_agentic=bool(row["tools_offered"]) or "agentic" in profile.demands,
            est_tokens=int(row["prompt_tokens"] or 0),
            min_output=_router._output_floor(profile),
            performance=performance,
        )
        try:
            before = _router._select(
                models,
                requirements=profile.requirements(max_bump=live_cap),
                **kw,
            )
            after = _router._select(
                models, requirements=profile.requirements(max_bump=bump), **kw
            )
        except RuntimeError:
            totals["no_eligible"] += 1
            continue
        if before.model != row["routed_model"]:
            totals["not_reproduced"] += 1
            totals["not_reproduced_cost"] += row["cost_usd"] or 0.0
            continue
        totals["reproduced"] += 1
        totals["reproduced_cost"] += row["cost_usd"] or 0.0
        if after.model == before.model:
            continue
        spec = by_value.get(after.model)
        new_cost = (
            cost_for(
                spec,
                _billable_prompt(
                    int(row["prompt_tokens"] or 0), int(row["cached_tokens"] or 0)
                ),
                int(row["completion_tokens"] or 0),
            )
            if spec
            else None
        )
        flip = flips.setdefault(
            (before.model, after.model),
            {
                "from": before.model,
                "to": after.model,
                "requests": 0,
                "logged_cost": 0.0,
                "estimated_cost": 0.0,
                "unpriced": 0,
                "to_qualified": after.qualified,
            },
        )
        flip["requests"] += 1
        flip["logged_cost"] += row["cost_usd"] or 0.0
        if new_cost is None:
            flip["unpriced"] += 1
            flip["estimated_cost"] += row["cost_usd"] or 0.0  # assume no saving
        else:
            flip["estimated_cost"] += new_cost
        totals["moved"] += 1

    saving = sum(f["logged_cost"] - f["estimated_cost"] for f in flips.values())
    return {
        "days": days,
        "live_cap": live_cap,
        "candidate_cap": bump,
        "weighted_model_routing": weighted,
        "requests": int(totals["requests"]),
        "logged_cost_usd": round(totals["logged_cost"], 2),
        "reproduced": int(totals["reproduced"]),
        "reproduced_cost_usd": round(totals["reproduced_cost"], 2),
        "not_reproduced": int(totals["not_reproduced"]),
        "not_reproduced_cost_usd": round(totals["not_reproduced_cost"], 2),
        "no_eligible": int(totals["no_eligible"]),
        "unparsed": int(totals["unparsed"]),
        "moved": int(totals["moved"]),
        "estimated_saving_usd": round(saving, 2),
        "flips": sorted(
            (
                {
                    **f,
                    "logged_cost": round(f["logged_cost"], 2),
                    "estimated_cost": round(f["estimated_cost"], 2),
                }
                for f in flips.values()
            ),
            key=lambda f: f["logged_cost"] - f["estimated_cost"],
            reverse=True,
        ),
    }


def _print(result: dict) -> None:
    print(
        f"Last {result['days']} days: {result['requests']} auto-routed requests, "
        f"${result['logged_cost_usd']:.2f} logged "
        f"(weighted routing {'on' if result['weighted_model_routing'] else 'off'}). "
        f"Comparing max_requirement_bump {result['live_cap']} (live) with "
        f"{result['candidate_cap']}."
    )
    print(
        f"Replay reproduced {result['reproduced']} of them "
        f"(${result['reproduced_cost_usd']:.2f}); {result['not_reproduced']} "
        f"(${result['not_reproduced_cost_usd']:.2f}) were pinned, scoped, retried or "
        "routed on a catalog that has since changed, and are left out."
    )
    print(
        f"{result['moved']} would route differently. Estimated saving: "
        f"${result['estimated_saving_usd']:.2f}."
    )
    for f in result["flips"][:15]:
        note = "" if f["to_qualified"] else " (new pick under the bar)"
        unpriced = f", {f['unpriced']} unpriced" if f["unpriced"] else ""
        print(
            f"  {f['requests']:>5}  {f['from']}  ->  {f['to']}  "
            f"${f['logged_cost']:.2f} -> ${f['estimated_cost']:.2f}{unpriced}{note}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="~/.smart_ai_router.db")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument(
        "--bump", type=float, default=0.06, help="candidate max_requirement_bump"
    )
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)
    store = open_read_only(args.db)
    # Route with the deployment's own saved settings (denylists, weighted mode,
    # bias), exactly as the live proxy would.
    settings.bind_store(store)
    try:
        result = replay(store, args.days, args.bump)
    finally:
        settings.bind_store(None)
        store._conn.close()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
