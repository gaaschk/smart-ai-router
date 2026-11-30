"""Read-only comparison for a known Operations workload, never an upstream call."""

import hashlib
import json
import math

from smart_ai_router.taxonomy import DomainNeed, PromptProfile

PROFILE = PromptProfile(domains=(DomainNeed("software_engineering", "practitioner"),))
# Fingerprints from agentic-dev-team-lab eb05609, with and without the shell tool.
# Any client contract change falls back to normal routing without a client update.
_SYSTEM = "779e75efd7141cf7f03b693dcb01f4641845ff39241a30c16e074914df1254eb"
_SCHEMAS = {
    "a1106bd83ff018a14050e0e629693dfb24de6bf34fad6a00c31e196c2765705c",
    "ac47d38131ed966df88b035bf94fabb4e26bccef1380733bd97545ef64810152",
}
_SITUATIONS = {"call_failed", "slow_success", "recovered", "stage_failed", "gave_up"}
_WEIGHTS = {"correct": 6, "on_time": 2, "latency": 1, "cost": 1}
_MAX_MODELS = 32


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def matches(body, *, authenticated, memory_off):
    """Recognize only the existing unpinned, nonstreaming strict Operations call."""
    if (
        not authenticated
        or not memory_off
        or body.get("model") != "smart-auto"
        or body.get("agent") is not False
        or body.get("stream") is not False
        or body.get("tools")
    ):
        return False
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) != 2:
        return False
    system, user = messages
    if not all(isinstance(message, dict) for message in messages):
        return False
    if (
        system.get("role") != "system"
        or user.get("role") != "user"
        or not isinstance(system.get("content"), str)
        or not isinstance(user.get("content"), str)
        or len(system["content"]) > 10_000
        or len(user["content"]) > 32_000
    ):
        return False
    if _digest(system["content"]) != _SYSTEM:
        return False
    schema = json.dumps(
        body.get("response_format"), sort_keys=True, separators=(",", ":")
    )
    if _digest(schema) not in _SCHEMAS:
        return False
    try:
        context = json.loads(user["content"])
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(context, dict)
        and isinstance(context.get("situation"), str)
        and context["situation"] in _SITUATIONS
        and isinstance(context.get("observations"), list)
        and isinstance(context.get("shell_enabled"), bool)
    )


def _number(value):
    return type(value) in (int, float) and 0 <= value <= 1e12 and math.isfinite(value)


def ranked_evidence(raw):
    """Return measured models in score order; never infer quality from HTTP 200."""
    config = json.loads(raw)
    if not isinstance(config, dict) or config.keys() - {"weights", "models"}:
        raise ValueError("expected weights and models objects")
    weights = config.get("weights", _WEIGHTS)
    rows = config.get("models", {})
    if (
        not isinstance(weights, dict)
        or weights.keys() != _WEIGHTS.keys()
        or not all(_number(w) and w <= 100 for w in weights.values())
        or not sum(weights.values())
        or not isinstance(rows, dict)
        or len(rows) > _MAX_MODELS
    ):
        raise ValueError("invalid scoring weights or too many evaluated models")
    scored = []
    for model, row in rows.items():
        if not isinstance(row, dict):
            raise ValueError("invalid model evaluation")
        n = row.get("samples")
        correct = row.get("correct")
        on_time = row.get("on_time")
        p95 = row.get("p95_seconds")
        cost = row.get("usd_per_correct_on_time")
        if (
            type(n) is not int
            or n < 1
            or not all(_number(v) for v in (correct, on_time, p95, cost))
            or correct > 1
            or on_time > 1
        ):
            raise ValueError("invalid model metrics")
        # Pilot floors apply before weights so speed/price cannot buy an exception.
        if n < 20 or correct < 0.85 or on_time < 0.90 or p95 > 30:
            continue
        score = (
            weights["correct"] * correct
            + weights["on_time"] * on_time
            + weights["latency"] * (1 - p95 / 30)
            + weights["cost"] / (1 + cost / 0.01)
        ) / sum(weights.values())
        scored.append((model, score))
    return sorted(scored, key=lambda pair: (-pair[1], pair[0]))
