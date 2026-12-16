# Hermes cost comparison: smart-auto vs one strong model

Date: 2026-12-16 · Status: approved by the owner ("do it")

## Why

the owner's goal is traffic and reputation first, with model bills that pay for themselves. The pitch to people who host Hermes themselves is "the same assistant, for less money", with Smart AI Router as the reason. Nothing backs that claim yet. This test produces the number: **the same assistant, X% cheaper, finishing Y of Z tasks**, or shows where the router falls short.

## Goals

- Real Hermes runs on the mini, the same tasks through two setups:
  - **A: `smart-auto`**, the router picking each model.
  - **B: one strong fixed model** through the same router: `openrouter/~anthropic/claude-sonnet-latest` ($2 in / $10 out per 1M tokens in the catalog). Pinned by exact name, so it goes through the same plumbing and gets logged the same way.
- 10 tasks, 2 runs per task per setup (40 runs), each in a fresh session.
- Per task and in total: pass/fail, cost, model calls, time taken and the models used.
- A report in `docs/investigations/hermes-cost-2026-12/`, plus a short summary the owner can post.

## Non-goals

- No change to routing policy. If the router loses, that's a finding (the #153 gate still applies).
- No comparison with ClawRouter or Nous Portal yet.
- No proof of statistical significance: 2 runs only show whether results vary, nothing more.

## Anti-goals (failure even if it runs)

- Polluting the owner's own Hermes: its memory, sessions, Telegram bot or cron jobs.
- Spending more than **$10** in total.
- Committing anything private to this public repo, such as keys or captured personal text.
- Grading that favors one side, such as checks written after seeing results.

## Constraints and findings

- The #152 replay can't do this: its stand-in provider answers with recorded replies, so it never tests whether a model can do the task.
- Hermes runs one-shot with `hermes chat -Q -q … -m MODEL --max-turns N --run-budget S`.
- The router logs every request in `usage_log` (`key_prefix`, `routed_model`, tokens, `cached_tokens`, `cost_usd`, `status`). Exact model names are pinned (`exact_model` in `api/proxy.py`).
- API keys have request and token limits but **no dollar cap**, so the harness enforces $10 itself.
- the owner's Hermes uses `approvals.mode: manual`. Commands flagged as dangerous are refused in one-shot mode. The tasks avoid them, and both setups face the same rule.

## Approaches

1. **Live A/B on real tasks (chosen).** Run real Hermes runs through both setups and grade them against checks written in advance. It's the only option that measures task success and real cost.
2. **Reprice a week of real traffic.** Take Hermes's real `smart-auto` usage and price the same tokens at Sonnet's rates. It's cheap, but it assumes Sonnet would need the same turns and tokens, and it says nothing about success. It could serve as a side note.
3. **Offline replay (#152).** Rejected, because every model gets the same recorded answer.

## Design

- **Isolation:** a throwaway Hermes container from the same pinned image, with its own data folder (`~/Services/hermes-bench/` on the mini). It copies only `config.yaml` and uses a **new dedicated router key**, which the owner creates (`hermes-bench`). It has no Telegram and no webapp. Its usage is told apart by `key_prefix`.
- **Tasks:** 10, chosen to cover what Hermes is being trialled for, since the owner didn't name a mix (my call):
  1. Write a script and run it (automatic check: output matches).
  2. Fix a bug in a small Python project so its tests pass (automatic check: pytest).
  3. Analyse a provided CSV and answer with numbers (automatic check: values match).
  4. Turn a messy text file into clean JSON (automatic check: schema plus values).
  5. Edit several files in a workspace, such as renaming a function throughout (automatic check).
  6. Schedule a reminder (automatic check: Hermes's cron store holds the right job and time).
  7. Save a fact to memory and use it later in the same session (automatic check).
  8. Look something up on the web and summarize it with sources (rubric).
  9. Summarize a provided long document (rubric with required points).
  10. Draft a short email from notes (rubric).
- **Checks** are written and committed before the first paid run. Rubric tasks list the required points. I grade them, labelled as model-graded, and the owner spot-checks.
- **Harness:** a script in `scripts/bench_hermes/`, run on the mini, that:
  - copies a clean workspace for each run;
  - runs Hermes with a turn limit and a time limit;
  - runs the check;
  - adds up that run's `usage_log` rows for the bench key, matched by time window;
  - stops before the next run once the total spend would pass $10.
- **Order:** A and B runs alternate, so a provider having a bad hour hits both setups.
- **Results:** `results.json` plus a README with method, table, findings and limits. Estimated or missing costs are labelled.

## Left to the builder

- The exact task wording and fixtures. They must not contain anything private.
- How results are matched to usage rows: by time window, since Hermes doesn't tag requests.
- The turn limit (about 30) and time limit (about 10 minutes) for each run.
- A cheap trial run of 1 task per setup before the full run.
