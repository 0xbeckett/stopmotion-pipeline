# Storyboard + iterative-review workflow for VID tickets

**Ticket:** OPS-102 — design doc only, no hot-path edits.
**Status:** Implemented locally in OPS-103. See `docs/vid-review-workflow.md` for the build artifact and smoke commands.
**Requested by:** Jason (owner) in #general.
**References:** the VID board design doc (`docs/design/vid-board.md` in `0xbeckett/beckett` — "video as a first-class artifact on a dedicated board", the shorts rule, the render-wedge rule); the v3 dispatcher (`src/dispatch/dispatcher.ts`), worker spawn/envelope contract (`src/dispatch/spawn.ts`), and the escalation / thread-steering machinery described below.

---

## 1. Problem

The paper-plane v2 render proved the asset-rig VIDPIP loop works end-to-end: isolated
assets → code rig → deterministic CPU render → geometry assertions → mp4. The tech is
sound. The **output was visually incomprehensible** — geometrically a plane, but it read as
abstract shapes ("idek what's going on").

The failure was not the renderer. It was that a VID ticket today is a **one-shot build**:
the worker picks a direction, spends its whole compute envelope rendering a full clip, and
only *then* surfaces the result — by which point the ticket is `done` and the money is
already spent on a render nobody can parse. There is no direction-validation and no feedback
loop *before* compute is committed.

Real animation teams don't work this way. They **storyboard** to validate direction, cut a
**rough animatic** at low frame rates, show it, take notes, and iterate — all before anyone
renders final frames. This doc specs that loop into how VID tickets run.

Geometry assertions (the current source of truth, `stopmotion_pipeline.py`) stay exactly as
they are. They answer *"is the rig structurally correct?"* They cannot answer *"does this
read as the thing we wanted?"* — that judgment is human, and this doc is about getting a
human into the loop at the right moments without giving up autonomy or determinism.

---

## 2. Goals & non-goals

**Goals**

1. A **storyboard / direction-validation** beat that happens *before any render*.
2. A **rough-draft checkpoint** at low fps (~4fps) where the worker surfaces a draft and
   waits for human feedback.
3. **Multiple review/iteration rounds inside a single VID ticket** — no new ticket per round.
4. A first-class **pause → surface artifact → collect feedback → resume** mechanism in the
   ticket lifecycle, designed against the *real* constraints of the dispatcher, worker
   envelopes, and the existing steering-comment path.

**Non-goals**

- No hot-path code in this ticket. This is a spec + a phased build plan.
- Not replacing geometry assertions with a vision/model score. Human feedback is
  *additional* direction signal, not a new source of ground truth.
- Not a general "workflow engine." This is scoped to VID tickets and their review beats.

---

## 3. Background: how a ticket runs today

The relevant machinery already exists. The design below reuses it; it does **not** invent a
parallel system.

### 3.1 Ticket lifecycle & the dispatcher

Tickets move through Plane states
(`src/plane/types.ts`): `backlog → todo → in_progress → in_review → done`, plus `cancelled`.
`done` and `cancelled` are terminal (`TICKET_TERMINAL`) — no worker runs once a ticket is there.

The **dispatcher** (`src/dispatch/dispatcher.ts`) is the single consumer of poll events and
the v3 state machine. Its routing table (from the file header, `docs/V3.md §5`):

| PollEvent                   | Condition            | Action                                   |
|-----------------------------|----------------------|------------------------------------------|
| state_changed → in_progress | no live worker       | spawn `casting.implement` (default claude)|
| state_changed → in_review   | no live reviewer     | spawn `casting.review` (default claude)  |
| **comment_added**           | **live worker, not bot** | **`worker.nudge(comment.body)` (STEERING)** |
| **comment_added**           | **no live worker**   | **ignore**                               |
| cancelled                   | live worker          | `worker.abort` + reap                    |
| state_changed → done/other  | —                    | reap any live worker; no spawn           |

Rework is bounded: `MAX_REWORK_CYCLES = 3` implement↔review round-trips before the dispatcher
stops auto-reworking and waits for a human.

The two bolded rows are the crux of this design. Read them together: **a comment only does
something if a worker is live; otherwise it is dropped on the floor.**

### 3.2 Worker envelopes (why "just wait for the human" doesn't work)

Workers spawn with a hard resource envelope keyed to effort
(`src/dispatch/spawn.ts`, `ENVELOPE_BY_EFFORT`):

