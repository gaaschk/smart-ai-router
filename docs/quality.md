# CI quality checks

Issue #87's initial “no CI” premise is obsolete. The existing workflow now runs tests/coverage on Python 3.10, 3.11 and 3.12, with distinct artifacts, plus one quality job. Install tools locally with `pip install -e ".[dev,quality]"`.

```sh
ruff check smart_ai_router scripts tests --select E9,F63,F7,F82
ruff format --check smart_ai_router scripts tests
bandit -r smart_ai_router -f json -o bandit.json
pip-audit --local --skip-editable --format json --output dependency-audit.json
```

Fatal syntax/control-flow/undefined-name errors are a blocking gate. Formatting, Bandit and dependency scanning initially publish reports with their actual exit status visible in Actions; their `continue-on-error` steps do not block CI. A green job is **not** a clean security audit. Inspect reports and failed service/tool steps before release. This avoids concealing existing findings or introducing an unrelated whole-repository formatting rewrite. Promote individual checks to blocking only after review/triage; do not blanket-suppress application paths or issue types.

Local baseline (ruff 0.17.3, Bandit 1.9.4): fatal lint passed. Bandit reports 53 findings: 2 high, 11 medium and 40 low. The high findings are B324 at `gbrain_client.py`'s legacy SHA-1-derived source IDs. Those IDs persist as user-memory namespaces; replacing the hash changes lookup locations. Neither silently changing IDs nor claiming this security-sensitive use is non-security is appropriate. Review collision/normalization isolation and a migration before changing this mapping. The findings remain in the published report, not an allowlist.

`pip-audit` checks the installed public package/version list using the public vulnerability service; it skips the editable local project, whose dependency versions are still audited. No authentication token is needed. Reports reflect the resolved environment and advisory database at run time, not all possible deployments. A service outage is not a clean audit result.

Triaged dependency advisories (each ignored by ID with `--ignore-vuln` in `.github/workflows/ci.yml`, nothing broader):

| Advisory | Package | Why it is ignored | Remove when |
|---|---|---|---|
| GHSA-rr9w-vmjp-9cg9 (CVE-2026-137940), added 2026-12-22 | Pillow 13.0.0 | ImageMath integer divide/modulo can crash on `INT32_MIN / -1` from a crafted TIFF. Pillow is only a transitive dependency (reportlab, python-pptx); this code base never imports PIL or calls ImageMath. No fixed release exists yet. | A fixed Pillow is released: drop the flag and let the audit pick up the new version. |

Branch protection, required status-check configuration, paid security services and automatic deployment remain owner-controlled and unchanged. Issue #87 stays open until report findings and the remaining policy gates are resolved. Version-matrix success is verified by CI, not inferred from a single local Python installation.

Local dependency audit (pip-audit2.10.1,2026-10-29):97 packages,zero known vulnerabilities. Ruff formatting baseline:154 files would change,5 already formatted. These are explicit current observations, not exemptions or a clean Bandit verdict.

## Formatting follow-up

The formatter baseline is applied mechanically and format checking is blocking. Current main changes through9006bfd are retained, including reviewed circuit fixes, browser warnings, security policy and release evidence. No intentional runtime behavior changes. Security triage remains in its separate follow-up.

## Security triage follow-up

Provider catalog URL entry points now require HTTP(S) and a hostname before any
URL handler opens. Six offline cases verify rejection and unchanged valid request
identity/timeout. This checks initial configured URLs; it is not an SSRF/redirect
policy or a change to operator-controlled local Ollama access.

Bandit findings decreased53→50:40low,8medium,2high. New medium/high findings now
block CI by a reviewed code fingerprint baseline; scanner errors fail closed.
Line-number-only shifts do not invalidate fingerprints, but changed code does.
Low findings remain visible in the full artifact. The dependency audit is blocking.

The10existing medium/high findings are individually recorded with reasons in
security-baseline.json:7internal parameterized SQL constructions,1existing all-
interface server bind,2SHA1 source-identity uses. This is explicit risk tracking,
not a claim that the10findings are fixed. SQL fragments come from internal literals
and placeholder counts; user values are parameters. The bind is existing deployment
behavior, not silently changed in a CI task. Source IDs participate in user isolation:
SHA1 truncation and slug collisions require a compatible persisted mapping/migration
plan. usedforsecurity=False would misdescribe this role, so it was not applied.

Low findings were grouped by actual purpose: subprocess imports/argv dispatch
(shell=False and existing argument validation), best-effort exception boundaries,
non-cryptographic traffic/capture sampling, and a setting-key string mistaken for a
password. They remain visible rather than broadly suppressed. Independent security
review of boundaries and identifier migration is still required. No new external
alert service, credentials or permissions are introduced.
