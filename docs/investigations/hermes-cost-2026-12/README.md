# Hermes on smart-auto vs one strong model: cost and task success (2026-12-16)

The same Hermes agent ran the same 10 tasks twice through two setups, each in a fresh session:

- **A, `smart-auto`:** the router picks the model for each call.
- **B, Claude Sonnet, pinned** (`openrouter/~anthropic/claude-sonnet-latest`, $2 in / $10 out per 1M tokens): through the same router, so both setups are routed and logged the same way.

**Result: smart-auto passed 19 of 20 runs and Sonnet 18 of 20, effectively a tie, since the 3 writing tasks were graded by a model. smart-auto cost $0.021 in total, against $2.27 for Sonnet, about 108 times less, but took 1.7 times as long.** The 108× figure compares smart-auto with Sonnet as it ran here, with almost no prompt caching. A Sonnet setup with full caching would narrow it, to roughly 40×, an estimate (see Limits).

Design: `docs/superpowers/specs/2026-12-16-hermes-cost-comparison-design.md` · Harness: `scripts/bench_hermes.py`, `scripts/bench_hermes_tasks.py` · Data: `results.json`

## Setup

| Item | Value |
|---|---|
| Agent | Hermes, image `nousresearch/hermes-agent@sha256:d4d5a7cc…2bd7b`, one-shot (`hermes chat -Q --max-turns 30 --run-budget 600`) |
| Config | A copy of the trial Hermes's `config.yaml` (provider `custom`, the router's `/v1`, `approvals.mode: manual`), with the web app and plugins off |
| Isolation | Each run used a throwaway container and a fresh copy of the data folder, with the task folder inside it (`/opt/data/workspace`). The trial Hermes's memory and cron were unchanged afterwards (checksum / listing) |
| Router | Smart AI Router on the Mac mini, dedicated key `hermes-bench`. Cost is the router's own `usage_log.cost_usd` |
| Runs | 10 tasks × 2 setups × 2 runs = 40, alternating A and B. The first `script_run` pair is the trial run. An earlier trial with a broken workspace path was discarded (see Method) |
| Cap | $10, enforced by the harness. Spent: $2.29 on these 40 runs, $2.41 on the key including the discarded trial |

## Results

| Task | Check | A passes | A cost | A paid calls | A time | B passes | B cost | B paid calls | B time |
|---|---|---|---|---|---|---|---|---|---|
| script_run | auto | 2/2 | $0.0074 | 23 | 182 s | 2/2 | $0.2356 | 6 | 89 s |
| fix_tests | auto | 2/2 | $0.0022 | 31 | 248 s | 2/2 | $0.3364 | 8 | 111 s |
| csv_stats | auto | 2/2 | $0.0016 | 20 | 189 s | 2/2 | $0.4233 | 10 | 122 s |
| text_to_json | auto | 2/2 | $0.0005 | 6 | 93 s | 2/2 | $0.2441 | 6 | 89 s |
| multi_file_rename | auto | 2/2 | $0.0043 | 19 | 193 s | 2/2 | $0.2379 | 6 | 86 s |
| reminder | auto | 2/2 | $0.0006 | 7 | 96 s | 2/2 | $0.1498 | 6 | 84 s |
| memory_recall | auto | 2/2 | $0.0003 | 5 | 73 s | 2/2 | $0.1543 | 4 | 74 s |
| web_lookup | rubric | 2/2 | $0.0002 | 3 | 67 s | 2/2 | $0.0747 | 2 | 62 s |
| long_summary | rubric | 2/2 | $0.0032 | 40 | 319 s | 0/2 | $0.2600 | 6 | 94 s |
| email_draft | rubric | 1/2 | $0.0006 | 6 | 87 s | 2/2 | $0.1491 | 8 | 109 s |
| **Total** | | **19/20** | **$0.0210** | **160** | **1,547 s** | **18/20** | **$2.2651** | **62** | **921 s** |

Costs and times are summed over each task's 2 runs. "Paid calls" excludes the router's local classifier (`ollama/qwen3:4b-instruct`), which made one free call per paid call in both setups. No request failed: 0 non-200 rows out of 444.

**Models smart-auto used:** `qwen/qwen3.7-flash` for 131 calls and `openai/gpt-oss-20b` for 29.

**Tokens:** A sent 2.14M prompt tokens, 73% of them cached, and received 32k. B sent 1.23M prompt tokens, 8% cached, and received 13k.

**Cross-check:** the per-run totals ($2.1592 over 402 calls, after the trial pair) equal a direct `usage_log` query for the key over the same period.

## Findings

