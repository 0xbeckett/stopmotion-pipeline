# VID storyboard + iterative review workflow

This repo implements the OPS-102 workflow locally for VID/animation tickets. The production Beckett dispatcher still needs the small `comment_added + awaiting_feedback -> resume` rule described below; inside this repo the same behavior is exercised by durable checkpoint state and `workflow-feedback`.

## Gates

1. **Storyboard gate (before render)**
   - `python3 stopmotion_pipeline.py workflow-start --ticket VID-123`
   - Generates `output/review_workflow/VID-123/storyboard_round_1/` containing:
     - `contact_sheet.png`
     - `shot_*.png` key-pose stills
     - `beat_sheet.md` / `beat_sheet.json` with shot intent notes
   - Writes `output/review_workflow/VID-123.json` with `state: awaiting_feedback`, `phase: storyboard`, and `liveWorker: false`.
   - No mp4 render is produced before this gate.

2. **Rough-cut gate (~4fps)**
   - A human approval comment resumes the same ticket:
     `python3 stopmotion_pipeline.py workflow-feedback --ticket VID-123 --comment "Approved storyboard; proceed."`
   - The worker respawns from the saved `sessionId`, renders an 8-frame / 4fps rough cut, then pauses again with the exact prompt:
     `Okay, this is the rough draft, how does this look?`

3. **Iterate in place**
   - Further comments on the same ticket state revise the rough cut in place:
     `python3 stopmotion_pipeline.py workflow-feedback --ticket VID-123 --comment "Make the motion read clearer."`
   - The same JSON state file records all feedback, checkpoints, and `resumeCount`; no new ticket id is created.
   - Up to `MAX_REVIEW_ROUNDS` rounds are supported before a round-cap checkpoint asks the human to approve, continue, or cancel.

4. **Final render only after approval**
   - A rough-cut approval comment (for example `looks good`) renders the full 12fps final and moves the local state to `in_review`.

## Pause/resume contract

A REVIEW checkpoint is represented by a durable ticket state file:

```json
{
  "ticketId": "VID-123",
  "state": "awaiting_feedback",
  "phase": "rough_cut",
  "sessionId": "local-resumable-...",
  "liveWorker": false,
  "checkpoints": [{"origin": "REVIEW", "artifact": {}, "prompt": "..."}]
}
```

The worker lifecycle is:

1. **CAPTURE** progress in the state file with `sessionId`, phase, round, artifacts, and prompt.
2. **SURFACE** the storyboard/contact sheet or rough-cut mp4 path plus the review question.
3. **RELEASE** the worker (`liveWorker: false`, `state: awaiting_feedback`) so no envelope time is consumed while waiting.
4. **REPLY** arrives as a ticket comment.
5. **RESUME** the same ticket with `workflow-feedback`, which appends the feedback, increments `resumeCount`, marks the prior checkpoint answered, and continues from the saved phase/round.

In Beckett core this maps to the dispatcher rule from OPS-102:

| Event | Condition | Action |
| --- | --- | --- |
| `comment_added` | no live worker, ticket `awaiting_feedback`, not bot | spawn `casting.implement` with `--resume <sessionId>`, deliver the comment as first nudge, move ticket to `in_progress` |

This repo deliberately does **not** edit Beckett core. It documents and smoke-tests the mechanic with the local state-file shim so the dispatcher change can be scoped separately.

## Smoke test

Run:

```bash
make smoke-review
```

The smoke demonstrates the full requested loop:

`storyboard -> approve -> rough cut -> feedback -> revised cut`

Expected terminal artifact: `output/review_workflow/smoke_summary.json` with `status: pass`, `sameTicketLifecycle: true`, `resumeCount: 2`, and `finalPhase: rough_cut` round 2 awaiting feedback.
