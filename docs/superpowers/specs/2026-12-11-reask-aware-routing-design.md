# Re-ask-aware routing (reject rate)

Status: draft for approval · 2026-12-11

## Intent

Routing today picks the cheapest model that clears a fixed per-field bar. The bar
is built from static scores (benchmarks + the profiler). Nothing measures whether a
cheaper model's answers were actually good enough, so the router can't learn that
a cheaper model is fine for a kind of request, or that a qualifying one keeps
failing.

Kevin's definition of a good answer: **he didn't have to re-ask.** The goal is to
pick the cheapest model whose **reject rate** (how often the user re-asks) is
acceptable for that kind of request, and
to let cheaper models earn traffic by evidence.

## Goals

- Record, for each answered turn, whether the next user turn in that conversation
  was a re-ask, a move-on, or unknown.
- Track each model's **reject rate** per kind of request as its own metric, use
  it as a qualification ceiling, and break price ties with it.
- On requests that aren't high-stakes, send a small share of traffic to cheaper models
  just under the bar, so they can earn a track record.
- Fix "stakes" so it means *the user may act on the answer to their real harm*
  (a legal, medical or financial **decision**), not *the prompt mentions a
  legal/medical/financial topic*. Building a loan-servicing system is a coding task.

## Non-goals

- No grading model (LLM judge) and no thumbs-up/down UI. These can be added later
  as extra outcome sources.
- No full multi-armed bandit (option B). At ~365 requests/day, per-bucket evidence
  is too sparse for one; revisit once this has run.
- No change to the hard filters (tools, vision, context, denylist, scope,
  tool-health and speed floors).

## Anti-goals (failure even if it "works")

- An unproven model answering a high-stakes request.
- Exploration that's invisible: every explored turn must say so in the log and the
  response headers.
- A one-way trap where a penalized model can never recover. Outcomes must expire.
- Re-ask detection that counts agentic tool-loop rounds as re-asks.

## Constraints

- Traffic: ~365 proxy requests/day on the mini (14-day window to 2026-12-11).
  Buckets must be coarse enough for evidence to accumulate.
- Classification runs in front of every request. Re-ask detection must add no
  extra model call.
- New tunables are UI-managed settings (the `settings.py` SPECS registry), not env
  vars.
- `router._select` stays a pure function of (models, requirements, …). The
  re-ask data is passed in, not read from the store inside it, so `profile_audit`
  replays keep working.

## Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| A | Keep bar + filters; reject-rate ceiling + tiebreak on real price; non-high-stakes exploration lane just under the bar | Smallest change, decisions stay explainable, learns slower than B | **Chosen** |
| B | Bandit (Thompson sampling) replacing the bar for low-stakes | Most adaptive, but weeks of exploration at this traffic, opaque decisions, large rewrite | Rejected for now |
| C | Nightly job nudges stored field scores by re-ask rate | Hot path untouched, but a model under the bar never gets traffic, so it can never prove itself | Rejected |

## Design

### 1. Stakes means a decision, not a topic

**Keyword fallback (`classifier.classify_profile`).** Derive `stakes` from the
**primary** field only. Cue-detected secondary fields still get named at
practitioner (they carry the subject knowledge, e.g. what escrow is), but no
longer raise stakes. A coding prompt that mentions "compliance" is low/medium. A
prompt whose primary field is law or medicine stays high.

Evidence: over 14 days the keyword path marked **577** coding-primary prompts high
stakes; local LLM triage marked **0**.

**LLM rubric (`llm_classifier` system prompt).** Reword the stakes line to judge
the decision the user will act on, not the topic, and add the counter-example:
"writing code for a loan-servicing or medical-records system is professional
work (medium), not a financial or medical decision." Re-run the classifier
bakeoff script against the existing corpus before and after. Missed high-stakes
escalations on genuine legal/medical/financial questions must not increase.

### 2. Outcome capture: did the next turn re-ask?

**The unit.** An *answered turn* is the last model response before the next
*user* turn. In an agentic loop the client sends many requests with the same user
turns and growing tool results. Those are rounds of one turn, not re-asks. The
outcome attaches to the model that served the **final round** (the request whose
reply had no further tool call, or the last one seen before the next user turn).

