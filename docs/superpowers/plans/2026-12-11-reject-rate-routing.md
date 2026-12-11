# Reject-Rate Routing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record when the user re-asks, keep a per-model reject rate per kind of request, use it as a qualification ceiling and price tiebreak, explore cheaper unproven models on non-high-stakes requests, and make "stakes" mean a decision rather than a topic.

**Architecture:** A new `smart_ai_router/rejects.py` owns turn tracking (which model answered the previous turn of a conversation), re-ask detection and request buckets. Outcomes persist in a new `turn_outcome` table. `router._select` stays pure: it receives reject counts and an `explore` flag from the caller (`api/proxy.py`), which owns all randomness and lane rules.

**Tech Stack:** Python 3.10+, FastAPI, SQLite (`sqlite_store.py`), pytest. Run tests with `uv run --extra dev pytest`; format with `uv run --extra quality ruff format`.

**Spec:** `docs/superpowers/specs/2026-12-11-reask-aware-routing-design.md`

## Global Constraints

- The metric is **reject rate**. Nothing may be named, logged or displayed as "success" or "accepted". Non-rejected turns are `moved_on`.
- Unknown outcomes (conversation ends) are never written.
- Only authenticated, non-anonymous traffic records outcomes (`request.state.is_anon` false and `user` non-empty).
- Every new tunable is a `SettingSpec` in `smart_ai_router/settings.py`, group `"Routing"`. No new env-only config.
- `rejects=None, explore=False` into `_select` must reproduce today's decisions exactly.
- Defaults: `max_reject_rate` 20 (%), `reject_min_outcomes` 20, `reject_window_days` 30, `explore_percent` 5, `explore_margin` 0.05, `reject_routing` true.
- Smoothed reject rate = `(rejects + 1) / (n + 10)`. It's used only for display and tiebreak; the ceiling uses the raw rate.
- `explore_min_outcomes` from the spec is merged into `reject_min_outcomes`: both mean "unproven below this many outcomes".

## Review Focus

1. **An agentic tool loop** sends many requests with identical user turns. Its rounds must never be recorded as re-asks, and the outcome must be attributed to the model that served the last round. Test in Task 5.
2. **A network retry of the same request** looks like a regenerate. It's accepted noise, but only when the last message is a user message (a tool-result tail is a loop round). Test in Task 5.
3. **Anonymous public-tier turns** must not write outcomes, even when they re-ask. Test in Task 7.
4. **Every qualified model over the ceiling.** The request must still route via the existing unqualified path, never a 422. Test in Task 6.
5. **The triage model omits `followup`** (older pinned model, or the keyword path). This is treated as "new", never as a re-ask. Test in Task 5.

---

## PR 1: stakes means a decision (commit to `fix/cap-classifier-input`, PR #177, while it's open; otherwise a new branch off `origin/main`)

### Task 1: Keyword fallback takes stakes from the primary field only

**Files:**
- Modify: `smart_ai_router/classifier.py` (`classify_profile`, the `stakes = ...` block)
- Test: `tests/test_classifier.py`

**Interfaces:** none new.

- [ ] **Step 1: Write the failing tests**

```python
def test_keyword_stakes_ignore_secondary_topic_fields():
    from smart_ai_router.classifier import classify_profile
    p = classify_profile(
        "Write the Python service for our loan servicing system: amortization "
        "schedules, escrow, and GDPR compliance logging for borrower records."
    )
    assert p.primary_field() == "software_engineering"
    assert p.stakes != "high"

def test_keyword_stakes_high_when_the_prompt_is_mainly_legal():
    from smart_ai_router.classifier import classify_profile
    p = classify_profile("Is my landlord allowed to keep my deposit under state law?")
    if p.primary_field() == "law_regulatory":
        assert p.stakes == "high"
```

- [ ] **Step 2:** Run `uv run --extra dev pytest -q tests/test_classifier.py -k stakes`. Expect the first test to FAIL (stakes == "high").
- [ ] **Step 3:** In `classify_profile`, compute stakes from `primary.field` alone: high if it's in `_HIGH_STAKES_FIELDS`, medium if in `_MEDIUM_STAKES_FIELDS`, else low. Secondary cue fields are still named. If the second test's guard is false because `classify()` doesn't make law primary for that prompt, adjust its wording until it does, and keep the assertion unconditional.
- [ ] **Step 4:** Run the full suite. Expect only the known `test_responses_sdk` failures, which also fail without these changes.
- [ ] **Step 5:** Commit: `fix: keyword stakes come from the primary field, not topic cues`.

