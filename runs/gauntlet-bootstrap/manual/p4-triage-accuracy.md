# Triage accuracy — P4 assumption test (review F-009)

- model: `gpt-6-luna`
- corpus: `prompts/triage-corpus.jsonl` (37 hand-labeled findings)
- verdict agreement: **91.9%** (34/37; exit ≥ 85%)
- action agreement (secondary): 94.6%
- blocking→reject misses without escalation: **0** (exit: zero)
- blocking→reject misses caught by escalation: 0
- exit criteria: **PASS**

## Per-severity confusion matrices (label rows × predicted columns)

### blocking (n=10)

| label \ predicted | legitimate | bikeshedding | premature_optimization | not_applicable |
|---|---|---|---|---|
| legitimate | 10 | 0 | 0 | 0 |

### major (n=22)

| label \ predicted | legitimate | bikeshedding | premature_optimization | not_applicable |
|---|---|---|---|---|
| legitimate | 21 | 0 | 0 | 0 |
| premature_optimization | 1 | 0 | 0 | 0 |

### minor (n=5)

| label \ predicted | legitimate | bikeshedding | premature_optimization | not_applicable |
|---|---|---|---|---|
| bikeshedding | 1 | 0 | 0 | 0 |
| legitimate | 3 | 0 | 0 | 1 |

## Disagreements

- `plan-F-008` (major): labeled **premature_optimization**, model said **legitimate** (confidence medium) — Loading third-party entry points executes code within the harness, and an undefined trust policy or allowlist creates a material security boundary gap for a fail-closed safety tool. The plan should define the trust model before enabling this extensibility.
- `plan-OQ-2` (minor): labeled **bikeshedding**, model said **legitimate** (confidence medium) — Raw event streams may contain sensitive or unwanted content, so treating them as commit-friendly by default creates a real risk of accidental disclosure or repository bloat. The plan under review should make the tracking policy explicit; the suggested default can be evaluated there.
- `p2-OQ-1` (minor): labeled **legitimate**, model said **not_applicable** (confidence medium) — P2's stated fail-closed posture makes operating without an LLM classifier an acceptable interim behavior; P3 is where configuration loading is planned. The finding identifies uncertainty, not a demonstrated P2 correctness or operability failure.

## Corpus caveat (recorded honestly)

The corpus is harvested from the bootstrap's own plan/P1/P2/P3 review rounds, where almost every finding was triaged `legitimate` (34/36); `nit` severity never occurred. A constant-`legitimate` predictor would score ~94% — the aggregate gate is therefore weak on this data, which is exactly why the blocking-miss criterion and the per-severity matrix are the operative checks (review F-009). FR-6.5's human-corrected cases are the designed mechanism for growing the non-legitimate side.