**Linking.** Reuse `profile_cache`'s conversation key: a hash of user identity +
user turns. When request N+1 arrives, the key of its user turns minus the newest
one finds the turn record that request N stored. Store per record: routed model,
bucket (below), stakes, timestamp, and the newest user turn's text hash.

**Classification of the next user turn** (re-ask / moved-on):

1. *Regenerate:* the newest user turn is identical to the previous turn's newest
   user turn, and the last message is a user message, not a tool result. → re-ask.
2. *LLM triage label:* add one enum field to the triage JSON schema,
   `followup: "new" | "continue" | "reask"`, defined as "the user is repeating,
   rephrasing, or correcting the previous request because the answer didn't serve
   them." It rides on the call triage already makes, at zero extra calls.
   `_classify_text` already labels earlier user turns, so the model can see the
   previous request.
3. *Keyword fallback:* a short correction-phrase list ("that's wrong", "didn't
   work", "still broken", "try again", "not what I asked"). Used only when triage
   didn't run.
4. Conversation ends / no next turn within the outcome window → **unknown**,
   recorded as neither.

`continue`/cached follow-ups (`llm+cache`) count as moved-on. They skip triage,
which is fine: a bare continuation is by definition not a re-ask.

**Storage.** A new `turn_outcome` table (append-only): `ts, user, model,
bucket, stakes, outcome ('reask'|'moved_on'), source
('regenerate'|'llm'|'keyword')`. Unknowns aren't written. Persisted (not
process-local like the profile cache) so evidence survives restarts. The pending
"last turn per conversation" map *can* be process-local and bounded (LRU, like
`profile_cache`). Losing it on restart drops one outcome per live conversation.

### 3. Buckets

`bucket = primary_field @ depth` from the routing profile (16 × 4 = 64 at most;
in practice a handful dominate). Tools/no-tools is deliberately *not* split out,
because tool-loop failures are already caught by `observed_tool_health`.

### 4. Reject rate: a separate metric, not a price adjustment

**Reject rate** = the share of a model's answered turns, in a bucket, that the
user re-asked (§2). Unknown outcomes are excluded from both numerator and
denominator. It is kept as its own metric, next to price, never folded into it.
(An earlier draft inflated price by `1/(1 − p)`. That couldn't demote a free model,
since 0 × anything is 0, and it hid the two numbers inside one.)

Computed per model per bucket over outcomes within `reject_window_days` (default
30, same expiry idea as `tps_staleness_days`). For display and tiebreaks it's
smoothed as `(rejects + 1) / (n + 10)`, so a model with no data reads ~10%.

**Ranking** in `router._select`:

1. **Ceiling (a qualification bar).** A model with at least `reject_min_outcomes`
   (default 20) outcomes in this bucket and a raw reject rate above
   `max_reject_rate` (setting, default 20%) is **not qualified** for this bucket,
   just as if it missed a field bar. It applies to free and paid models alike.
   Below 20 outcomes a model is *unproven* and exempt, the same "unmeasured means
   admitted" rule as `observed_tps` and `observed_tool_health`. It stays eligible
   for other buckets, and it recovers as old outcomes expire.
2. **Cheapest wins** among qualified models, on real price, with the existing sort
   unchanged (tier, then blended price, and `_rank_by_bias` when bias > 0).
3. **Tiebreak:** where the existing sort ends in `-_margin(...)`, insert the
   smoothed reject rate ahead of it, so of two equal-priced models the one
   rejected less often wins.

If the ceiling disqualifies every model, the existing "nothing qualified → closest
model" path applies unchanged, ranking on field margin. Reject rate isn't used
there; the decision is already marked unqualified.