### Task 2: LLM rubric judges the decision, not the topic

**Files:**
- Modify: `smart_ai_router/llm_classifier.py` (the `"stakes: high if ..."` rubric lines, ~L168)
- Test: `tests/test_llm_classifier.py` (or the existing rubric test file; `grep -l _system_prompt tests`)

- [ ] **Step 1: Write the failing test**

```python
def test_rubric_says_stakes_is_about_the_decision_not_the_topic():
    from smart_ai_router.llm_classifier import _system_prompt
    text = _system_prompt()
    assert "loan-servicing" in text
    assert "not the topic" in text
```

- [ ] **Step 2:** Run it. Expect FAIL.
- [ ] **Step 3:** Replace the stakes line with: *"stakes: high only if the user may act on the answer to their real harm — a medical, legal, financial or safety decision. Judge the decision, not the topic: writing code for a loan-servicing or medical-records system is professional work (medium), not a financial or medical decision. medium for professional work that will actually be used; low for casual or exploratory questions."*
- [ ] **Step 4:** Run the test and the suite. Then run `scripts/bakeoff_classifier.py` against the mini's Ollama through an SSH tunnel (see its docstring), before and after. Record both in the PR description. The count of missed high-stakes escalations on genuine legal/medical/financial prompts must not rise. If it does, stop and report.
- [ ] **Step 5:** Commit: `fix: classifier rubric rates stakes by the decision, not the topic`. Push, and update the PR #177 description.

---

## PR 2: reject-rate routing (new branch `feat/reject-rate-routing` off `origin/main` once #177 has merged; until then off `fix/cap-classifier-input`)

### Task 3: Settings

**Files:**
- Modify: `smart_ai_router/settings.py` (append to SPECS near `min_tool_health`)
- Test: `tests/test_settings.py`

**Interfaces — Produces:** settings keys `reject_routing` (bool, True), `max_reject_rate` (int, 20), `reject_min_outcomes` (int, 20), `reject_window_days` (int, 30), `explore_percent` (int, 5), `explore_margin` (float, 0.05). Env names: `SMART_ROUTER_` + upper key.

- [ ] **Step 1:** Test: each key reads its default via `_settings.get_*`, and `apply({"max_reject_rate": "x"})` raises `ValueError`.
- [ ] **Step 2:** Run it; expect FAIL (unknown key).
- [ ] **Step 3:** Add the six specs. The help text uses "reject rate" and explains: a re-ask is a reject, silence counts as neither, and 0 for `explore_percent` turns exploration off.
- [ ] **Step 4:** Run it; expect PASS.
- [ ] **Step 5:** Commit: `feat: settings for reject-rate routing`.

### Task 4: Store — outcomes table, counts, usage summary, `explored` column

**Files:**
- Modify: `smart_ai_router/store/sqlite_store.py` (`_migrate`, new methods, `usage_summary`), `smart_ai_router/store/base.py` (protocol), `smart_ai_router/facade.py` (delegates), `smart_ai_router/models.py` (`UsageRecord.explored: bool = False`)
- Test: `tests/test_turn_outcome_store.py` (new)

**Interfaces — Produces:**
- Table `turn_outcome(id INTEGER PK, ts TEXT, user TEXT, model TEXT, bucket TEXT, stakes TEXT, outcome TEXT, source TEXT)`, indexed on `(bucket, ts)`.
- `record_turn_outcome(*, user: str, model: str, bucket: str, stakes: str, outcome: str, source: str) -> None`. `outcome` must be in `{"reject", "moved_on"}`, otherwise `ValueError`.
- `reject_counts(bucket: str, since_ts: str) -> dict[str, tuple[int, int]]`: model → (rejects, n).
- `usage_log.explored INTEGER DEFAULT 0`, written from `UsageRecord.explored`.
- `usage_summary(...)["by_reject"]`: a list of `{"model", "bucket", "n", "rejects", "moved_on", "reject_rate", "smoothed_rate"}` within `since_ts`, ordered by `n` desc. It respects the `user` filter like the other aggregates.