| effort | turnCap | wallClockS |
|--------|---------|------------|
| low    | 15      | 600  (10 min) |
| medium | 30      | 1200 (20 min) |
| high   | 60      | 2400 (40 min) |
| xhigh  | 100     | 3600 (60 min) |

`turnCap` is a hard ceiling; `wallClockS` is a watchdog kill threshold. Human feedback
turnaround is **minutes to days**. A worker that blocks in-process waiting for a reply would
blow through `wallClockS` and get watchdog-killed, losing its session. So a review checkpoint
**cannot** be an idle in-process wait. This single fact drives the whole mechanism in §5.

Note the doctrine: an envelope alarm is "a prompt to think, never a verdict" — the parent
prefers `continue/reschedule > nudge > pause > abort`. The checkpoint below is a *planned*
pause, not an alarm, but it inherits the same "release cleanly, resume later" philosophy.

### 3.3 Steering comments, escalation, and pause/resume — what already exists

- **Steering (`dispatcher.onComment`):** a non-bot comment on a ticket with a **live** worker
  is injected via `worker.nudge(text)`. For Claude (steerable) it lands at the next turn
  boundary; for exec one-shot harnesses it's queued for the next resume. It is
  **fire-and-forget**: it does not pause the worker, and it is **ignored when no worker is
  live**. Steering is a *nudge to a running worker*, not a rendezvous.

- **Escalation / AwaitingReply (`src/types.ts`):** the existing way a worker *blocks on a
  human*. The parent emits a `Decision { kind: "escalate", origin: "CLARIFY"|"SUPERVISE"|"GATE",
  question, options }`, which posts an `AwaitingReply` to Discord and **halts** progress until
  Jason answers; the parent then resumes with the answer. This is the closest existing
  primitive to "surface something and wait" — but today it's oriented at one-crisp-answer
  clarifications, not at surfacing a rich artifact and iterating on it.

- **Checkpoint + resume (`Checkpoint` in `src/types.ts`, `--resume <sessionId>`):** a paused
  Claude worker's git diff is *captured but not applied*, alongside its `sessionId`. Resume is
  `--resume <sessionId>` from the same cwd; nudges buffered across the kill are delivered as
  the first turn. This is the machinery that lets a worker stop and later continue *from the
  exact turn it left off* — the technical backbone of "iterate in place."

- **Thread-native steering (OPS-59, `src/concierge`):** Beckett-created Discord threads map
  `threadId → ticketId`. A human message in that thread auto-engages **without an @mention**;
  if a worker is live it's framed as a steering comment, otherwise as a conversational reply.
  When the ticket hits a terminal state the thread "cools" and stops auto-triggering. This is
  the natural human-facing surface for review rounds — the requester just talks in the ticket's
  thread.

