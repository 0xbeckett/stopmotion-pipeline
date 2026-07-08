#!/usr/bin/env python3
"""CPU-only asset-rig stop-motion proof of loop.

The model/art step is intentionally represented by isolated transparent part PNGs.
The renderer never generates or asks for composed frames; it imports those assets,
poses a tiny 2D cutout rig from code, asserts geometry, and encodes an mp4.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

try:
    from PIL import Image, ImageDraw
except ImportError as exc:  # pragma: no cover - exercised only in missing envs
    raise SystemExit("Pillow is required. Install with: python3 -m pip install -r requirements.txt") from exc

ROOT = Path(__file__).resolve().parent
ASSET_DIR = ROOT / "assets" / "puppet_parts"
OUTPUT_DIR = ROOT / "output"
FRAME_DIR = OUTPUT_DIR / "frames"
META_PATH = ASSET_DIR / "rig_metadata.json"
VIDEO_PATH = OUTPUT_DIR / "puppet_loop.mp4"
VALIDATION_PATH = OUTPUT_DIR / "validation_summary.json"

FPS = 12
FRAME_COUNT = 24  # 2 seconds at 12 fps
WIDTH = 640
HEIGHT = 480
BACKGROUND = (244, 238, 220)

PART_NAMES = ("body", "left_arm", "right_arm")


def heartbeat(message: str) -> None:
    """Emit an immediate progress line so long renders never look idle."""
    print(f"[{time.strftime('%H:%M:%S')}] heartbeat: {message}", flush=True)


@dataclass(frozen=True)
class Vec:
    x: float
    y: float

    def __add__(self, other: "Vec") -> "Vec":
        return Vec(self.x + other.x, self.y + other.y)

    def __sub__(self, other: "Vec") -> "Vec":
        return Vec(self.x - other.x, self.y - other.y)

    def as_list(self) -> list[float]:
        return [round(self.x, 3), round(self.y, 3)]


def rotate_vec(v: Vec, angle_deg: float) -> Vec:
    radians = math.radians(angle_deg)
    c = math.cos(radians)
    s = math.sin(radians)
    return Vec(v.x * c - v.y * s, v.x * s + v.y * c)


def dist(a: Vec, b: Vec) -> float:
    return math.hypot(a.x - b.x, a.y - b.y)


def ensure_dirs() -> None:
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def antialiased_canvas(size: tuple[int, int], scale: int = 4) -> tuple[Image.Image, ImageDraw.ImageDraw, int]:
    img = Image.new("RGBA", (size[0] * scale, size[1] * scale), (0, 0, 0, 0))
    return img, ImageDraw.Draw(img), scale


def downsample(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    return img.resize(size, Image.Resampling.LANCZOS)


def add_paper_texture(img: Image.Image, seed: int) -> Image.Image:
    """Deterministic subtle paper speckles, only on opaque pixels."""
    # Tiny local LCG to avoid depending on Python random implementation details.
    state = seed & 0x7FFFFFFF
    pixels = img.load()
    w, h = img.size
    for y in range(h):
        for x in range(w):
            r, g, b, a = pixels[x, y]
            if a == 0:
                continue
            state = (1103515245 * state + 12345) & 0x7FFFFFFF
            if state % 37 == 0:
                delta = ((state >> 8) % 21) - 10
                pixels[x, y] = (
                    max(0, min(255, r + delta)),
                    max(0, min(255, g + delta)),
                    max(0, min(255, b + delta)),
                    a,
                )
    return img


def make_body() -> Image.Image:
    size = (180, 240)
    img, draw, s = antialiased_canvas(size)
    paper = (214, 163, 110, 255)
    outline = (89, 63, 48, 255)
    cheek = (196, 105, 91, 180)

    def box(coords: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        return tuple(c * s for c in coords)  # type: ignore[return-value]

    # Integrated body part: head + torso are one isolated puppet cutout.
    draw.ellipse(box((51, 6, 129, 84)), fill=paper, outline=outline, width=3 * s)
    draw.rounded_rectangle(box((38, 66, 142, 212)), radius=35 * s, fill=paper, outline=outline, width=3 * s)
    draw.ellipse(box((70, 38, 77, 45)), fill=outline)
    draw.ellipse(box((103, 38, 110, 45)), fill=outline)
    draw.arc(box((78, 41, 102, 62)), start=10, end=170, fill=outline, width=2 * s)
    draw.ellipse(box((58, 47, 75, 62)), fill=cheek)
    draw.ellipse(box((105, 47, 122, 62)), fill=cheek)
    draw.line([(90 * s, 70 * s), (90 * s, 205 * s)], fill=(179, 122, 82, 150), width=2 * s)
    draw.ellipse(box((35, 78, 49, 92)), fill=outline)
    draw.ellipse(box((131, 78, 145, 92)), fill=outline)
    img = downsample(img, size)
    return add_paper_texture(img, seed=1001)


def make_arm(mirrored: bool) -> Image.Image:
    size = (54, 166)
    img, draw, s = antialiased_canvas(size)
    paper = (207, 151, 103, 255) if not mirrored else (219, 170, 119, 255)
    outline = (89, 63, 48, 255)

    def box(coords: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        return tuple(c * s for c in coords)  # type: ignore[return-value]

    draw.rounded_rectangle(box((12, 16, 42, 148)), radius=16 * s, fill=paper, outline=outline, width=3 * s)
    draw.ellipse(box((8, 136, 46, 164)), fill=paper, outline=outline, width=3 * s)
    draw.ellipse(box((21, 16, 33, 28)), fill=(70, 48, 39, 255))  # hinge/pin hole
    draw.line([(27 * s, 34 * s), (27 * s, 132 * s)], fill=(177, 117, 78, 120), width=2 * s)
    img = downsample(img, size)
    return add_paper_texture(img, seed=2002 if mirrored else 2001)


def write_metadata() -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "schema": "vidpip.cpu-cutout-rig.v1",
        "description": "Three isolated transparent puppet part images; no composed source frames.",
        "fps": FPS,
        "frame_count": FRAME_COUNT,
        "resolution": [WIDTH, HEIGHT],
        "parts": {
            "body": {
                "path": "body.png",
                "pivot": [90, 150],
                "anchors": {
                    "left_shoulder": [42, 86],
                    "right_shoulder": [138, 86],
                },
            },
            "left_arm": {"path": "left_arm.png", "pivot": [27, 22], "wrist": [27, 150]},
            "right_arm": {"path": "right_arm.png", "pivot": [27, 22], "wrist": [27, 150]},
        },
    }
    META_PATH.write_text(json.dumps(metadata, indent=2) + "\n")
    return metadata


def generate_assets() -> None:
    ensure_dirs()
    heartbeat("generating 3 isolated transparent puppet assets (stub art-gen path)")
    assets = {
        "body.png": make_body(),
        "left_arm.png": make_arm(mirrored=False),
        "right_arm.png": make_arm(mirrored=True),
    }
    for name, img in assets.items():
        path = ASSET_DIR / name
        img.save(path)
        bbox = img.getbbox()
        heartbeat(f"wrote isolated part {path.relative_to(ROOT)} bbox={bbox}")
    write_metadata()
    heartbeat(f"wrote {META_PATH.relative_to(ROOT)}")


def load_metadata() -> dict[str, Any]:
    if not META_PATH.exists():
        raise SystemExit(f"Missing {META_PATH}. Run: python3 stopmotion_pipeline.py assets")
    return json.loads(META_PATH.read_text())


def load_part_images(metadata: dict[str, Any]) -> dict[str, Image.Image]:
    images: dict[str, Image.Image] = {}
    for part in PART_NAMES:
        rel = metadata["parts"][part]["path"]
        path = ASSET_DIR / rel
        if not path.exists():
            raise SystemExit(f"Missing part image {path}. Run the assets step first.")
        images[part] = Image.open(path).convert("RGBA")
    return images


def v_from_pair(pair: Iterable[float]) -> Vec:
    x, y = pair
    return Vec(float(x), float(y))


@dataclass(frozen=True)
class PoseGeometry:
    frame: int
    body_pivot: Vec
    body_angle: float
    left_shoulder: Vec
    right_shoulder: Vec
    left_angle: float
    right_angle: float
    left_wrist: Vec
    right_wrist: Vec
    puppet_bbox: tuple[float, float, float, float]


def pose_for_frame(frame: int, metadata: dict[str, Any]) -> PoseGeometry:
    body = metadata["parts"]["body"]
    left_arm = metadata["parts"]["left_arm"]
    right_arm = metadata["parts"]["right_arm"]

    phase = 2 * math.pi * (frame / FRAME_COUNT)
    body_angle = 3.0 * math.sin(phase)
    body_pivot = Vec(WIDTH / 2, 265 + 7 * math.sin(phase))
    body_pivot_asset = v_from_pair(body["pivot"])
    left_anchor = v_from_pair(body["anchors"]["left_shoulder"]) - body_pivot_asset
    right_anchor = v_from_pair(body["anchors"]["right_shoulder"]) - body_pivot_asset
    left_shoulder = body_pivot + rotate_vec(left_anchor, body_angle)
    right_shoulder = body_pivot + rotate_vec(right_anchor, body_angle)

    # Local cutout angles: the same source arm images are parented to body shoulders.
    left_angle = body_angle + 25 + 18 * math.sin(phase)
    right_angle = body_angle - 25 - 18 * math.sin(phase)

    left_wrist_local = v_from_pair(left_arm["wrist"]) - v_from_pair(left_arm["pivot"])
    right_wrist_local = v_from_pair(right_arm["wrist"]) - v_from_pair(right_arm["pivot"])
    left_wrist = left_shoulder + rotate_vec(left_wrist_local, left_angle)
    right_wrist = right_shoulder + rotate_vec(right_wrist_local, right_angle)

    xs = [body_pivot.x - 90, body_pivot.x + 90, left_shoulder.x, right_shoulder.x, left_wrist.x, right_wrist.x]
    ys = [body_pivot.y - 150, body_pivot.y + 90, left_shoulder.y, right_shoulder.y, left_wrist.y, right_wrist.y]
    bbox = (min(xs), min(ys), max(xs), max(ys))
    return PoseGeometry(
        frame=frame,
        body_pivot=body_pivot,
        body_angle=body_angle,
        left_shoulder=left_shoulder,
        right_shoulder=right_shoulder,
        left_angle=left_angle,
        right_angle=right_angle,
        left_wrist=left_wrist,
        right_wrist=right_wrist,
        puppet_bbox=bbox,
    )


def validate_assets(metadata: dict[str, Any], images: dict[str, Image.Image]) -> list[str]:
    messages: list[str] = []
    actual = set(metadata.get("parts", {}).keys())
    expected = set(PART_NAMES)
    if actual != expected:
        raise AssertionError(f"Expected exactly isolated puppet parts {sorted(expected)}, got {sorted(actual)}")
    for name, img in images.items():
        if img.mode != "RGBA":
            raise AssertionError(f"{name} must be RGBA for transparent clean background")
        alpha = img.getchannel("A")
        bbox = alpha.getbbox()
        if bbox is None:
            raise AssertionError(f"{name} has no non-transparent pixels")
        w, h = img.size
        if bbox == (0, 0, w, h):
            raise AssertionError(f"{name} fills the whole image; expected isolated cutout with transparent margin")
        corners = [alpha.getpixel((0, 0)), alpha.getpixel((w - 1, 0)), alpha.getpixel((0, h - 1)), alpha.getpixel((w - 1, h - 1))]
        if any(c != 0 for c in corners):
            raise AssertionError(f"{name} corners must be transparent clean background, got {corners}")
        messages.append(f"asset {name}: isolated RGBA bbox={bbox} transparent_corners=ok")
    return messages


def validate_pose_geometry(metadata: dict[str, Any]) -> list[str]:
    messages: list[str] = []
    expected_limb_length = dist(
        v_from_pair(metadata["parts"]["left_arm"]["pivot"]),
        v_from_pair(metadata["parts"]["left_arm"]["wrist"]),
    )
    reference_frame0 = {
        "body_pivot": Vec(320.0, 265.0),
        "left_wrist": Vec(217.905, 317.007),
        "right_wrist": Vec(422.095, 317.007),
    }

    for frame in range(FRAME_COUNT):
        pose = pose_for_frame(frame, metadata)
        left_len = dist(pose.left_shoulder, pose.left_wrist)
        right_len = dist(pose.right_shoulder, pose.right_wrist)
        if abs(left_len - expected_limb_length) > 0.01 or abs(right_len - expected_limb_length) > 0.01:
            raise AssertionError(f"frame {frame}: limb length drift left={left_len} right={right_len}")
        if pose.left_wrist.x >= pose.body_pivot.x - 8:
            raise AssertionError(f"frame {frame}: left wrist crossed torso midline: {pose.left_wrist.as_list()}")
        if pose.right_wrist.x <= pose.body_pivot.x + 8:
            raise AssertionError(f"frame {frame}: right wrist crossed torso midline: {pose.right_wrist.as_list()}")
        if dist(pose.left_wrist, pose.right_wrist) < 120:
            raise AssertionError(f"frame {frame}: arms intersect/collapse; wrist distance too small")
        x0, y0, x1, y1 = pose.puppet_bbox
        if x0 < 0 or y0 < 0 or x1 > WIDTH or y1 > HEIGHT:
            raise AssertionError(f"frame {frame}: puppet bbox outside canvas: {pose.puppet_bbox}")
        if not (170 <= x1 - x0 <= 330 and 235 <= y1 - y0 <= 330):
            raise AssertionError(f"frame {frame}: silhouette bbox outside intended range: {pose.puppet_bbox}")
        if frame == 0:
            if dist(pose.body_pivot, reference_frame0["body_pivot"]) > 0.01:
                raise AssertionError("frame 0 body pivot does not match reference pose")
            if dist(pose.left_wrist, reference_frame0["left_wrist"]) > 0.75:
                raise AssertionError(f"frame 0 left wrist mismatch: {pose.left_wrist.as_list()}")
            if dist(pose.right_wrist, reference_frame0["right_wrist"]) > 0.75:
                raise AssertionError(f"frame 0 right wrist mismatch: {pose.right_wrist.as_list()}")
        if frame in (0, FRAME_COUNT // 2):
            messages.append(
                f"frame {frame}: shoulders L={pose.left_shoulder.as_list()} R={pose.right_shoulder.as_list()} "
                f"wrists L={pose.left_wrist.as_list()} R={pose.right_wrist.as_list()} bbox={tuple(round(v, 2) for v in pose.puppet_bbox)}"
            )
    messages.append(f"pose geometry: {FRAME_COUNT} frames passed attachment/length/bbox/reference assertions")
    return messages


def transformed_part(part: Image.Image, pivot: Vec, angle_deg: float) -> tuple[Image.Image, Vec]:
    # Put the pivot in the center of a large transparent tile, rotate around it, then crop alpha bounds.
    diag = int(math.ceil(math.hypot(part.width, part.height))) + 20
    tile_size = max(diag * 2, 256)
    center = Vec(tile_size / 2, tile_size / 2)
    tile = Image.new("RGBA", (tile_size, tile_size), (0, 0, 0, 0))
    tile.alpha_composite(part, (round(center.x - pivot.x), round(center.y - pivot.y)))
    rotated = tile.rotate(angle_deg, resample=Image.Resampling.BICUBIC, center=(center.x, center.y))
    bbox = rotated.getbbox()
    if bbox is None:
        raise AssertionError("rotated part vanished")
    cropped = rotated.crop(bbox)
    new_pivot = Vec(center.x - bbox[0], center.y - bbox[1])
    return cropped, new_pivot


def paste_part(frame: Image.Image, part: Image.Image, pivot: Vec, world_pivot: Vec, angle_deg: float) -> None:
    img, rotated_pivot = transformed_part(part, pivot, angle_deg)
    xy = (round(world_pivot.x - rotated_pivot.x), round(world_pivot.y - rotated_pivot.y))
    frame.alpha_composite(img, xy)


def draw_frame(frame_index: int, metadata: dict[str, Any], images: dict[str, Image.Image]) -> Image.Image:
    pose = pose_for_frame(frame_index, metadata)
    frame = Image.new("RGBA", (WIDTH, HEIGHT), BACKGROUND + (255,))
    draw = ImageDraw.Draw(frame)
    # Static code-generated background plate, not a model-composed puppet frame.
    draw.rectangle((0, 360, WIDTH, HEIGHT), fill=(226, 214, 186, 255))
    for x in range(0, WIDTH, 64):
        draw.line((x, 360, x + 38, HEIGHT), fill=(214, 201, 174, 80), width=1)

    parts = metadata["parts"]
    # Arms first, body on top, like physical paper fasteners.
    paste_part(frame, images["left_arm"], v_from_pair(parts["left_arm"]["pivot"]), pose.left_shoulder, pose.left_angle)
    paste_part(frame, images["right_arm"], v_from_pair(parts["right_arm"]["pivot"]), pose.right_shoulder, pose.right_angle)
    paste_part(frame, images["body"], v_from_pair(parts["body"]["pivot"]), pose.body_pivot, pose.body_angle)
    return frame.convert("RGB")


def encode_video() -> None:
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg is required to encode mp4")
    heartbeat("encoding mp4 with ffmpeg libx264 ultrafast CPU preset")
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-framerate",
        str(FPS),
        "-i",
        str(FRAME_DIR / "frame_%03d.png"),
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(VIDEO_PATH),
    ]
    subprocess.run(cmd, check=True)
    heartbeat(f"wrote {VIDEO_PATH.relative_to(ROOT)} ({VIDEO_PATH.stat().st_size} bytes)")


def render_clip() -> None:
    ensure_dirs()
    metadata = load_metadata()
    images = load_part_images(metadata)
    # Fail before rendering if deterministic rig ground truth is invalid.
    for message in validate_assets(metadata, images) + validate_pose_geometry(metadata):
        heartbeat(f"assertion ok: {message}")

    if FRAME_DIR.exists():
        shutil.rmtree(FRAME_DIR)
    FRAME_DIR.mkdir(parents=True)
    heartbeat(f"rendering {FRAME_COUNT} frames at {WIDTH}x{HEIGHT}, {FPS} fps (CPU Pillow compositor)")
    for frame_index in range(FRAME_COUNT):
        frame = draw_frame(frame_index, metadata, images)
        frame_path = FRAME_DIR / f"frame_{frame_index:03d}.png"
        frame.save(frame_path, optimize=False)
        heartbeat(f"rendered frame {frame_index + 1}/{FRAME_COUNT}: {frame_path.relative_to(ROOT)}")
    encode_video()
    write_validation_summary(metadata, images)


def ffprobe_video() -> dict[str, Any]:
    if not VIDEO_PATH.exists():
        raise AssertionError(f"Missing rendered video {VIDEO_PATH}")
    if not shutil.which("ffprobe"):
        raise SystemExit("ffprobe is required for video validation")
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,duration,nb_frames",
        "-of",
        "json",
        str(VIDEO_PATH),
    ]
    data = json.loads(subprocess.check_output(cmd, text=True))
    stream = data["streams"][0]
    width = int(stream["width"])
    height = int(stream["height"])
    fps_num, fps_den = (int(v) for v in stream["r_frame_rate"].split("/"))
    fps = fps_num / fps_den
    duration = float(stream.get("duration", 0.0))
    frames = int(stream.get("nb_frames", 0))
    if (width, height) != (WIDTH, HEIGHT):
        raise AssertionError(f"video resolution mismatch: {(width, height)} != {(WIDTH, HEIGHT)}")
    if abs(fps - FPS) > 0.01:
        raise AssertionError(f"video fps mismatch: {fps} != {FPS}")
    if duration > 2.01:
        raise AssertionError(f"video too long: {duration}s")
    if frames and frames != FRAME_COUNT:
        raise AssertionError(f"video frame count mismatch: {frames} != {FRAME_COUNT}")
    return {"width": width, "height": height, "fps": fps, "duration": duration, "frames": frames}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_validation_summary(metadata: dict[str, Any], images: dict[str, Image.Image]) -> None:
    asset_messages = validate_assets(metadata, images)
    pose_messages = validate_pose_geometry(metadata)
    video_info = ffprobe_video()
    summary = {
        "status": "pass",
        "source_of_truth": "code rig geometry, not a model/vision score",
        "assets": asset_messages,
        "pose_geometry": pose_messages,
        "video": video_info | {"path": str(VIDEO_PATH.relative_to(ROOT)), "sha256": file_sha256(VIDEO_PATH)},
    }
    VALIDATION_PATH.write_text(json.dumps(summary, indent=2) + "\n")
    heartbeat(f"wrote validation summary {VALIDATION_PATH.relative_to(ROOT)}")


def run_assertions() -> None:
    metadata = load_metadata()
    images = load_part_images(metadata)
    messages = validate_assets(metadata, images) + validate_pose_geometry(metadata)
    video_info = ffprobe_video()
    for message in messages:
        heartbeat(f"assertion ok: {message}")
    heartbeat(f"assertion ok: video {video_info}")
    write_validation_summary(metadata, images)
    heartbeat("all deterministic validation assertions passed")


def clean_outputs() -> None:
    if OUTPUT_DIR.exists():
        shutil.rmtree(OUTPUT_DIR)
    heartbeat("removed output directory")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CPU-only VIDPIP asset-rig stop-motion proof")
    parser.add_argument(
        "command",
        choices=("assets", "render", "assert", "all", "clean"),
        help="assets=write isolated part PNGs, render=pose+composite+mp4, assert=validate artifacts, all=assets+render+assert",
    )
    args = parser.parse_args(argv)

    if args.command == "assets":
        generate_assets()
    elif args.command == "render":
        render_clip()
    elif args.command == "assert":
        run_assertions()
    elif args.command == "all":
        generate_assets()
        render_clip()
        run_assertions()
    elif args.command == "clean":
        clean_outputs()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
