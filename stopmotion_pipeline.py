#!/usr/bin/env python3
"""CPU-only asset-rig stop-motion pipeline with storyboard + review checkpoints.

The model/art step is intentionally represented by isolated transparent part PNGs.
The renderer never generates or asks for composed frames; it imports those assets,
poses a tiny 2D cutout rig from code, asserts geometry, and encodes mp4s.

VID review commands model the human-in-the-loop workflow for animation tickets:
storyboard checkpoint -> human approval -> low-fps rough cut checkpoint -> notes -> revised cut.
The local checkpoint store is deliberately durable so a released worker can be respawned and
continue the same ticket from committed progress instead of opening a new ticket.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import time
import uuid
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
STORYBOARD_DIR = OUTPUT_DIR / "storyboards"
REVIEW_DIR = OUTPUT_DIR / "review_workflow"
META_PATH = ASSET_DIR / "rig_metadata.json"
VIDEO_PATH = OUTPUT_DIR / "puppet_loop.mp4"
DRAFT_VIDEO_PATH = OUTPUT_DIR / "puppet_loop_rough_4fps.mp4"
VALIDATION_PATH = OUTPUT_DIR / "validation_summary.json"
MAX_REVIEW_ROUNDS = 3

FPS = 12
FRAME_COUNT = 24  # 2 seconds at 12 fps
DURATION_SECONDS = FRAME_COUNT / FPS
DRAFT_FPS = 4
WIDTH = 640
HEIGHT = 480
BACKGROUND = (244, 238, 220)

PART_NAMES = ("body", "left_arm", "right_arm")

STORYBOARD_BEATS = [
    {
        "shot": 1,
        "name": "Establish readable puppet silhouette",
        "source_frame": 0,
        "intent": "Viewer should immediately read a paper cutout puppet centered on a simple stage.",
    },
    {
        "shot": 2,
        "name": "Left-arm high pose",
        "source_frame": 6,
        "intent": "The asymmetric arm pose should read as the start of a friendly wave, not abstract shapes.",
    },
    {
        "shot": 3,
        "name": "Return through neutral",
        "source_frame": 12,
        "intent": "The body stays anchored while both arms preserve their hinge relationship to the shoulders.",
    },
    {
        "shot": 4,
        "name": "Right-arm high pose / loop handoff",
        "source_frame": 18,
        "intent": "The opposite extreme closes the loop and validates that timing reads before a render is spent.",
    },
]

CHANGE_REQUEST_RE = re.compile(r"\b(?:but|except|change|changes|revise|revision|adjust|needs?|make|fix|fixes)\b")
APPROVAL_RE = re.compile(
    r"\b(?:approve|approved|ship\s+it|looks\s+good|lgtm|go\s+ahead|yes|works\s+for\s+me)\b",
    re.IGNORECASE,
)
NEGATED_APPROVAL_PREFIX_RE = re.compile(
    r"\b(?:do\s+not|don't|dont|not|never|no|cannot|can't|cant|won't|wont|should\s+not|shouldn't|shouldnt)\b"
    r"(?:[\W_]+\w+){0,6}[\W_]*$",
    re.IGNORECASE,
)
NEGATED_APPROVAL_SUFFIX_RE = re.compile(r"^\W*(?:not\s+yet|not\s+right\s+now|not\s+now|yet)\b", re.IGNORECASE)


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


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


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
        "duration_seconds": DURATION_SECONDS,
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
        heartbeat(f"wrote isolated part {rel(path)} bbox={bbox}")
    write_metadata()
    heartbeat(f"wrote {rel(META_PATH)}")


def load_metadata() -> dict[str, Any]:
    if not META_PATH.exists():
        raise SystemExit(f"Missing {META_PATH}. Run: python3 stopmotion_pipeline.py assets")
    return json.loads(META_PATH.read_text())


def load_part_images(metadata: dict[str, Any]) -> dict[str, Image.Image]:
    images: dict[str, Image.Image] = {}
    for part in PART_NAMES:
        rel_path = metadata["parts"][part]["path"]
        path = ASSET_DIR / rel_path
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


def draw_overlay(frame: Image.Image, title: str | None = None, note: str | None = None) -> None:
    if not title and not note:
        return
    draw = ImageDraw.Draw(frame)
    lines = [line for line in (title, note) if line]
    pad = 10
    line_h = 16
    box_h = pad * 2 + line_h * len(lines)
    draw.rectangle((8, 8, WIDTH - 8, 8 + box_h), fill=(255, 252, 236, 224), outline=(89, 63, 48, 255))
    for i, line in enumerate(lines):
        draw.text((18, 16 + i * line_h), line[:90], fill=(53, 42, 34, 255))


def draw_frame(
    frame_index: int,
    metadata: dict[str, Any],
    images: dict[str, Image.Image],
    *,
    title: str | None = None,
    note: str | None = None,
) -> Image.Image:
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
    draw_overlay(frame, title=title, note=note)
    return frame.convert("RGB")


def output_frame_count(fps: int) -> int:
    if fps <= 0:
        raise ValueError("fps must be positive")
    return max(1, int(round(DURATION_SECONDS * fps)))


def source_frame_for_output(output_index: int, fps: int) -> int:
    # Preserve clip timing: output frame t maps to the base 12fps pose at the same timestamp.
    t = output_index / fps
    return min(FRAME_COUNT - 1, int(round(t * FPS)))


def encode_video(frame_dir: Path, video_path: Path, fps: int) -> None:
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg is required to encode mp4")
    heartbeat(f"encoding mp4 at {fps} fps with ffmpeg libx264 ultrafast CPU preset")
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-framerate",
        str(fps),
        "-i",
        str(frame_dir / "frame_%03d.png"),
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
        str(video_path),
    ]
    subprocess.run(cmd, check=True)
    heartbeat(f"wrote {rel(video_path)} ({video_path.stat().st_size} bytes)")


def render_clip(
    *,
    fps: int = FPS,
    video_path: Path = VIDEO_PATH,
    frame_dir: Path = FRAME_DIR,
    validation_path: Path | None = VALIDATION_PATH,
    title: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    ensure_dirs()
    video_path.parent.mkdir(parents=True, exist_ok=True)
    metadata = load_metadata()
    images = load_part_images(metadata)
    # Fail before rendering if deterministic rig ground truth is invalid.
    for message in validate_assets(metadata, images) + validate_pose_geometry(metadata):
        heartbeat(f"assertion ok: {message}")

    if frame_dir.exists():
        shutil.rmtree(frame_dir)
    frame_dir.mkdir(parents=True)
    frames = output_frame_count(fps)
    heartbeat(f"rendering {frames} frames at {WIDTH}x{HEIGHT}, {fps} fps (CPU Pillow compositor)")
    for output_index in range(frames):
        source_index = source_frame_for_output(output_index, fps)
        frame = draw_frame(source_index, metadata, images, title=title, note=note)
        frame_path = frame_dir / f"frame_{output_index:03d}.png"
        frame.save(frame_path, optimize=False)
        heartbeat(
            f"rendered frame {output_index + 1}/{frames}: {rel(frame_path)} "
            f"(sampled source pose {source_index}/{FRAME_COUNT - 1})"
        )
    encode_video(frame_dir, video_path, fps)
    if validation_path is not None:
        return write_validation_summary(metadata, images, video_path=video_path, validation_path=validation_path, expected_fps=fps, expected_frames=frames)
    return ffprobe_video(video_path, expected_fps=fps, expected_frames=frames)


def ffprobe_video(video_path: Path = VIDEO_PATH, *, expected_fps: int = FPS, expected_frames: int = FRAME_COUNT) -> dict[str, Any]:
    if not video_path.exists():
        raise AssertionError(f"Missing rendered video {video_path}")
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
        str(video_path),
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
    if abs(fps - expected_fps) > 0.01:
        raise AssertionError(f"video fps mismatch: {fps} != {expected_fps}")
    if duration > DURATION_SECONDS + 0.05:
        raise AssertionError(f"video too long: {duration}s")
    if frames and frames != expected_frames:
        raise AssertionError(f"video frame count mismatch: {frames} != {expected_frames}")
    return {"width": width, "height": height, "fps": fps, "duration": duration, "frames": frames, "path": rel(video_path)}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_validation_summary(
    metadata: dict[str, Any],
    images: dict[str, Image.Image],
    *,
    video_path: Path = VIDEO_PATH,
    validation_path: Path = VALIDATION_PATH,
    expected_fps: int = FPS,
    expected_frames: int = FRAME_COUNT,
) -> dict[str, Any]:
    asset_messages = validate_assets(metadata, images)
    pose_messages = validate_pose_geometry(metadata)
    video_info = ffprobe_video(video_path, expected_fps=expected_fps, expected_frames=expected_frames)
    summary = {
        "status": "pass",
        "source_of_truth": "code rig geometry, not a model/vision score",
        "assets": asset_messages,
        "pose_geometry": pose_messages,
        "video": video_info | {"sha256": file_sha256(video_path)},
    }
    validation_path.parent.mkdir(parents=True, exist_ok=True)
    validation_path.write_text(json.dumps(summary, indent=2) + "\n")
    heartbeat(f"wrote validation summary {rel(validation_path)}")
    return summary


def run_assertions(video_path: Path = VIDEO_PATH, *, expected_fps: int = FPS, expected_frames: int = FRAME_COUNT) -> None:
    metadata = load_metadata()
    images = load_part_images(metadata)
    messages = validate_assets(metadata, images) + validate_pose_geometry(metadata)
    video_info = ffprobe_video(video_path, expected_fps=expected_fps, expected_frames=expected_frames)
    for message in messages:
        heartbeat(f"assertion ok: {message}")
    heartbeat(f"assertion ok: video {video_info}")
    write_validation_summary(metadata, images, video_path=video_path, expected_fps=expected_fps, expected_frames=expected_frames)
    heartbeat("all deterministic validation assertions passed")


def wrap_text(text: str, width: int = 42) -> list[str]:
    words = text.split()
    lines: list[str] = []
    current: list[str] = []
    for word in words:
        candidate = " ".join(current + [word])
        if len(candidate) > width and current:
            lines.append(" ".join(current))
            current = [word]
        else:
            current.append(word)
    if current:
        lines.append(" ".join(current))
    return lines


def generate_storyboard(
    *,
    ticket_id: str = "local",
    round_number: int = 1,
    feedback_note: str | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate a cheap storyboard: still key poses, contact sheet, beat sheet, no video render."""
    ensure_dirs()
    metadata = load_metadata()
    images = load_part_images(metadata)
    out_dir = out_dir or STORYBOARD_DIR / ticket_id / f"round_{round_number}"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    for message in validate_assets(metadata, images) + validate_pose_geometry(metadata):
        heartbeat(f"storyboard assertion ok: {message}")

    thumbnail_paths: list[Path] = []
    thumb_w, thumb_h = 320, 240
    title = f"Storyboard r{round_number}: puppet wave direction"
    note = feedback_note and f"revision note: {feedback_note[:70]}"
    for beat in STORYBOARD_BEATS:
        frame = draw_frame(int(beat["source_frame"]), metadata, images, title=title, note=note)
        thumb = frame.resize((thumb_w, thumb_h), Image.Resampling.LANCZOS)
        draw = ImageDraw.Draw(thumb)
        draw.rectangle((0, thumb_h - 50, thumb_w, thumb_h), fill=(255, 252, 236), outline=(89, 63, 48))
        draw.text((8, thumb_h - 44), f"Shot {beat['shot']}: {beat['name']}", fill=(53, 42, 34))
        draw.text((8, thumb_h - 28), f"pose frame {beat['source_frame']} — {beat['intent'][:50]}", fill=(53, 42, 34))
        path = out_dir / f"shot_{int(beat['shot']):02d}.png"
        thumb.save(path)
        thumbnail_paths.append(path)
        heartbeat(f"storyboard wrote key-pose still {rel(path)}")

    sheet_w = 2 * thumb_w
    sheet_h = 2 * thumb_h + 100
    sheet = Image.new("RGB", (sheet_w, sheet_h), (244, 238, 220))
    draw_sheet = ImageDraw.Draw(sheet)
    draw_sheet.text((12, 10), "Storyboard contact sheet — direction validation before render", fill=(53, 42, 34))
    draw_sheet.text((12, 28), "Direction hypothesis: a viewer should read a friendly paper puppet waving in a 2s loop.", fill=(53, 42, 34))
    if feedback_note:
        draw_sheet.text((12, 46), f"Applied feedback for this board: {feedback_note[:88]}", fill=(89, 63, 48))
    for idx, path in enumerate(thumbnail_paths):
        x = (idx % 2) * thumb_w
        y = 70 + (idx // 2) * thumb_h
        sheet.paste(Image.open(path).convert("RGB"), (x, y))
    contact_sheet = out_dir / "contact_sheet.png"
    sheet.save(contact_sheet)
    heartbeat(f"storyboard wrote contact sheet {rel(contact_sheet)}")

    beat_sheet = {
        "ticketId": ticket_id,
        "phase": "storyboard",
        "round": round_number,
        "low_cost": True,
        "render_spent": False,
        "direction_hypothesis": "Viewer should read a friendly paper cutout puppet waving clearly in a short loop.",
        "beats": STORYBOARD_BEATS,
        "feedback_applied": feedback_note,
        "contact_sheet": rel(contact_sheet),
        "thumbnails": [rel(path) for path in thumbnail_paths],
    }
    beat_json = out_dir / "beat_sheet.json"
    beat_json.write_text(json.dumps(beat_sheet, indent=2) + "\n")
    beat_md = out_dir / "beat_sheet.md"
    beat_md.write_text(render_beat_sheet_markdown(beat_sheet) + "\n")
    heartbeat(f"storyboard wrote beat sheet {rel(beat_md)}")
    return beat_sheet | {"beat_sheet_json": rel(beat_json), "beat_sheet_md": rel(beat_md)}


def render_beat_sheet_markdown(beat_sheet: dict[str, Any]) -> str:
    lines = [
        f"# Storyboard direction check — {beat_sheet['ticketId']} round {beat_sheet['round']}",
        "",
        f"**Direction hypothesis:** {beat_sheet['direction_hypothesis']}",
        "",
        f"**Contact sheet:** `{beat_sheet['contact_sheet']}`",
        "",
        "| Shot | Key still | Intent |",
        "| --- | --- | --- |",
    ]
    for beat, thumb in zip(beat_sheet["beats"], beat_sheet["thumbnails"]):
        lines.append(f"| {beat['shot']} — {beat['name']} | `{thumb}` | {beat['intent']} |")
    if beat_sheet.get("feedback_applied"):
        lines.extend(["", f"**Feedback applied:** {beat_sheet['feedback_applied']}"])
    lines.extend(["", "Gate: do not render the rough cut until this storyboard is approved."])
    return "\n".join(lines)


def clean_outputs() -> None:
    if OUTPUT_DIR.exists():
        shutil.rmtree(OUTPUT_DIR)
    heartbeat("removed output directory")


def ticket_state_path(ticket_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in ticket_id)
    return REVIEW_DIR / f"{safe}.json"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def current_git_head() -> str | None:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    except Exception:  # pragma: no cover - git may not exist in ad-hoc copies
        return None


def is_approval(text: str) -> bool:
    """Return True only for unambiguous approval comments.

    Approval words embedded in negations (for example "don't approve yet") must not
    advance the workflow, while round-cap language such as "approve as-is" should.
    """
    normalized = text.lower().replace("’", "'")
    if CHANGE_REQUEST_RE.search(normalized):
        return False
    for match in APPROVAL_RE.finditer(normalized):
        prefix = normalized[max(0, match.start() - 80) : match.start()]
        suffix = normalized[match.end() : match.end() + 24]
        if NEGATED_APPROVAL_PREFIX_RE.search(prefix) or NEGATED_APPROVAL_SUFFIX_RE.search(suffix):
            continue
        return True
    return False


def load_ticket_state(ticket_id: str) -> dict[str, Any]:
    path = ticket_state_path(ticket_id)
    if not path.exists():
        raise SystemExit(f"No checkpoint state for ticket {ticket_id}. Start with: python3 stopmotion_pipeline.py workflow-start --ticket {ticket_id}")
    return json.loads(path.read_text())


def save_ticket_state(state: dict[str, Any]) -> None:
    path = ticket_state_path(state["ticketId"])
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updatedAt"] = now_iso()
    path.write_text(json.dumps(state, indent=2) + "\n")
    heartbeat(f"persisted ticket checkpoint state {rel(path)}")


def new_checkpoint(
    state: dict[str, Any],
    *,
    phase: str,
    round_number: int,
    artifact: dict[str, Any],
    prompt: str,
) -> None:
    checkpoint = {
        "id": f"ckpt-{uuid.uuid4().hex[:10]}",
        "origin": "REVIEW",
        "phase": phase,
        "round": round_number,
        "artifact": artifact,
        "prompt": prompt,
        "status": "awaiting_feedback",
        "createdAt": now_iso(),
    }
    state.setdefault("checkpoints", []).append(checkpoint)
    state["state"] = "awaiting_feedback"
    state["phase"] = phase
    state["round"] = round_number
    state["lastCheckpointId"] = checkpoint["id"]
    state["lastPrompt"] = prompt
    state["liveWorker"] = False
    heartbeat(f"SURFACE {phase} checkpoint round {round_number}: {prompt}")
    heartbeat("RELEASE worker envelope: no live worker while awaiting_feedback")


def start_workflow_ticket(ticket_id: str, *, force: bool = False) -> dict[str, Any]:
    path = ticket_state_path(ticket_id)
    if path.exists() and not force:
        raise SystemExit(f"Ticket {ticket_id} already has state at {rel(path)}. Use --force to restart.")
    generate_assets()
    state = {
        "ticketId": ticket_id,
        "state": "in_progress",
        "phase": "storyboard",
        "round": 1,
        "maxReviewRounds": MAX_REVIEW_ROUNDS,
        "sessionId": f"local-resumable-{uuid.uuid4().hex[:12]}",
        "createdAt": now_iso(),
        "updatedAt": now_iso(),
        "committedProgress": {"gitHead": current_git_head(), "stateFile": rel(path)},
        "liveWorker": True,
        "feedback": [],
        "checkpoints": [],
        "resumeCount": 0,
    }
    storyboard = generate_storyboard(ticket_id=ticket_id, round_number=1, out_dir=REVIEW_DIR / ticket_id / "storyboard_round_1")
    new_checkpoint(
        state,
        phase="storyboard",
        round_number=1,
        artifact={
            "type": "storyboard",
            "contactSheet": storyboard["contact_sheet"],
            "beatSheet": storyboard["beat_sheet_md"],
            "thumbnails": storyboard["thumbnails"],
        },
        prompt="Storyboard gate: does this direction make sense before we spend compute on a render?",
    )
    save_ticket_state(state)
    return state


def latest_checkpoint(state: dict[str, Any]) -> dict[str, Any]:
    if not state.get("checkpoints"):
        raise SystemExit("Ticket has no checkpoint to resume from")
    return state["checkpoints"][-1]


def mark_latest_checkpoint_answered(state: dict[str, Any], feedback_text: str) -> None:
    checkpoint = latest_checkpoint(state)
    checkpoint["status"] = "answered"
    checkpoint["answeredAt"] = now_iso()
    checkpoint["feedback"] = feedback_text


def render_rough_cut_for_state(state: dict[str, Any], *, feedback_note: str | None = None) -> dict[str, Any]:
    round_number = int(state["round"])
    ticket_id = state["ticketId"]
    out_dir = REVIEW_DIR / ticket_id / f"rough_round_{round_number}"
    out_dir.mkdir(parents=True, exist_ok=True)
    video_path = out_dir / f"puppet_rough_r{round_number}_{DRAFT_FPS}fps.mp4"
    validation_path = out_dir / "validation_summary.json"
    title = f"ROUGH CUT r{round_number} — {DRAFT_FPS}fps review draft"
    note = feedback_note and f"Applied note: {feedback_note[:80]}"
    summary = render_clip(
        fps=DRAFT_FPS,
        video_path=video_path,
        frame_dir=out_dir / "frames",
        validation_path=validation_path,
        title=title,
        note=note,
    )
    return {
        "type": "rough_cut",
        "fps": DRAFT_FPS,
        "video": rel(video_path),
        "validation": rel(validation_path),
        "frames": summary["video"]["frames"],
        "duration": summary["video"]["duration"],
        "feedbackApplied": feedback_note,
    }


def render_final_for_state(state: dict[str, Any]) -> dict[str, Any]:
    ticket_id = state["ticketId"]
    out_dir = REVIEW_DIR / ticket_id / "final"
    out_dir.mkdir(parents=True, exist_ok=True)
    video_path = out_dir / "puppet_final_12fps.mp4"
    validation_path = out_dir / "validation_summary.json"
    summary = render_clip(
        fps=FPS,
        video_path=video_path,
        frame_dir=out_dir / "frames",
        validation_path=validation_path,
        title="FINAL RENDER — approved rough cut",
    )
    return {"type": "final", "fps": FPS, "video": rel(video_path), "validation": rel(validation_path), "frames": summary["video"]["frames"]}


def request_storyboard_round(state: dict[str, Any], *, round_number: int, feedback_note: str | None, prompt: str) -> None:
    ticket_id = state["ticketId"]
    state["round"] = round_number
    storyboard = generate_storyboard(
        ticket_id=ticket_id,
        round_number=round_number,
        feedback_note=feedback_note,
        out_dir=REVIEW_DIR / ticket_id / f"storyboard_round_{round_number}",
    )
    new_checkpoint(
        state,
        phase="storyboard",
        round_number=round_number,
        artifact={
            "type": "storyboard",
            "contactSheet": storyboard["contact_sheet"],
            "beatSheet": storyboard["beat_sheet_md"],
            "thumbnails": storyboard["thumbnails"],
        },
        prompt=prompt,
    )


def advance_storyboard_to_rough_cut(state: dict[str, Any]) -> None:
    state["phase"] = "rough_cut"
    state["round"] = 1
    artifact = render_rough_cut_for_state(state)
    new_checkpoint(
        state,
        phase="rough_cut",
        round_number=1,
        artifact=artifact,
        prompt="Okay, this is the rough draft, how does this look?",
    )


def request_rough_cut_round(state: dict[str, Any], *, round_number: int, feedback_note: str | None, prompt: str) -> None:
    state["round"] = round_number
    artifact = render_rough_cut_for_state(state, feedback_note=feedback_note)
    new_checkpoint(
        state,
        phase="rough_cut",
        round_number=round_number,
        artifact=artifact,
        prompt=prompt,
    )


def finish_from_approved_rough_cut(state: dict[str, Any]) -> None:
    artifact = render_final_for_state(state)
    state["finalArtifact"] = artifact
    state["state"] = "in_review"
    state["phase"] = "final_render"
    state["liveWorker"] = False
    heartbeat(f"rough cut approved; final render ready for reviewer: {artifact['video']}")


def surface_round_cap(state: dict[str, Any], *, phase: str, round_number: int) -> None:
    max_rounds = int(state.get("maxReviewRounds", MAX_REVIEW_ROUNDS))
    label = "Storyboard" if phase == "storyboard" else "Rough cut"
    new_checkpoint(
        state,
        phase=f"{phase}_round_cap",
        round_number=round_number,
        artifact={"type": "round_cap", "maxReviewRounds": max_rounds},
        prompt=f"{label} has hit {max_rounds} review rounds. Approve as-is, keep going, or cancel?",
    )


def handle_feedback(ticket_id: str, feedback_text: str) -> dict[str, Any]:
    state = load_ticket_state(ticket_id)
    if state.get("state") != "awaiting_feedback":
        raise SystemExit(f"Ticket {ticket_id} is {state.get('state')}; feedback only resumes awaiting_feedback tickets")

    phase = state["phase"]
    round_number = int(state["round"])
    mark_latest_checkpoint_answered(state, feedback_text)
    state.setdefault("feedback", []).append({"phase": phase, "round": round_number, "body": feedback_text, "createdAt": now_iso()})
    state["resumeCount"] = int(state.get("resumeCount", 0)) + 1
    state["state"] = "in_progress"
    state["liveWorker"] = True
    heartbeat(f"RESUME same ticket {ticket_id} session={state['sessionId']} with feedback: {feedback_text}")

    approved = is_approval(feedback_text)
    max_rounds = int(state.get("maxReviewRounds", MAX_REVIEW_ROUNDS))
    if phase == "storyboard":
        if approved:
            advance_storyboard_to_rough_cut(state)
        elif round_number >= max_rounds:
            surface_round_cap(state, phase="storyboard", round_number=round_number)
        else:
            request_storyboard_round(
                state,
                round_number=round_number + 1,
                feedback_note=feedback_text,
                prompt="Revised storyboard is posted. Does this direction now make sense before render?",
            )
    elif phase == "rough_cut":
        if approved:
            finish_from_approved_rough_cut(state)
        elif round_number >= max_rounds:
            surface_round_cap(state, phase="rough_cut", round_number=round_number)
        else:
            request_rough_cut_round(
                state,
                round_number=round_number + 1,
                feedback_note=feedback_text,
                prompt="Okay, this is the revised rough draft, how does this look?",
            )
    elif phase.endswith("_round_cap"):
        base_phase = phase.removesuffix("_round_cap")
        if "keep going" in feedback_text.lower():
            next_round = round_number + 1
            state["maxReviewRounds"] = max(max_rounds + 1, next_round)
            heartbeat("human explicitly allowed another review round")
            if base_phase == "storyboard":
                request_storyboard_round(
                    state,
                    round_number=next_round,
                    feedback_note=feedback_text,
                    prompt="Extra storyboard review round is posted. Does this direction now make sense before render?",
                )
            elif base_phase == "rough_cut":
                request_rough_cut_round(
                    state,
                    round_number=next_round,
                    feedback_note=feedback_text,
                    prompt="Extra rough-cut review round is posted. How does this look now?",
                )
            else:
                raise SystemExit(f"Unknown round-cap phase {phase}")
        elif approved:
            if base_phase == "storyboard":
                heartbeat("round-cap checkpoint approved; advancing storyboard as-is to rough cut")
                advance_storyboard_to_rough_cut(state)
            elif base_phase == "rough_cut":
                heartbeat("round-cap checkpoint approved; advancing rough cut as-is to final render")
                finish_from_approved_rough_cut(state)
            else:
                raise SystemExit(f"Unknown round-cap phase {phase}")
        else:
            state["state"] = "cancelled"
            state["liveWorker"] = False
            heartbeat("round-cap checkpoint cancelled by feedback")
    else:
        raise SystemExit(f"Unknown review phase {phase}")

    save_ticket_state(state)
    return state


def workflow_status(ticket_id: str) -> dict[str, Any]:
    state = load_ticket_state(ticket_id)
    print(json.dumps(state, indent=2))
    return state


def smoke_review_loop() -> dict[str, Any]:
    ticket_id = "SMOKE-VID"
    path = ticket_state_path(ticket_id)
    if path.exists():
        path.unlink()
    smoke_root = REVIEW_DIR / ticket_id
    if smoke_root.exists():
        shutil.rmtree(smoke_root)

    steps: list[dict[str, Any]] = []
    state = start_workflow_ticket(ticket_id, force=True)
    steps.append({"step": "storyboard", "state": state["state"], "phase": state["phase"], "round": state["round"], "prompt": state["lastPrompt"]})
    if state["state"] != "awaiting_feedback" or state["phase"] != "storyboard":
        raise AssertionError("smoke failed to pause at storyboard checkpoint")

    state = handle_feedback(ticket_id, "Approved storyboard direction; proceed to rough cut.")
    steps.append({"step": "approve_storyboard", "state": state["state"], "phase": state["phase"], "round": state["round"], "prompt": state["lastPrompt"]})
    if state["state"] != "awaiting_feedback" or state["phase"] != "rough_cut":
        raise AssertionError("smoke failed to pause at rough-cut checkpoint")
    rough_1 = latest_checkpoint(state)["artifact"]
    if rough_1["fps"] != DRAFT_FPS:
        raise AssertionError("rough cut was not rendered at draft fps")

    state = handle_feedback(ticket_id, "The wave reads; make the revision clearer with an explicit readability note.")
    steps.append({"step": "rough_feedback", "state": state["state"], "phase": state["phase"], "round": state["round"], "prompt": state["lastPrompt"]})
    if state["state"] != "awaiting_feedback" or state["phase"] != "rough_cut" or int(state["round"]) != 2:
        raise AssertionError("smoke failed to produce revised rough cut in same ticket")
    rough_2 = latest_checkpoint(state)["artifact"]
    if rough_2["fps"] != DRAFT_FPS or rough_2.get("feedbackApplied") is None:
        raise AssertionError("revised rough cut did not carry feedback")
    if state["ticketId"] != ticket_id or int(state["resumeCount"]) != 2:
        raise AssertionError("feedback did not resume the same ticket twice")

    summary = {
        "status": "pass",
        "ticketId": ticket_id,
        "sameTicketLifecycle": True,
        "resumeCount": state["resumeCount"],
        "multipleRoundsSupported": True,
        "finalState": state["state"],
        "finalPhase": state["phase"],
        "finalRound": state["round"],
        "storyboardArtifact": state["checkpoints"][0]["artifact"],
        "roughCutRound1": rough_1,
        "revisedRoughCutRound2": rough_2,
        "steps": steps,
    }
    summary_path = REVIEW_DIR / "smoke_summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    heartbeat(f"SMOKE PASS: storyboard -> approve -> rough cut -> feedback -> revised cut ({rel(summary_path)})")
    return summary


def path_arg(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CPU-only VIDPIP asset-rig stop-motion proof")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("assets", help="write isolated part PNGs")

    render_parser = sub.add_parser("render", help="pose+composite+mp4")
    render_parser.add_argument("--fps", type=int, default=FPS, help="output frames per second; use 4 for rough cuts")
    render_parser.add_argument("--output", type=path_arg, default=VIDEO_PATH, help="mp4 output path")
    render_parser.add_argument("--frames-dir", type=path_arg, default=FRAME_DIR, help="temporary frame output directory")
    render_parser.add_argument("--validation", type=path_arg, default=VALIDATION_PATH, help="validation summary output path")
    render_parser.add_argument("--title", default=None, help="optional frame overlay title")
    render_parser.add_argument("--note", default=None, help="optional frame overlay note")

    draft_parser = sub.add_parser("draft", help="render the standard low-fps (~4fps) rough cut")
    draft_parser.add_argument("--output", type=path_arg, default=DRAFT_VIDEO_PATH, help="draft mp4 output path")

    storyboard_parser = sub.add_parser("storyboard", help="generate cheap shot-by-shot storyboard artifact before render")
    storyboard_parser.add_argument("--ticket", default="local", help="ticket id for artifact paths")
    storyboard_parser.add_argument("--round", type=int, default=1, help="storyboard round number")
    storyboard_parser.add_argument("--feedback-note", default=None, help="optional feedback note applied to this board")

    assert_parser = sub.add_parser("assert", help="validate artifacts")
    assert_parser.add_argument("--video", type=path_arg, default=VIDEO_PATH, help="video path to validate")
    assert_parser.add_argument("--fps", type=int, default=FPS, help="expected fps")
    assert_parser.add_argument("--frames", type=int, default=FRAME_COUNT, help="expected encoded frame count")

    sub.add_parser("all", help="assets+render+assert")
    sub.add_parser("clean", help="remove output directory")

    start_parser = sub.add_parser("workflow-start", help="start a VID ticket and pause at storyboard checkpoint")
    start_parser.add_argument("--ticket", required=True, help="ticket id to checkpoint")
    start_parser.add_argument("--force", action="store_true", help="replace existing local ticket state")

    feedback_parser = sub.add_parser("workflow-feedback", help="resume same awaiting_feedback ticket with a human comment")
    feedback_parser.add_argument("--ticket", required=True, help="ticket id to resume")
    feedback_parser.add_argument("--comment", required=True, help="human feedback/comment body")

    status_parser = sub.add_parser("workflow-status", help="print local checkpoint state for a ticket")
    status_parser.add_argument("--ticket", required=True, help="ticket id")

    sub.add_parser("smoke-review", help="run storyboard -> approve -> rough cut -> feedback -> revised cut smoke loop")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "assets":
        generate_assets()
    elif args.command == "render":
        render_clip(fps=args.fps, video_path=args.output, frame_dir=args.frames_dir, validation_path=args.validation, title=args.title, note=args.note)
    elif args.command == "draft":
        render_clip(
            fps=DRAFT_FPS,
            video_path=args.output,
            frame_dir=OUTPUT_DIR / "draft_frames",
            validation_path=OUTPUT_DIR / "draft_validation_summary.json",
            title=f"ROUGH CUT — {DRAFT_FPS}fps review draft",
        )
    elif args.command == "storyboard":
        if not META_PATH.exists():
            generate_assets()
        generate_storyboard(ticket_id=args.ticket, round_number=args.round, feedback_note=args.feedback_note)
    elif args.command == "assert":
        run_assertions(args.video, expected_fps=args.fps, expected_frames=args.frames)
    elif args.command == "all":
        generate_assets()
        render_clip()
        run_assertions()
    elif args.command == "clean":
        clean_outputs()
    elif args.command == "workflow-start":
        start_workflow_ticket(args.ticket, force=args.force)
    elif args.command == "workflow-feedback":
        handle_feedback(args.ticket, args.comment)
    elif args.command == "workflow-status":
        workflow_status(args.ticket)
    elif args.command == "smoke-review":
        smoke_review_loop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