**Synthesis:** the resume hook is *not* the steering-comment path by itself. Steering assumes
a live worker and never pauses. The checkpoint needs to **compose** three existing pieces:
the *escalation/AwaitingReply* surface (to pause + present the artifact to the requester), the
*checkpoint/`--resume`* machinery (to release the envelope and continue later), and the
*thread-steering* path (to turn the human's reply into the resume trigger). The one genuinely
new bit is a dispatcher rule that lets a reply **resume a released worker** instead of being
ignored (today's "comment_added + no live worker → ignore").

---

## 4. The VID ticket workflow (target)

A VID ticket runs as a sequence of **build phases** separated by **review checkpoints**. All
of it lives inside one ticket.

```
in_progress
   │
   ├─ Phase 0  STORYBOARD ....... produce direction artifact (no render)
   │            └─▶ CHECKPOINT ── "does this direction make sense?"  ⏸ awaiting_feedback
   │                              ◀── human notes ── resume
   │
   ├─ Phase 1  ROUGH CUT ........ render low-fps (~4fps) animatic
   │            └─▶ CHECKPOINT ── "here's the rough draft, how does this look?"  ⏸
   │                              ◀── human notes ── resume ── revise ── CHECKPOINT ⏸ … (loop)
   │
   ├─ Phase 2  FINAL RENDER ..... full fps only after rough cut is approved
   │
   └─▶ in_review → done   (geometry assertions gate the whole way, as today)
```

### 4.1 Phase 0 — Storyboard / direction validation (before any render)

Before rendering a single frame, the worker produces a **storyboard artifact** and checkpoints
on it. The artifact is cheap and text/still-first:

- A **beat sheet / shot list**: what happens, in what order, what each shot is meant to *read
  as* (the thing paper-plane got wrong — "this shot should read as a paper plane banking left").
- **Key-pose stills / a contact sheet**: 1–N static composited frames (reusing the existing
  Pillow compositor at a single frame each — cents of compute, not a full render) showing the
  extreme poses and the intended silhouette/readability.
- The stated **direction hypothesis**: subject, camera, silhouette, palette, and the single
  sentence of "what a viewer should be able to tell is happening."

The worker then raises a **storyboard checkpoint** (§5) and waits. This is where "it's
geometrically a plane but reads as abstract shapes" gets caught for *pennies*, before the
render envelope is spent. Direction is validated, or corrected, up front.

**Gate:** no render step runs until the storyboard checkpoint is approved (explicitly, or by
the round-cap fallback in §5.4).

### 4.2 Phase 1 — Rough-draft checkpoint at low fps (~4fps)

After direction is approved, the worker renders a **rough cut**, deliberately cheap:

- **~4 fps** (vs. the pipeline's default `FPS = 12`) — roughly a third of the frames, so
  roughly a third of the compute and encode time. Enough to read motion and timing; not a
  finished render.
- Same rig, same deterministic compositor, same geometry assertions — this is a *frame-rate
  wedge*, not a different renderer. Concretely this is a `--draft`/`--fps` mode over the
  existing `stopmotion_pipeline.py render` path (the module already parameterizes `FPS`/
  `FRAME_COUNT`; the rough cut renders every k-th pose so timing is preserved).
- The render-wedge rule from the VID doc still applies: short clip, fast preset, a smoke
  render + heartbeat so a silent encode can't wedge the worker.

The worker then raises a **rough-draft checkpoint**: it posts the draft mp4 to the ticket's
Discord thread with an explicit prompt — *"Okay, this is the rough draft, how does this
look?"* — and waits for feedback. This is the beat Jason asked for verbatim.

### 4.3 Iterate in place (multiple rounds, one ticket)

On feedback, the worker **resumes** (§5), applies the notes, re-renders the rough cut, and
raises the checkpoint again. Repeat until the human signals approval (e.g. "ship it" / "looks
good" / an explicit approve action). **Every round happens inside the same ticket, the same
worker session** (`--resume <sessionId>`), the same repo/worktree — no new tickets are filed.

This is the direct analogue of `MAX_REWORK_CYCLES` for the implement↔review loop, but for the
human review loop, and bounded the same way (§5.4).

### 4.4 Phase 2 — Final render

Only once the rough cut is approved does the worker render at full fps and hand off to
`in_review → done`, exactly as VID tickets terminate today. Geometry assertions gate this
render as they always have.

---

## 5. The checkpoint mechanism (the hard part)

A **review checkpoint** is a first-class, *planned* pause in the ticket lifecycle. Its
lifecycle:

```
 worker running (in_progress)
   │  raises checkpoint: artifact + prompt
   ▼
 [1] CAPTURE      checkpoint the worker (git diff captured-not-applied + sessionId), like §3.3
 [2] SURFACE      post artifact + "how does this look?" to the ticket's Discord thread
                  as an AwaitingReply on the ticket
 [3] RELEASE      worker process exits cleanly (0); its envelope clock STOPS.
                  ticket → awaiting_feedback  (new NON-terminal waiting state; no live worker)
   ▼
 … minutes to days pass … (no compute is running, nothing is burning wallClockS)
   ▼
 [4] REPLY        human posts feedback in the ticket thread → comment_added
 [5] RESUME       dispatcher sees comment_added on an awaiting_feedback ticket → re-spawn the
                  worker with --resume <sessionId>, delivering the feedback as the first nudge
 [6] CONTINUE     ticket → in_progress; worker applies notes and proceeds (revise, or next phase)
```

### 5.1 Why release-and-resume, not idle-wait

Restating §3.2 because it is the whole reason this needs new design: a worker **cannot** sit
idle waiting — human latency (minutes to days) exceeds every `wallClockS` (10–60 min), so the
watchdog would kill it. Therefore the checkpoint **releases the envelope**: the worker exits,
compute stops, and the *ticket* (not a live process) holds the paused state. The session is
preserved via the checkpoint/`--resume` machinery so resuming continues from the exact turn —
"iterate in place" is real, not a fresh worker re-reading the ticket each round.

This also means checkpoints are **free to hold open indefinitely** — no compute is consumed
while awaiting feedback. Cost is paid per *active* round, not per wall-clock hour of waiting.

### 5.2 Is the steering-comment path the resume hook? Partly — it needs one new rule.

The human's reply *arrives* through the existing steering/thread path (a thread message →
`comment_added`), so we reuse that surface wholesale. But today's dispatcher **drops** a
`comment_added` when there is no live worker (§3.1). For an `awaiting_feedback` ticket that
drop is exactly wrong — the comment *is* the resume trigger. So the one new dispatcher rule:

| PollEvent     | Condition                                  | Action (NEW)                                        |
|---------------|--------------------------------------------|-----------------------------------------------------|
| comment_added | no live worker, ticket `awaiting_feedback`, not bot | **resume**: spawn `casting.implement` with `--resume <sessionId>`, feedback as first nudge, ticket → `in_progress` |

Everything else about steering is unchanged: bot/self comments are still ignored
(`BECKETT_COMMENT_MARKER`), a comment on a *live* worker still nudges, a comment on any other
no-worker ticket is still ignored. We are adding a case, not rewriting the table.

### 5.3 Surfacing = escalation, specialized

The "surface an artifact and block" side reuses `Escalation`/`AwaitingReply` (§3.3) rather
than inventing a new Discord surface. A checkpoint is a specialized escalation:

- New origin (or a `kind`) e.g. `origin: "REVIEW"` alongside `CLARIFY|SUPERVISE|GATE`, so it's
  distinguishable in logs/UX from a one-crisp-answer clarification.
- Payload carries the **artifact** (the draft mp4 path / storyboard contact sheet) and a
  free-form prompt, not just a multiple-choice question — review feedback is prose.
- Unlike a `SUPERVISE`/`CLARIFY` escalation that keeps the worker parked, a REVIEW checkpoint
  **releases** the worker (§5.1). The AwaitingReply stays open on the ticket; the reply routes
  through §5.2.

### 5.4 Bounding the loop (no runaway iteration)

Mirror `MAX_REWORK_CYCLES`: a `MAX_REVIEW_ROUNDS` cap (per phase, or per ticket) after which
the worker stops auto-iterating and escalates to Jason with a plain decision ("we've done N
rounds — approve as-is, keep going, or cancel?"). This prevents an infinite render↔notes loop
from silently burning per-round compute. Each *round* still counts against nothing while
waiting; the cap is on *rounds*, not wall-clock.

### 5.5 Timeout & watchdog interplay

- **While `awaiting_feedback`:** no worker, no envelope, no watchdog. The pause is free.
- **Optional staleness TTL:** a ticket that sits in `awaiting_feedback` past some soft TTL (say
  a few days) gets a gentle thread reminder ("still waiting on your notes for the rough cut"),
  *not* an abort — this is a human-latency pause, and cancellation stays a human decision (or a
  much longer hard TTL). The thread does **not** cool on `awaiting_feedback` (it's non-terminal),
  so it keeps auto-engaging replies (OPS-59).
- **On resume:** a fresh envelope is granted for the new round (the worker did real, bounded
  work: apply notes → re-render → re-checkpoint). Resumed sessions inherit the same
  effort/casting as the original implement stage.

### 5.6 Crash / lost-session safety

If a checkpoint's session can't be resumed (session expired, host lost), the resume path falls
back to a **fresh** `in_progress` worker on the same ticket/worktree: the captured checkpoint
diff is on disk and the ticket description + thread history carry the accumulated feedback, so
a cold worker can reconstruct state. Iteration degrades to "re-read the thread" rather than
breaking. (Same spirit as the existing implement-error path: comment + leave in a workable
state for a human, never a silent dead-end.)

---

## 6. What changes vs. what's reused

**Reused as-is:** geometry assertions & the deterministic compositor (`stopmotion_pipeline.py`);
the escalation/`AwaitingReply` Discord surface; the checkpoint/`--resume` session machinery;
thread-native steering (OPS-59); the dispatcher's spawn/reap/concurrency core; effort→envelope
mapping.

**New:**
1. A non-terminal `awaiting_feedback` ticket state (holds no live worker; thread stays warm).
2. A worker-raisable **REVIEW checkpoint** primitive (capture + surface artifact + release).
3. One dispatcher rule: `comment_added + no live worker + awaiting_feedback → resume` (§5.2).
4. VID worker doctrine: storyboard-before-render gate (§4.1) + rough-cut-before-final gate (§4.2).
5. A `--draft`/low-fps (~4fps) render mode over the existing pipeline.
6. `MAX_REVIEW_ROUNDS` bound + staleness TTL reminder.

---

## 7. Phased implementation plan (file-as-tickets)

Each phase is intended to be one build ticket. Ordered so each lands independently and the
human-in-the-loop plumbing (VID-CKPT 1–3) exists before the VID-specific doctrine uses it.

- **VID-CKPT-1 — `awaiting_feedback` state + checkpoint persistence.**
  Add the non-terminal `awaiting_feedback` ticket state (and its `state_map` entry). Extend the
  graceful-checkpoint path to persist `{ sessionId, capturedDiff, round, phase }` keyed by
  ticket, so a released worker can be resumed later. Thread does not cool on this state.
  *Done when:* a ticket can enter/leave `awaiting_feedback` and a checkpoint record round-trips.

- **VID-CKPT-2 — Worker-raisable REVIEW checkpoint primitive.**
  A control-plane primitive / CLI (`beckett checkpoint --artifact <path> --prompt "…"`) the
  worker calls to: capture its checkpoint, post the artifact + prompt to the ticket thread as a
  REVIEW-origin AwaitingReply, and exit 0 into `awaiting_feedback`. Add `origin: "REVIEW"` to
  the escalation schema with an artifact-carrying payload.
  *Done when:* a worker can raise a checkpoint that shows up in the thread and cleanly releases.

- **VID-CKPT-3 — Dispatcher resume-on-reply.**
  Add the §5.2 rule: `comment_added` on an `awaiting_feedback` ticket with no live worker →
  re-spawn `casting.implement` with `--resume <sessionId>`, feedback delivered as the first
  nudge, ticket → `in_progress`. Add `MAX_REVIEW_ROUNDS` and the lost-session fallback (§5.6).
  *Done when:* checkpoint → reply → resume → continue works end-to-end on a scratch ticket.

- **VID-CKPT-4 — Storyboard gate in VID worker doctrine.**
  Teach the VID implement worker to produce the storyboard artifact (beat sheet + key-pose
  stills/contact sheet, §4.1) and raise a checkpoint *before any render*. Wire the VID doc
  (`vid-board.md`) to require it.
  *Done when:* a VID ticket pauses for direction validation before spending a render.

- **VID-CKPT-5 — Rough-cut (~4fps) render mode.**
  Add a `--draft`/`--fps` low-fps mode to `stopmotion_pipeline.py` (render every k-th pose,
  preserve timing, keep smoke-render + heartbeat). Have the VID worker render the rough cut and
  raise the rough-draft checkpoint (§4.2), then loop on feedback (§4.3), then only render final
  at full fps on approval (§4.4).
  *Done when:* a VID ticket produces a ~4fps rough cut, iterates on notes in-ticket, and renders
  final only after approval.

- **VID-CKPT-6 — Staleness TTL, observability, docs.**
  Soft-TTL reminder for stale `awaiting_feedback` tickets (§5.5); metrics/logging for rounds,
  time-in-feedback, and per-round compute; update `vid-board.md` + this doc's status to
  Accepted. Optional: an explicit "approve" affordance in the thread distinct from prose notes.
  *Done when:* review rounds are observable and stale checkpoints nudge rather than rot.

---

## 8. Open questions

- **Approval signal.** Free-text "looks good" vs. an explicit approve button/reaction. Prose is
  friendlier and matches thread-steering; a structured approve is unambiguous for the round-cap
  logic. Likely: accept either, with the worker confirming its interpretation before the final
  render.
- **Where the storyboard stills live.** Committed to the ticket's repo (`assets/storyboard/`) vs.
  ephemeral thread attachments. Committing keeps them as reviewable artifacts (matches the
  "canonical committed PNGs" habit in beckett-stopmotion); attachments are cheaper. Lean commit.
- **Concurrency accounting.** An `awaiting_feedback` ticket holds no worker, so it should not
  count against `config.concurrency.max_workers`. Confirm the dispatcher's staffing set already
  excludes released workers (it should, since the handle is dropped on release).
- **Reuse vs. new origin.** Whether `REVIEW` is a new `Escalation.origin` or a flavor of
  `SUPERVISE`. New origin reads cleaner in logs and lets UX differentiate "reviewing a draft"
  from "answer this question"; SUPERVISE reuse is less schema churn. Leaning new origin.
