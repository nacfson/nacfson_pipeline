---
name: code-review
description: Run the multi-agent fresh-context code review pipeline aligned with REVIEW.md and record a verified review receipt via scripts/hooks/review-cycle.py.
compatibility: Works in Antigravity (agy) and compatible multi-agent harnesses.
---

## User Input
```text
$ARGUMENTS
```

## When to Run
The review is optional per commit, and the user decides. Before any `git commit`, classify the staged diff (`python3 scripts/hooks/review-cycle.py classify-risk --scope staged`) and ask the user to choose one of **`Skip` / `Quick` / `Standard` / `Deep`**, stating an explicit recommended level with a brief reason:
- `Low` risk → recommend **`Quick`** (or **`Skip`** for trivial docs/chore diffs).
- `Medium` risk → recommend **`Standard`**.
- `High` risk → recommend **`Deep`** (or **`Standard`** for small, tightly scoped diffs).

The user may always pick a lighter or heavier level than the recommendation. If they choose **`Skip`**, do not run this skill and do not record a receipt: commit with `SKIP_REVIEW_GATE=1` and add `Review: skipped at the user's request.` to the commit message. One answer covers one commit.

## Purpose
Execute the token-efficient, separated-level `nacfson_pipeline` code review cycle on `staged`, `worktree`, or `branch` changes using fresh-context subagents (`delegate_task` in T3 Code, or `invoke_subagent` / `Agent` in standalone harnesses) and record a cryptographically bound receipt in `.git/review-cycle/receipt.json`.

## Separated Review Levels

| Level | When to Use | Stage 1 Parallel Hunters | Stage 2 Verifier (`finding-verifier.md`) |
| :--- | :--- | :--- | :--- |
| **`Skip`** | Trivial docs/chore diffs (`SKIP_REVIEW_GATE=1`) | `0` subagents (deterministic tests/preflight only) | Never runs |
| **`Quick`** | Small bugfixes, tests, image pins, CI chores (`Low` default) | `1` subagent: `bug-reviewer.md` (`low`) | Runs at `medium` effort **only if Stage 1 finds `>= 1` issue** |
| **`Standard`** | Regular feature, Terraform, or manifest changes (`Medium` default, or focused `High`) | `2` subagents: `bug-reviewer.md` (`medium`) + `security-reviewer.md` (`medium`) | Runs at `high` effort **only if Stage 1 finds `>= 1` issue** |
| **`Deep`** | Large or cross-cutting RBAC, auth, admission, or architecture changes (`High` default) | `4` subagents: `bug-reviewer.md` (`medium`), `security-reviewer.md` (`high`), `contract-reviewer.md` (`medium`), `e2e-behavior.md` (`medium`) | Runs at `high` effort **only if Stage 1 finds `>= 1` issue** |

*Optional scanners (`diff-simplifier.md` `low` and `risk-classifier.md` `low`) are omitted by default to save tokens; run them only when explicitly requested in `$ARGUMENTS` or when path-based risk classification is ambiguous.*

## Model & Effort Routing (Per Harness)

Instead of downgrading to smaller model families, keep the primary models and coordinate **reasoning effort** per role (`thought_level` in Antigravity, `effort` in Claude Code). When running inside T3 Code, use `delegate_task` with `target.providerInstanceId`, `target.model`, and `target.options` so both model and effort are enforced; if `delegate_task` is unavailable in a standalone harness, use the native subagent tool (`invoke_subagent` / `Agent`) with the closest supported model/effort setting.

| Role Prompt | Antigravity (`antigravity`) | Claude Code (`claudeAgent`) | Effort by Level |
| :--- | :--- | :--- | :--- |
| `.agents/review-prompts/bug-reviewer.md` | `gemini-4-hydrogen` | `claude-sonnet-5-5` | `low` (`Quick`) / `medium` (`Standard`, `Deep`) |
| `.agents/review-prompts/security-reviewer.md` | `gemini-4-hydrogen` | `claude-sonnet-5-5` | `medium` (`Standard`) / `high` (`Deep`) |
| `.agents/review-prompts/contract-reviewer.md` | `gemini-4-hydrogen` | `claude-sonnet-5-5` | `medium` (`Deep` only) |
| `.agents/review-prompts/e2e-behavior.md` | `gemini-4-hydrogen` | `claude-sonnet-5-5` | `medium` (`Deep` only) |
| `.agents/review-prompts/finding-verifier.md` | `gemini-4-carbon` | `claude-opus-5-5` | `medium` (`Quick`) / `high` (`Standard`, `Deep`) — **skipped if 0 candidate findings** |

## Step-by-Step Workflow

1. **Determine Scope, Level & Deterministic Verification**:
   - Default scope is `staged` (or `worktree` / `branch` if specified in `$ARGUMENTS`).
   - Run domain verification and path-based risk classification:
     ```bash
     python3 scripts/hooks/review-cycle.py verify --scope staged --json
     python3 scripts/hooks/review-cycle.py classify-risk --scope staged --json
     ```
   - Use the user-selected level (`Quick`, `Standard`, or `Deep`; default to `review_depth` from `classify-risk` when invoked directly via `/code-review`).

2. **Stage 1 — Dispatched Hunters for Selected Level**:
   - Dispatch ONLY the Stage 1 parallel fresh-context subagents defined for the selected level in the **Separated Review Levels** table above (`1` for `Quick`, `2` for `Standard`, `4` for `Deep`).
   - Do NOT launch `diff-simplifier.md` or `risk-classifier.md` unless explicitly requested or when risk tier is ambiguous.

3. **Stage 2 — Conditional Skeptical Verification (`finding-verifier.md`)**:
   - **Short-circuit if Stage 1 returned `0` candidate findings**: skip Stage 2 completely and proceed directly to Stage 3 with `"findings": []`.
   - **If Stage 1 returned `>= 1` candidate finding**: pass candidate findings to a fresh verifier subagent using `.agents/review-prompts/finding-verifier.md` (`medium` for `Quick`, `high` for `Standard`/`Deep`). The verifier enforces `REVIEW.md` (drops style/diagnostic noise, verifies exact `line_start`–`line_end` citations, groups by `class_of_bug`, and caps `Nit` findings at `max_nits = 2`).

4. **Stage 3 — Persist Verified Receipt & Check Gate**:
   - Record the verified payload (setting `"review_level"` to `"Quick"`, `"Standard"`, or `"Deep"`) and verify the gate status:
     ```bash
     python3 scripts/hooks/review-cycle.py record-receipt --scope staged --input - <<'EOF'
     {
       "agent_harness": "agy",
       "scope": "staged",
       "pipeline": "code-review",
       "review_level": "Standard",
       "classifier2_override": null,
       "verification": {
         "passed": true,
         "commands_run": ["python3 scripts/hooks/review-cycle.py verify --scope staged"]
       },
       "findings": []
     }
     EOF
     python3 scripts/hooks/review-cycle.py check-gate --scope staged --require-pipeline code-review
     ```
   - The commit hooks reject a receipt whose `pipeline` is not `code-review`. Set that field only after the stages above have run. The hook checks the field; it cannot prove these stages ran if you set the field yourself.
   - Begin the final response with the standard `REVIEW.md` summary header:
     `X Important, Y Security, N Nit, M Pre-existing`