1. **On these tasks, the cheap models finished as often as Sonnet.** Every automatically checked task passed 4/4 on both setups: running code, fixing tests, data analysis, extraction, editing several files, scheduling and memory. The failures (1 for smart-auto, 2 for Sonnet) were all in writing to a brief.
2. **smart-auto cost about 108 times less** ($0.0011 per passing run, against $0.126), even though it used 2.6 times as many paid calls and 1.7 times as many prompt tokens. The cheap models take more, smaller steps, but per token, after caching, smart-auto paid about $0.01 per million against Sonnet's $1.83, under 1% of the price.
3. **The price is time.** smart-auto took 1.7 times as long overall, and up to 3.4 times as long on the longest task (`long_summary`, 319 s against 94 s), because of its extra steps.
4. **Few failures, of different kinds.** Sonnet's two failures were `long_summary` going over the 150-word limit (169 and 174 words), with accurate content. smart-auto's one failure invented a weekday for the offsite date in `email_draft`. smart-auto's summaries also used looser wording, such as "no database runbook" for "no runbook step to check database locks". That isn't counted as a failure.
5. **The web lookup needed no Hermes tool call in 3 of 4 runs.** The 10 citations (9 distinct URLs; the 8 that aren't Wikipedia were checked, all HTTP 200) came back with the model's reply. The router adds OpenRouter's web search to requests it judges need current facts, which is probably what happened here. Only one smart-auto run called Hermes's own `web_search`.

## Method notes

- **Checks were committed before the first paid run.** The 7 automatic checks are in `scripts/bench_hermes_tasks.py`. Each is tested against a known-good solution and an untouched workspace (`tests/test_bench_hermes_tasks.py`).
- **The 3 rubric tasks were graded by Claude** against the rubric points in that file. They are marked `"grader": "model …"` in `results.json` and need a human spot-check. The same strictness was applied to both setups.
  - One rule was applied to both setups: a run fails if it breaks the brief (such as a word limit) or states something the source doesn't say. Loose wording and describing planned fixes as done don't count, because all four summaries describe some planned fixes as done. Graded strictly on wording, smart-auto would score 17 of 20, and the overall conclusion would be the same.
- **The first trial was discarded.** Hermes's file tools only write under `/opt/data` (`HERMES_WRITE_SAFE_ROOT`). The first trial put the task folder outside it: smart-auto failed by saving into the wrong folder, and Sonnet passed by saving through the shell. The task folder was moved inside the data folder, as in the trial Hermes, and the trial re-run.
- **Usage was matched by time window.** Runs were sequential and the key was used only by the bench. Each run's window ran from its start until 5 s after the reply.

## Limits

- **Caching makes the strong side dearer than it needs to be.** Through OpenRouter, Sonnet saw 8% of prompt tokens cached; smart-auto's models saw 73%. If Sonnet had ~80% of its prompt cached at a tenth of the price, its total would fall to about $0.80. That puts the gap at about 40×, not 108×. This is an estimate, not measured.
- **The sample is small:** 10 tasks, 2 runs each, all short (under 6 minutes). Longer, multi-hour agent work is untested, and that is where cheap models are most likely to drift.
- **There was one baseline,** Sonnet. Opus, GPT-6 and Nous Portal's bundled plan were not compared, nor ClawRouter.
- **Prices are the router catalog's,** not provider invoices.
- **The tasks are mine.** They cover what the Hermes trial is being used for, but no real user chose them.

## Reproduce

On the Mac mini, with the harness in `~/Services/hermes-bench/harness/scripts/`, its own venv, and a template data folder whose `.env` holds a dedicated router key:

```bash
cd ~/Services/hermes-bench/harness
P=$(sed -n 's/^SMART_ROUTER_API_KEY=//p' ../template/.env | cut -c1-15)
../venv/bin/python -m scripts.bench_hermes --results ../results/results.json \
  --template ../template --work-root ../runs/full \
  --db ~/Services/smart-ai-router/data/.smart_ai_router.db --key-prefix "$P" --cap 10 --reps 2
```

Re-running resumes: runs already in `results.json` are skipped.

## Summary for posting

> I ran my self-hosted Hermes agent through the same 10 tasks two ways: with my router picking a cheap model for each step, and pinned to Claude Sonnet. The tasks were: write and run code, fix failing tests, analyse a CSV, edit several files, set a reminder, use memory, look something up, summarize and draft an email. Each was run twice. Success was a tie: 19 of 20 runs passed for the router and 18 of 20 for Sonnet (3 writing tasks were graded by a model). The routed setup cost $0.02 in total, against $2.27 for Sonnet, about 100× less as I ran it; Sonnet with full prompt caching would narrow that to about 40×. It took 1.7× as long. Small sample, short tasks: details and data in the repo.