- [ ] **Step 1:** Tests on a temp-file `SqliteStore(tmp_path / "t.db")`. Record 3 rejects + 7 moved_on for model A in bucket `b`, and 1 moved_on for model B. Assert `reject_counts("b", "")` == `{"A": (3, 10), "B": (0, 1)}`. Assert an older `since_ts` window excludes rows. Assert `by_reject` A row has `reject_rate == 0.3` and `smoothed_rate == 4/20`. Assert a usage row recorded with `explored=True` reads back with `explored` set.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement. The migration follows the existing `ALTER TABLE ... except OperationalError: pass` pattern.
- [ ] **Step 4:** Run; expect PASS. Run the full suite.
- [ ] **Step 5:** Commit: `feat: persist turn outcomes and reject counts`.

### Task 5: `rejects.py` — buckets, re-ask detection, turn tracker; triage `followup` field

**Files:**
- Create: `smart_ai_router/rejects.py`
- Modify: `smart_ai_router/taxonomy.py` (`PromptProfile.followup: str = field(default="new", compare=False)`; `normalize_profile` reads `followup` when it's in `FOLLOWUP_KEYS = ("new", "continue", "reask")`, else `"new"`), `smart_ai_router/llm_classifier.py` (`_RESPONSE_FORMAT` adds `followup` enum to `properties` and `required`; the rubric gets one line defining it)
- Test: `tests/test_rejects.py` (new)

**Interfaces — Produces:**
- `bucket_of(profile: PromptProfile) -> str`: `f"{profile.primary_field()}@{profile.domains[0].depth}"` (`"general_knowledge@surface"` when there are no domains).
- `is_correction(text: str) -> bool`: anchored, case-insensitive phrase list ("that's wrong", "that is wrong", "didn't work", "doesn't work", "still broken", "still not working", "try again", "not what i asked", "that's not right"). It matches only when the phrase starts the turn, so "why didn't work-stealing scale" doesn't.
- `class TurnTracker` (bounded LRU, 2048 entries, lock-guarded; key = `profile_cache._key(user, profile_cache._user_turns(messages))`):
  - `resolve(user: str, messages: list[dict], *, followup: str, cached: bool) -> tuple[PendingTurn, str, str] | None`: returns `(pending, outcome, source)` for the previous answered turn and removes it, or None. Rules, in order:
    1. Last message role ≠ `"user"` → None (a tool-loop round).
    2. An entry exists under the key of **all** user turns, and the newest user turn equals its stored `last_turn` → `("reject", "regenerate")`.
    3. An entry exists under the key of user turns minus the newest. Then: `followup == "reask"` → `("reject", "llm")`; else `is_correction(newest)` → `("reject", "keyword")`; else → `("moved_on", "cache" if cached else "llm")`.
    4. Otherwise None.
  - `observe(user: str, messages: list[dict], *, model: str, bucket: str, stakes: str) -> None`: stores `PendingTurn(model, bucket, stakes, last_turn=newest user turn)` under the key of all user turns, overwriting. A later tool round of the same turn therefore replaces the model.
- `@dataclass(frozen=True) class PendingTurn: model: str; bucket: str; stakes: str; last_turn: str`
- Module-level `tracker = TurnTracker()`.

- [ ] **Step 1:** Write tests:
  - `bucket_of` of a coding practitioner profile == `"software_engineering@practitioner"`.
  - **Tool loop:** `observe(u, [user:"build X"], model="A")`, then `observe(u, [user:"build X", assistant, tool], model="B")`; `resolve(u, [user:"build X", assistant, tool, ...], followup="new", cached=False)` returns None (tail isn't user); then `resolve(u, [user:"build X", assistant, user:"thanks, next do Y"], followup="new", cached=False)` returns pending.model == `"B"` and outcome `"moved_on"`.
  - **Regenerate:** `observe(u, [user:"q"])`; `resolve(u, [user:"q"], ...)` gives `("reject", "regenerate")`.
  - `followup="reask"` gives a reject with source `"llm"`; `"that's wrong, the date is off"` with `followup="new"` gives a keyword reject; `"why didn't work-stealing scale?"` with `followup="new"` gives `moved_on`.
  - No prior observe → None. `resolve` consumes the entry: a second identical call returns None.
  - `normalize_profile({... no "followup" ...}).followup == "new"`; `normalize_profile({..., "followup": "bogus"}).followup == "new"`; two profiles differing only in `followup` compare equal.
  - `_RESPONSE_FORMAT` schema lists `followup` in `required`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement. Rubric line: *"followup: reask if the request repeats, rephrases or corrects the user's previous request because the answer didn't serve them; continue if it only acknowledges or says go on; otherwise new."*
- [ ] **Step 4:** Run; expect PASS. Run the full suite (profile-cache tests must still pass with the new field).
- [ ] **Step 5:** Commit: `feat: track answered turns and detect re-asks`.

### Task 6: Router — ceiling, tiebreak, exploration

**Files:**
- Modify: `smart_ai_router/router.py` (`RouteDecision`, `_select`, `select`, `select_from`), `smart_ai_router/facade.py` (`select`, `select_from` pass-through)
- Test: `tests/test_reject_routing.py` (new)

**Interfaces:**
- Consumes: the settings from Task 3.
- Produces: `_select(..., rejects: dict[str, tuple[int, int]] | None = None, explore: bool = False)`, the same kwargs on `select`, `select_from`, `CapabilityRouter.select`, `CapabilityRouter.select_from`. `RouteDecision` gains `reject_excluded: int = 0` and `explored: bool = False`.

Behavior when `rejects is not None` and `reject_routing` is on:
- **Ceiling:** a model with `n >= reject_min_outcomes` and `rejects / n > max_reject_rate / 100` is removed from `qualified` (counted in `reject_excluded`). It stays in `eligible`, so the unqualified fallback can still pick it.
- **Tiebreak:** the bias-0 sort key becomes `(s.cost, _price(s), smoothed(s), -_margin(...), s.value)`. In `_rank_by_bias`, the smoothed rate goes into the tuple before `spec.value`.
- **Explore** (only when `explore` is true): among `eligible`, take models with `_margin >= -explore_margin`, `_price < _price(normal pick)`, and `n < reject_min_outcomes`. If any exist, return the cheapest as `explored=True, qualified=False`. Otherwise return the normal decision.
- `explain()` appends `"; {k} skipped as rejected too often (max {pct}%)"` when `reject_excluded`, `"; exploring an unproven cheaper model"` when explored, and `"; {model short name} {rate:.0%} reject (n={n})"` when the pick has data.

- [ ] **Step 1:** Write tests with 3 fake `ModelSpec`s (cheap C, mid M, pricey P) all clearing a `{"software_engineering": 0.68}` bar, plus a near-bar cheaper U at 0.65:
  - `rejects=None` picks C (unchanged).
  - C at (10, 20) → C excluded, M picked, `reject_excluded == 1`.
  - C at (10, 15) (under the minimum outcomes) → C picked.
  - All three over the ceiling → no exception, `qualified` False, a model is still returned.
  - Two equal-price models, smoothed 0.05 vs 0.30 → the 0.05 one wins.
  - `explore=True`, U unproven → U picked, `explored` true. With U at n=25 → normal pick. `explore=True, rejects=None` → U still explorable (n=0).
  - A free model (price 0) over the ceiling is excluded.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement. Settings are read inside `_select` the same way it already reads `min_tool_health`.
- [ ] **Step 4:** Run; expect PASS. Run the full suite, including `profile_audit` tests (they pass no rejects).
- [ ] **Step 5:** Commit: `feat: reject-rate ceiling, tiebreak and exploration in selection`.

### Task 7: Proxy wiring

**Files:**
- Modify: `smart_ai_router/api/proxy.py` (classification block ~L1225-1290, routing block ~L1480-1620, failover ~L1940, `_log_usage`), `smart_ai_router/proxy_headers.py` (`explored: bool = False` → `X-Explore: true`)
- Test: `tests/test_proxy_reject_routing.py` (new; follow the fixtures in `tests/test_proxy_routing_headers.py`)

**Interfaces — Consumes:** `rejects.tracker`, `rejects.bucket_of`, `cr.record_turn_outcome`, `cr.reject_counts`, the `select`/`select_from` kwargs from Task 6.

Wiring:
1. `tracks = bool(user) and not is_anon and not explicit_request`.
2. After classification, if `tracks`: `got = tracker.resolve(user, messages, followup=profile.followup, cached=classifier_used.endswith("+cache"))`. If it returns something, call `cr.record_turn_outcome(user=user, model=p.model, bucket=p.bucket, stakes=p.stakes, outcome=..., source=...)`.
3. If `reject_routing` is on and not `explicit_request`: `route_kw["rejects"] = cr.reject_counts(bucket_of(profile), since_ts=<now − reject_window_days>)`.
4. `explore = profile.stakes != "high" and not pool_pin and not canary_used and random.random() * 100 < explore_percent`. Pass it to the main `_pick_available(profile)` only (not to the shadow comparison or failover).
5. Failover (`nxt` ~L1940) always passes `explore=False`.
6. After the final routed model is known, if `tracks`: `tracker.observe(user, messages, model=routed_model, bucket=bucket_of(profile), stakes=profile.stakes)`.
7. `decision.explored` → log tag `[EXPLORE]`, the `X-Explore` header, and `UsageRecord.explored=True`.
8. An explored decision is `qualified=False` by construction, but it is **not** an escalation. Wherever the proxy derives `underqualified`/`escalated` from `decision.qualified` (~L1700), use `not decision.qualified and not decision.explored`. Otherwise the escalation note gets injected and `X-Qualified: false` is sent on every explored turn. Add to Step 1: an explored turn has no escalation note in the body and `X-Qualified: true`.

- [ ] **Step 1:** Write tests (TestClient with a stub store/upstream as the existing proxy tests do):
  - Two sequential requests from an authenticated user: the second's newest user turn is "that's wrong" → one `turn_outcome` row, outcome `reject`, model = the first request's routed model.
  - The same two requests as an anonymous user (`is_anon`) → zero rows.
  - A request carrying explicit model id → zero rows and no `rejects` passed.
  - With `explore_percent=100` and a near-bar cheaper unproven model in the catalog → response has `X-Explore: true` and the usage row has `explored=1`. With `explore_percent=100` and a high-stakes profile → no `X-Explore`.
  - On the vendor-pinned pool (`smart-openai`) with `explore_percent=100` → no exploration.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement as wired above.
- [ ] **Step 4:** Run; expect PASS. Run the full suite and `uv run --extra quality ruff format --check smart_ai_router scripts tests`.
- [ ] **Step 5:** Commit: `feat: record re-asks and route on reject rate in the proxy`.

### Task 8: Dashboard table

**Files:**
- Modify: `smart_ai_router/api/ui/index.html` (`renderUsage`, next to the by-classifier table ~L3396)
- Test: `tests/test_usage_api.py` (or the existing `/api/usage` test) asserting `by_reject` is in the payload.

- [ ] **Step 1:** Test: `GET /api/usage` (admin) contains a `by_reject` key that's a list. Expect FAIL if the API model drops unknown keys; otherwise it passes after Task 4. Either way, keep the test.
- [ ] **Step 2:** Render a "Reject rate by model" table with columns Model · Request type · Answered · Rejected · Reject rate · Smoothed. Show "—" when there are no rows. Add a one-line note under the heading: *"A reject is a re-ask. Turns with no follow-up aren't counted."*
- [ ] **Step 3:** Load the dashboard locally (`run` skill) and check the table renders with seeded rows and with none.
- [ ] **Step 4:** Commit: `feat: show reject rate by model and request type`. Push and open PR 2, linking the spec. Body ends with the attribution line.

---

## After merge (operator)

On the mini, after PR 2 merges and Pull & Restart:
1. Confirm the settings appear in the Settings UI with their defaults.
2. After a day, run `GET /api/usage` and confirm `turn_outcome` rows accumulate from authenticated traffic and that `X-Explore` turns appear at about 5% of non-high-stakes ones.
