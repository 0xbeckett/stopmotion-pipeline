# VIDPIP CPU asset-rig stop-motion proof

This repo proves the cheap VIDPIP loop on one puppet: generate isolated assets once, import them into a code rig, pose the rig deterministically, render a tiny clip on CPU, and validate geometry in code.

## Why a 2D cutout compositor?

For this ticket the lightest CPU-only path is a pure Python/Pillow 2D cutout compositor, not Blender. The puppet is intentionally simple paper-mache/cutout art, so parented PNG transforms are enough to prove the loop while keeping runtime small and avoiding GPU/CUDA/local diffusion requirements. The model/art step never composes a frame; code owns all layout, posing, and rendering.

## Pipeline

1. **Isolated asset generation** (`assets/puppet_parts/*.png`)
   - `body.png`, `left_arm.png`, and `right_arm.png` are generated as separate RGBA cutouts with transparent backgrounds.
   - This is a deterministic placeholder/stub for the tiny asset-gen step. In production the same slots could be filled by `beckett image` prompts for one isolated part at a time.
   - No multi-asset source scenes or per-frame images are generated.
2. **Storyboard / direction-validation gate (before render)**
   - The workflow generates a beat sheet plus shot-by-shot key-pose stills/contact sheet.
   - The ticket enters `awaiting_feedback` and releases the worker until a human approves or comments.
3. **Import into code scene**
   - `stopmotion_pipeline.py` loads the three PNGs plus `rig_metadata.json` pivots/anchors.
4. **Code rig / pose layer**
   - Shoulders are body-local anchors.
   - Arm images are parented to those anchors and rotated from code for a 24-frame loop.
5. **Rough-cut review gate**
   - `draft` / `--fps 4` renders an 8-frame, ~4fps animatic preserving the 2 second timing.
   - The worker posts the rough cut with: “Okay, this is the rough draft, how does this look?” and pauses for notes.
6. **Deterministic CPU final render**
   - Pillow composites 24 frames at 640x480, 12 fps (2 seconds) only after rough-cut approval.
   - `ffmpeg` encodes `output/puppet_loop.mp4` with `libx264 -preset ultrafast`.
   - The renderer prints a heartbeat for every frame and encode/validation step.
7. **Geometry assertions are ground truth**
   - Asset transparency/isolation checks.
   - Attachment/limb-length invariants.
   - Wrist side/collapse checks.
   - Per-frame puppet bounding-box checks.
   - Frame-0 reference pose checks.
   - MP4 duration/fps/resolution checks via `ffprobe`.

## Requirements

- Python 3.10+
- Pillow (`python3 -m pip install -r requirements.txt` if needed)
- `ffmpeg` and `ffprobe` on `PATH`

## Run end to end

```bash
make all
# or:
python3 stopmotion_pipeline.py all
```

Outputs:

- `assets/puppet_parts/body.png`
- `assets/puppet_parts/left_arm.png`
- `assets/puppet_parts/right_arm.png`
- `assets/puppet_parts/rig_metadata.json`
- `output/puppet_loop.mp4`
- `output/validation_summary.json`

## Storyboard + iterative review workflow

```bash
# Pause a VID ticket at the storyboard gate, before any render.
python3 stopmotion_pipeline.py workflow-start --ticket VID-123

# Human approves the storyboard; same ticket resumes and renders the 4fps rough cut.
python3 stopmotion_pipeline.py workflow-feedback --ticket VID-123 --comment "Approved storyboard; proceed."

# Human gives rough-cut notes; same ticket resumes and produces a revised rough cut.
python3 stopmotion_pipeline.py workflow-feedback --ticket VID-123 --comment "Make the motion read clearer."
```

Local workflow state lives in `output/review_workflow/<ticket>.json`; artifacts live under `output/review_workflow/<ticket>/`. See `docs/vid-review-workflow.md` for the pause/resume contract and the Beckett dispatcher integration point.

Smoke the requested loop:

```bash
make smoke-review
# storyboard -> approve -> rough cut -> feedback -> revised cut
```

## Validate existing artifacts

```bash
make assert
```

The assertion step is pass/fail code. No model or vision score is used as the source of truth.
