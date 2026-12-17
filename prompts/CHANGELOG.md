# Prompt & policy changelog

Append-only record of improvement proposals (FR-6.3) that a human approved and
`gauntlet proposals review` applied to the versioned assets (`prompts/`,
`pipelines/`, `schemas/`, `policy.yaml`). Each entry is the proposal's rationale
and the asset it touched; the literal diff lives in the run's
`retro/proposals/NNN-<slug>.md`. This file is **append-only** — never rewrite
history (CLAUDE.md §8). New entries are added at the bottom by the governed
apply, so the file reads oldest-first.

<!-- gauntlet:changelog -->

- **implement-phase.md / schemas/resume-disposition.json** (gauntlet-resume-response P5,
  FR-3/FR-5/FR-10): add the `## Human decision` handling section encoding the
  FR-3.0 classification precedence (artifact-contradiction → `amendment_required`
  even when asked to "proceed despite"; ambiguous → `new_conflict`;
  fully-consistent → `proceed_in_place`/`proceed_with_deviation`; tie →
  fail-closed toward the gate), the FR-3(b) halt-and-regate path, the requirement
  to list consumed `response_id`(s) in `responses_considered`, and the FR-6 note
  that conflicts do not consume the retry budget. Adds the `resume-disposition`
  schema as the structured test oracle, bound invocation-locally on a `--response`
  resume so the approved pipeline definition is not mutated (FR-4.1).

- **proposal-synthesis.md** (recovery redesign P1 review fix, FR-6.3): require
  complete numeric unified-diff hunk headers and exact asset context. Proposal
  materialization now canonicalizes only the redundant hunk-count arithmetic
  before the existing deterministic `git apply --check` gate, while preserving
  the raw model response and rejecting incomplete structure fail-closed.

- **operator.md** (#98, FR-8.1/FR-8.2): §3 reject bullet now documents that the
  gate→cycle re-drive covers gates inside a `foreach` phase group (the standard
  pipeline's `phase-gate` → same-iteration `impl-cycle`), and that a genuinely
  terminal reject (no upstream cycle to iterate) is refused unless the explicit
  `--terminal` flag is given — a flag-less reject can no longer end a run by
  surprise.

- **commit-message.md** (#134): add the hard rules that the 72-char header
  limit is counted INCLUDING the `PN: ` prefix (models violated the limit
  roughly every phase, each violation costing a redraft or a park), that the
  body must stay free of the diff, and how to draft when the engine hands an
  oversize diff BY REFERENCE (`diff --stat` inline, per-file diffs read with
  git) instead of inlining it.
- **plan-author.md** (#146 review): limit preconditions to read-only path and
  environment checks; require provisioning separately before approval.
- **operator.md** (#147 review): require completed-work evidence and a valid
  body for manual phase markers; document capability-aware drafting, the
  100-character validator limit, and read-only preconditions.

- **commit-message.md** (#141 review): retain the updated guidance to aim under
  72 characters while making the enforced 100-character ceiling explicit.

- **operator.md / policy.yaml descriptions** (PRD v1.6, FR-9.8): remote actions
  are owned by role. In-run agents never push, open, or merge, while the operator
  (the human or a `/gauntlet-operator` session) is expected to push, open and
  manage the PR, and merge when the human chooses. §7 no longer says "the human
  pushes". §8 adds "Publishing is yours", which also tells the operator to hand a
  judge-denied `gh pr merge` to the human instead of working around it. Policy
  rule descriptions only; no pattern or `pipeline_step_only` flag changed.

- **operator.md / policy.yaml descriptions** (PR #173, F-001): narrow the
  enforced boundary to pushing, PR creation, and merging. Remote reads remain
  permitted; other PR-management writes reach the LLM classifier in both roles.
  PRD Open Question 6 tracks broader remote-write enforcement separately.

- **operator.md / policy.yaml descriptions** (PR #173, second review): the
  `gh-pr-merge` description no longer points a denied agent at "an unjudged
  operator session". It says to hand the merge to the human and not retry by
  another route, matching operator.md §6. The push/create deny is described as
  covering the literal command forms: `git -C … push` and `gh api` variants
  reach the classifier (PRD Open Question 6). Remote reads are qualified as
  fast-pathed and outside the network-denied verifier. operator.md is
  reflowed. Descriptions only; no pattern, flag, rule id or version changed.

- **escalation-contract.md / schemas/fix-contract.json / pipelines** (#163):
  add the fix-contract prompt and schema for the optional `fix_contract_agent`
  on an `adversarial_cycle`. At an escalation park it drafts, per open finding,
  the change the next fix round should make, the approved-artifact clause that
  binds it, and an acceptance check, so the human approves or redlines a
  proposal instead of reconstructing context from raw findings. The standard
  and review pipelines set `fix_contract_agent: escalation`.
- **operator.md** (#163): document the escalation brief on a cycle escalation
  park and the per-item response form.

- **operator.md** (#170 groundwork, FR-3.2): correct §7 on resuming a parked
  `gauntlet review` run. `gauntlet resume <slug>` does route to review runs (the
  playbook said it could not). A resume restores intent/base/rounds from the
  state dir, so the original `--intent`/`--base` need not be repeated, and it
  must run from the checkout the review ran in. Found operating a PR review from
  a dedicated worktree, where the old text sent the operator to a resume command
  that depended on a scratch intent file.
- **review-code.md / review-document.md / review-code-intent.md /
  cycle-review.md / cycle-fix.md / cycle-rereview.md / implement-phase.md /
  plan-author.md / commit-message.md** (model-defaults audit, 2026-12-10): make
  the pipeline prompts self-contained in an adopter's repository. They cited
  sections of Gauntlet's own `CLAUDE.md` (§2, §4, §5, §7) that `gauntlet init`
  does not create and that a codex reviewer, which reads `AGENTS.md`, never
  sees; the guiding principles are now named inline, with the repository's own
  agent instructions as an additional source. `cycle-review.md`, the engine's
  fallback review prompt, named `PRD-gauntlet.md` and `runs/gauntlet/plan.md`
  as the review references for every repository; it now says "the approved
  PRD" and "the approved plan", as `review-code.md` does. Pointers to
  Gauntlet's own `BOOTSTRAP-NOTES` and issue tracker are dropped from the
  prompt text. Wording only: no rule, schema field, or output contract changed.
  `lenses/spec-coverage.md` keeps its `BOOTSTRAP-NOTES` pointer — lenses change
  only through the ratified retro-proposal flow.
