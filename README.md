# VIDPIP CPU asset-rig stop-motion proof

This repo proves the cheap VIDPIP loop on one puppet: generate isolated assets once, import them into a code rig, pose the rig deterministically, render a tiny clip on CPU, and validate geometry in code.

## Why a 2D cutout compositor?

For this ticket the lightest CPU-only path is a pure Python/Pillow 2D cutout compositor, not Blender. The puppet is intentionally simple paper-mache/cutout art, so parented PNG transforms are enough to prove the loop while keeping runtime small and avoiding GPU/CUDA/local diffusion requirements. The model/art step never composes a frame; code owns all layout, posing, and rendering.

## Pipeline

1. **Isolated asset generation** (`assets/puppet_parts/*.png`)
   - `body.png`, `left_arm.png`, and `right_arm.png` are generated as separate RGBA cutouts with transparent backgrounds.
   - This is a deterministic placeholder/stub for the tiny asset-gen step. In production the same slots could be filled by `beckett image` prompts for one isolated part at a time.
   - No multi-asset source scenes or per-frame images are generated.
2. **Import into code scene**
   - `stopmotion_pipeline.py` loads the three PNGs plus `rig_metadata.json` pivots/anchors.
3. **Code rig / pose layer**
   - Shoulders are body-local anchors.
   - Arm images are parented to those anchors and rotated from code for a 24-frame loop.
4. **Deterministic CPU render**
   - Pillow composites 24 frames at 640x480, 12 fps (2 seconds).
   - `ffmpeg` encodes `output/puppet_loop.mp4` with `libx264 -preset ultrafast`.
   - The renderer prints a heartbeat for every frame and encode/validation step.
5. **Geometry assertions are ground truth**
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

## Validate existing artifacts

```bash
make assert
```

The assertion step is pass/fail code. No model or vision score is used as the source of truth.
