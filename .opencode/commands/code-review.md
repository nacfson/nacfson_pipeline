---
description: Run the multi-agent REVIEW.md code review pipeline and record a verified review receipt via scripts/hooks/review-cycle.py.
---

## User Input

```text
$ARGUMENTS
```

## Instructions

1. Follow the workflow in `.agents/skills/code-review/SKILL.md` and the canonical rulebook in `REVIEW.md`.
2. Run deterministic verification and risk classification:
   - `python3 scripts/hooks/review-cycle.py verify --scope staged --json`
   - `python3 scripts/hooks/review-cycle.py classify-risk --scope staged --json`
3. Execute only the review passes for the selected level (`Quick`, `Standard`, or `Deep`, skipping `.agents/review-prompts/finding-verifier.md` when Stage 1 returns 0 candidate findings) per `.agents/skills/code-review/SKILL.md`.
4. Persist the verified receipt with `python3 scripts/hooks/review-cycle.py record-receipt --scope staged --input -`. The payload must include `"pipeline": "code-review"` and `"review_level": "<Quick|Standard|Deep>"`. Then verify the gate with `python3 scripts/hooks/review-cycle.py check-gate --scope staged --require-pipeline code-review`.
