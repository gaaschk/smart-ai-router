"""Summarize bump_cap_shadow trace events: what a candidate cap would have picked.

Turn the comparison on with the `shadow_max_requirement_bump` setting (such as
0.06). Every chat and Responses request then logs a `bump_cap_shadow` event in
its `[request_trace]` lines on the server's stderr. This reads those lines and
reports how often the candidate cap would have picked a different model, which
models it moves between, whether the new pick still qualifies, and a rough
prompt-side cost estimate from list prices and the router's token estimate.

The estimate counts prompt tokens only (completion size is unknown at routing
time), so use it to compare the two caps, not as a bill. The savings replay
(scripts/replay_routing_savings.py) prices whole requests from the usage log.

In the container the same lines are also in logs/router.log (and router.log.1
... after rotation) on the data folder, so they survive updates.

    python3 scripts/summarize_bump_shadow.py logs/server.err
    python3 scripts/summarize_bump_shadow.py ~/Services/smart-ai-router/data/logs/router.log*
    python3 scripts/summarize_bump_shadow.py logs/server.err --json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable

_PREFIX = "[request_trace] "


def events(lines: Iterable[str]) -> Iterable[dict]:
    for line in lines:
        at = line.find(_PREFIX)
        if at < 0:
            continue
        try:
            record = json.loads(line[at + len(_PREFIX) :])
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("event") == "bump_cap_shadow":
            yield record


def _prompt_cost(tokens, per_m) -> float | None:
    if per_m is None or not tokens:
        return None
    return tokens * float(per_m) / 1_000_000


def summarize(records: Iterable[dict]) -> dict:
    total = Counter()
    caps = set()
    pairs: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"requests": 0, "live_prompt_usd": 0.0, "candidate_prompt_usd": 0.0}
    )
    for r in records:
        total["requests"] += 1
        caps.add((r.get("live_cap"), r.get("candidate_cap")))
        if r.get("outcome") != "compared":
            total[r.get("outcome") or "unknown"] += 1
            continue
        if not r.get("changed"):
            continue
        total["changed"] += 1
        if r.get("actual_qualified") and not r.get("candidate_qualified"):
            total["newly_underqualified"] += 1
        pair = pairs[(r["actual_model"], r["candidate_model"])]
        pair["requests"] += 1
        live = _prompt_cost(r.get("est_tokens"), r.get("actual_input_per_m"))
        cand = _prompt_cost(r.get("est_tokens"), r.get("candidate_input_per_m"))
        if live is not None and cand is not None:
            pair["live_prompt_usd"] += live
            pair["candidate_prompt_usd"] += cand
    flips = sorted(
        (
            {
                "from": a,
                "to": b,
                "requests": v["requests"],
                "live_prompt_usd": round(v["live_prompt_usd"], 4),
                "candidate_prompt_usd": round(v["candidate_prompt_usd"], 4),
            }
            for (a, b), v in pairs.items()
        ),
        key=lambda f: f["requests"],
        reverse=True,
    )
    return {
        "caps": sorted(caps, key=str),
        "requests": total["requests"],
        "changed": total["changed"],
        "newly_underqualified": total["newly_underqualified"],
        "no_candidate": total["no_candidate"],
        "comparison_failed": total["comparison_failed"],
        "live_prompt_usd": round(sum(f["live_prompt_usd"] for f in flips), 4),
        "candidate_prompt_usd": round(sum(f["candidate_prompt_usd"] for f in flips), 4),
        "flips": flips,
    }


def _print(result: dict) -> None:
    for live, cand in result["caps"]:
        print(f"Live max_requirement_bump {live}, shadow candidate {cand}.")
    print(
        f"{result['requests']} requests compared; the candidate would have picked a "
        f"different model for {result['changed']}."
    )
    print(
        f"{result['newly_underqualified']} of those would have dropped below the bar "
        "(should be 0)."
    )
    print(
        f"Prompt-side list cost of the changed requests: "
        f"${result['live_prompt_usd']:.2f} live vs "
        f"${result['candidate_prompt_usd']:.2f} with the candidate."
    )
    for f in result["flips"][:15]:
        print(f"  {f['requests']:>5}  {f['from']}  ->  {f['to']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logs", nargs="*", help="log files; stdin when none")
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)
    if args.logs:
        records: list[dict] = []
        for path in args.logs:
            with open(path, encoding="utf-8", errors="replace") as fh:
                records.extend(events(fh))
    else:
        records = list(events(sys.stdin))
    result = summarize(records)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