Reject stats go into `_select` as `rejects: dict[str, tuple[int, int]] | None`
(model → (rejects, n) for this request's bucket), computed by the caller from
the store. `None` means today's behavior exactly, which keeps `profile_audit`
replays pure.

`RouteDecision` gains `reject_excluded: int`, counted and explained like
`agentic_excluded`: e.g. `"; 2 skipped as rejected too often on
software_engineering@practitioner (max 20%)"`. When the pick has data, explain()
appends its rate: `"luna 12% reject (n=41)"`.

### 5. Exploration lane (anything not high-stakes)

Applies when the routing profile's stakes is **not `high`** (low or medium), after
§1's fix. That matches Kevin's decision: coding work on financial or medical
systems is eligible, while actual legal, medical or financial decisions are not.
(Literal `== "low"` would exclude nearly all coding traffic, which §1 rates medium.)

With probability `explore_percent` (setting, default 5), consider *near-bar*
candidates: eligible models that miss the bar by at most `explore_margin`
(setting, default 0.05) on every required field, are cheaper than the normal pick,
and have fewer than `explore_min_outcomes` (default 20) outcomes in this bucket.
Pick the cheapest such model. If none exists, route normally.

Explored turns are tagged like the canary: `X-Explore: true`, `[EXPLORE]` in the
log line, and an `explored` column on `usage_log`, so their re-ask rate can be
compared against normal turns' reject rate. Failover after a provider error goes back to the
normal ranking (never to another exploratory model).

Settings `explore_percent = 0` turns the lane off. `reject_routing` (bool, default
on) turns off §4 entirely (no ceiling, no tiebreak).

### 5a. Which lanes

- **Open pool (`smart-auto`)**: §4 and §5. This is where the Dec 2026 spend was.
- **Orchestrator lane**: §4 and §5. If the canary took the turn, don't also explore.
- **Vendor-pinned pools (`smart-<vendor>`)**: §4 only. The user picked the vendor,
  so ranking within it is fine, but no exploration.
- **Explicit model IDs**: untouched; no routing happens.

### 5b. Whose outcomes count

Authenticated users only (admin and per-user keys). Anonymous public-tier turns are
excluded: they tend to abandon rather than re-ask, which would read as "unknown"
and flatter the models they use. Rates are pooled across authenticated users.

### 5c. Triage judges re-asks from user turns only

`_classify_text` deliberately never includes assistant replies, and that stays.
So the `followup` label is a noisier signal: it sees a rephrase, not the failed
answer. Regenerate detection and the correction phrases carry the
high-confidence cases. The stats are read as trends, not per-turn truth.

### 6. Visibility

Add a per-model, per-bucket table to `/api/usage` (and the dashboard): turns,
rejects, moved-on, reject rate (raw and smoothed), price, and an explored-vs-normal
split, so "half the price and rejected about as often" is readable at a glance. Without it
there's no way to tell whether this is working.

## Decided by Kevin

- The signal is a re-ask (rejection), not code-ran and not a grader's opinion.
- Exploration only on requests that aren't high-stakes; never legal/medical/financial
  *decisions*.
- Stakes = acting on the answer to real harm, not the prompt's topic.
- Approach A.
- Reject rate is its own metric with a ceiling (default 20%), not a price adjustment.
  Named *reject* rate on purpose: only a rejection is observed. A turn with no
  re-ask isn't evidence of acceptance, since the user may have ignored it or given
  up, so nothing in this design may be described or displayed as "success".

## My calls (correct any)

- Exploration gate = stakes not high; lanes per §5a; authenticated outcomes only (§5b);
  triage keeps user-turns-only input (§5c).
- Defaults: explore 5%, margin 0.05, 30-day window, 20 outcomes
  before a model stops being "unproven".
- Bucket = primary field × depth; tools not split.
- Ceiling applies after 20 outcomes per bucket; smoothed rate only for display and
  tiebreak.
- Unknown outcomes are dropped, not counted as success.
- Ships as two PRs: (1) stakes fixes, small and independently valuable;
  (2) outcomes + ranking + exploration + visibility.

## Left to the builder

- Exact correction-phrase list for the keyword path.
- Schema migration details for `turn_outcome` and `usage_log.explored`.
- How the triage `followup` field degrades for older pinned triage models that
  ignore it (treat missing as "new").
