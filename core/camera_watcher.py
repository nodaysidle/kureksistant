"""
core/camera_watcher.py — Local RTSP vehicle watcher for Kurek.

Pulls periodic single frames via ffmpeg from a local EZVIZ/RTSP camera and runs
a lightweight YOLOv8n ONNX detector (CPU via onnxruntime) restricted to vehicle
classes inside a configurable Region of Interest (ROI), ignoring cats, indoor
motion, distant neighbor vehicles, and static parked cars.

On vehicle arrival (novel vehicle confirmed across consecutive frames with
motion and geometry validation), emits:
  1. Desktop notification (notify-send) with the captured JPEG snapshot
  2. Spoken announcement via core.tts.announce (never cuts active speech)
  3. An alert event in the in-memory ring buffer for Kurek Remote (/remote/alerts)
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import wave
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
from PIL import Image

VEHICLE_CLASSES: dict[int, str] = {
    2: "car",
    3: "motorcycle",
    5: "bus",
    7: "truck",
}

OCCLUDER_CLASSES: dict[int, str] = {
    0: "person",
    15: "cat",
}

_VALID_VEHICLE_LABELS: frozenset[str] = frozenset(VEHICLE_CLASSES.values())
_DEFAULT_ALERT_CLASSES: tuple[str, ...] = ("car", "truck", "bus")
_VALID_OWNER_CAR_MODES: frozenset[str] = frozenset({"quiet", "normal", "ignore"})
VISION_MODEL_FALLBACKS: tuple[str, ...] = (
    "gemini-flash-lite-latest",
    "gemini-3.5-flash-lite",
)
_VISION_TIMEOUT_MS = 12_000
_REJECTION_LOG_INTERVAL_S = 15.0
_SINK_VOL_LOCK = threading.Lock()

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "kurek" / "camera.json"
DEFAULT_PREFERRED_MODEL = "yolo11s.onnx"
DEFAULT_FALLBACK_MODEL = "yolov8n.onnx"
DEFAULT_MODEL_PATH = Path.home() / ".local" / "share" / "kurek" / "models" / DEFAULT_FALLBACK_MODEL
DEFAULT_SNAPSHOT_PATH = Path.home() / ".cache" / "kurek" / "camera_latest.jpg"
DEFAULT_DOORCAM_DIR = Path.home() / "Downloads" / "KUREK" / "doorcam"
ICON_PATH = Path.home() / ".local" / "share" / "icons" / "kurek.png"

BBox = tuple[float, float, float, float]


def resolve_model_path(
    model_path: str | None = None,
    model_name: str | None = None,
    *,
    models_dir: Path | None = None,
) -> Path:
    """Resolve YOLO ONNX path: explicit model_name > model_path > yolo11s.onnx > yolov8n.onnx."""
    mdir = (
        models_dir
        if models_dir is not None
        else (Path.home() / ".local" / "share" / "kurek" / "models")
    )
    raw_name = (model_name or "").strip()
    if raw_name:
        if "/" in raw_name or raw_name.startswith("~"):
            return Path(raw_name).expanduser()
        if not raw_name.endswith(".onnx"):
            raw_name = f"{raw_name}.onnx"
        return mdir / raw_name
    raw_path = (model_path or "").strip()
    if raw_path:
        return Path(raw_path).expanduser()
    preferred = mdir / DEFAULT_PREFERRED_MODEL
    if preferred.exists():
        return preferred
    return mdir / DEFAULT_FALLBACK_MODEL


@dataclass
class CameraConfig:
    enabled: bool = False
    name: str = "Entrance"
    rtsp_url: str = ""
    roi: BBox | None = (0.14, 0.15, 0.72, 0.88)
    poll_seconds: float = 2.0
    confidence: float = 0.42
    clear_confidence: float = 0.25
    confirm_frames: int = 2
    clear_frames: int = 3
    cooldown_seconds: float = 60.0
    min_box_area: float = 0.04
    max_box_area: float = 0.90
    min_full_area: float = 0.04
    min_aspect_ratio: float = 0.45
    max_aspect_ratio: float = 3.5
    min_bottom_y: float = 0.0
    exclude_zones: list[BBox] = field(default_factory=list)
    nms_iou: float = 0.45
    stationary_iou: float = 0.40
    stationary_clear_seconds: float = 120.0
    stationary_ttl_seconds: float = 1800.0
    motion_threshold: float = 8.0
    interframe_motion_threshold: float = 0.0
    startup_baseline_frames: int = 0
    entry_direction: str = "any"
    min_move_x: float = 0.015
    entry_x_max: float = 0.45
    allow_stationary_entry: bool = True
    vision_verify: bool = False
    vision_models: list[str] = field(default_factory=lambda: list(VISION_MODEL_FALLBACKS))
    owner_vehicles: list[str] = field(default_factory=list)
    owner_vehicle_images: list[str] = field(default_factory=list)
    owner_car_mode: str = "quiet"
    alert_classes: list[str] = field(default_factory=lambda: list(_DEFAULT_ALERT_CLASSES))
    speak_on_pc: bool = True
    unknown_car_sound_enabled: bool = True
    unknown_car_sound_path: str = ""
    unknown_car_sound_volume: int = 145
    unknown_car_min_sink_volume: int = 75
    model_path: str = ""
    model_name: str = ""
    intra_op_threads: int = 4
    active_start: str | None = None
    active_end: str | None = None
    active_timezone: str = "Europe/Ljubljana"


def _parse_hhmm(raw: str | None) -> tuple[int, int, int] | None:
    """Parse 'HH:MM' or 'HH:MM:SS' into (hour, minute, second), or None if unset/invalid."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    parts = s.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    return (hour, minute, second)


def _resolve_timezone(tz_name: str | None) -> ZoneInfo:
    name = (tz_name or "").strip() or "Europe/Ljubljana"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Europe/Ljubljana")


def _to_local_dt(tz: ZoneInfo, now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def is_within_active_window(cfg: CameraConfig | None, now: datetime | None = None) -> bool:
    """True when `now` falls in [active_start, active_end) in `cfg.active_timezone`.

    Supports both daytime ranges (e.g. 08:00-17:00) and overnight wrap-around
    ranges (e.g. 22:00-06:00). When either bound is unset/invalid, returns True.
    """
    if cfg is None:
        return True
    start_hms = _parse_hhmm(cfg.active_start)
    end_hms = _parse_hhmm(cfg.active_end)
    if start_hms is None or end_hms is None:
        return True
    start_sec = start_hms[0] * 3600 + start_hms[1] * 60 + start_hms[2]
    end_sec = end_hms[0] * 3600 + end_hms[1] * 60 + end_hms[2]
    if start_sec == end_sec:
        return True
    tz = _resolve_timezone(cfg.active_timezone)
    local_dt = _to_local_dt(tz, now)
    cur_sec = local_dt.hour * 3600 + local_dt.minute * 60 + local_dt.second
    if start_sec < end_sec:
        return start_sec <= cur_sec < end_sec
    return cur_sec >= start_sec or cur_sec < end_sec


def seconds_until_active_window(
    cfg: CameraConfig | None,
    now: datetime | None = None,
    max_sleep: float = 30.0,
) -> float:
    """Seconds to sleep before re-checking/entering the active window, capped at `max_sleep`."""
    if cfg is None or is_within_active_window(cfg, now):
        return 0.0
    start_hms = _parse_hhmm(cfg.active_start)
    if start_hms is None:
        return 0.0
    tz = _resolve_timezone(cfg.active_timezone)
    local_dt = _to_local_dt(tz, now)
    target_time = dtime(start_hms[0], start_hms[1], start_hms[2])
    candidate = datetime.combine(local_dt.date(), target_time, tzinfo=tz)
    if candidate.timestamp() <= local_dt.timestamp():
        candidate = datetime.combine(
            local_dt.date() + timedelta(days=1), target_time, tzinfo=tz
        )
    delta = candidate.timestamp() - local_dt.timestamp()
    return min(max_sleep, max(0.5, delta))


def get_camera_config_path() -> Path:
    override = os.environ.get("KUREK_CAMERA_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_CONFIG_PATH


def _parse_bbox(raw: Any) -> BBox | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
        except (TypeError, ValueError):
            return None
    return None


def load_camera_config(path: Path | None = None) -> CameraConfig | None:
    cfg_path = path or get_camera_config_path()
    if not cfg_path.exists():
        return None
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[CameraWatcher] Failed to read {cfg_path}: {exc}", flush=True)
        return None
    if not isinstance(raw, dict):
        return None
    roi = _parse_bbox(raw.get("roi"))
    exclude_zones: list[BBox] = []
    raw_zones = raw.get("exclude_zones")
    if isinstance(raw_zones, list):
        for item in raw_zones:
            parsed = _parse_bbox(item)
            if parsed is not None:
                exclude_zones.append(parsed)

    conf = float(raw.get("confidence", 0.42))
    clear_conf = float(raw.get("clear_confidence", min(0.25, conf)))
    entry_dir = str(raw.get("entry_direction", "any")).strip().lower()
    if entry_dir not in {"any", "left_to_right", "right_to_left"}:
        entry_dir = "any"

    raw_alert_classes = raw.get("alert_classes")
    alert_classes: list[str] = []
    if isinstance(raw_alert_classes, list):
        for item in raw_alert_classes:
            cls_name = str(item).strip().lower()
            if cls_name in _VALID_VEHICLE_LABELS and cls_name not in alert_classes:
                alert_classes.append(cls_name)
    if not alert_classes:
        alert_classes = list(_DEFAULT_ALERT_CLASSES)

    owner_vehicles: list[str] = []
    raw_owner_vehicles = raw.get("owner_vehicles")
    if isinstance(raw_owner_vehicles, list):
        owner_vehicles = [str(v).strip() for v in raw_owner_vehicles if str(v).strip()]

    owner_vehicle_images: list[str] = []
    raw_owner_images = raw.get("owner_vehicle_images")
    if isinstance(raw_owner_images, list):
        owner_vehicle_images = [
            str(Path(str(p).strip()).expanduser())
            for p in raw_owner_images
            if str(p).strip()
        ]

    owner_car_mode = str(raw.get("owner_car_mode", "quiet")).strip().lower()
    if owner_car_mode not in _VALID_OWNER_CAR_MODES:
        owner_car_mode = "quiet"

    raw_vision_models = raw.get("vision_models")
    vision_models: list[str] = []
    if isinstance(raw_vision_models, list):
        vision_models = [str(m).strip() for m in raw_vision_models if str(m).strip()]
    if not vision_models:
        vision_models = list(VISION_MODEL_FALLBACKS)

    raw_model_name = str(raw.get("model_name", "") or "").strip()
    raw_model_path = str(raw.get("model_path", "") or "").strip()
    resolved_model_path = (
        str(resolve_model_path(raw_model_path, raw_model_name))
        if (raw_model_name or raw_model_path)
        else ""
    )
    cpu_cap = max(1, min(os.cpu_count() or 4, 8))
    intra_op_threads = max(1, min(cpu_cap, int(raw.get("intra_op_threads", 4))))

    raw_sound_path = str(raw.get("unknown_car_sound_path", "") or "").strip()
    sound_path = str(Path(raw_sound_path).expanduser()) if raw_sound_path else ""

    return CameraConfig(
        enabled=bool(raw.get("enabled", False)),
        name=str(raw.get("name", "Entrance")),
        rtsp_url=str(raw.get("rtsp_url", "")).strip(),
        roi=roi,
        poll_seconds=max(0.5, float(raw.get("poll_seconds", 2.0))),
        confidence=conf,
        clear_confidence=max(0.05, min(conf, clear_conf)),
        confirm_frames=max(1, int(raw.get("confirm_frames", 2))),
        clear_frames=max(1, int(raw.get("clear_frames", 3))),
        cooldown_seconds=max(5.0, float(raw.get("cooldown_seconds", 60.0))),
        min_box_area=max(0.0, float(raw.get("min_box_area", 0.04))),
        max_box_area=min(1.0, float(raw.get("max_box_area", 0.90))),
        min_full_area=max(0.0, min(1.0, float(raw.get("min_full_area", 0.04)))),
        min_aspect_ratio=max(0.0, float(raw.get("min_aspect_ratio", 0.45))),
        max_aspect_ratio=max(0.1, float(raw.get("max_aspect_ratio", 3.5))),
        min_bottom_y=max(0.0, min(1.0, float(raw.get("min_bottom_y", 0.0)))),
        exclude_zones=exclude_zones,
        nms_iou=max(0.05, min(0.95, float(raw.get("nms_iou", 0.45)))),
        stationary_iou=max(0.05, min(0.95, float(raw.get("stationary_iou", 0.40)))),
        stationary_clear_seconds=max(
            0.0, float(raw.get("stationary_clear_seconds", 120.0))
        ),
        stationary_ttl_seconds=max(
            0.0, float(raw.get("stationary_ttl_seconds", 1800.0))
        ),
        motion_threshold=max(0.0, float(raw.get("motion_threshold", 8.0))),
        interframe_motion_threshold=max(
            0.0, float(raw.get("interframe_motion_threshold", 0.0))
        ),
        startup_baseline_frames=max(0, int(raw.get("startup_baseline_frames", 0))),
        entry_direction=entry_dir,
        min_move_x=max(0.0, float(raw.get("min_move_x", 0.015))),
        entry_x_max=max(0.0, min(1.0, float(raw.get("entry_x_max", 0.45)))),
        allow_stationary_entry=bool(raw.get("allow_stationary_entry", True)),
        vision_verify=bool(raw.get("vision_verify", False)),
        vision_models=vision_models,
        owner_vehicles=owner_vehicles,
        owner_vehicle_images=owner_vehicle_images,
        owner_car_mode=owner_car_mode,
        alert_classes=alert_classes,
        speak_on_pc=bool(raw.get("speak_on_pc", True)),
        unknown_car_sound_enabled=bool(raw.get("unknown_car_sound_enabled", True)),
        unknown_car_sound_path=sound_path,
        unknown_car_sound_volume=max(
            10, min(200, int(raw.get("unknown_car_sound_volume", 145)))
        ),
        unknown_car_min_sink_volume=max(
            0, min(100, int(raw.get("unknown_car_min_sink_volume", 75)))
        ),
        model_path=resolved_model_path,
        model_name=raw_model_name,
        intra_op_threads=intra_op_threads,
        active_start=(
            str(raw["active_start"]).strip()
            if raw.get("active_start") not in (None, "")
            else None
        ),
        active_end=(
            str(raw["active_end"]).strip()
            if raw.get("active_end") not in (None, "")
            else None
        ),
        active_timezone=str(raw.get("active_timezone") or "Europe/Ljubljana").strip(),
    )


def capture_rtsp_frame(rtsp_url: str, timeout: float = 6.0) -> bytes | None:
    """Grabs a single JPEG frame from an RTSP stream over TCP using ffmpeg."""
    if not rtsp_url or not shutil.which("ffmpeg"):
        return None
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-rtsp_transport",
        "tcp",
        "-i",
        rtsp_url,
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        "4",
        "-",
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode == 0 and res.stdout.startswith(b"\xff\xd8"):
            return res.stdout
    except Exception:
        return None
    return None


def _crop_roi_with_bounds(
    img: Image.Image, roi: BBox | None
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    w, h = img.size
    if roi is None:
        return img, (0, 0, w, h)
    x1, y1, x2, y2 = roi
    left = max(0, min(w - 1, int(w * x1)))
    top = max(0, min(h - 1, int(h * y1)))
    right = max(left + 1, min(w, int(w * x2)))
    bottom = max(top + 1, min(h, int(h * y2)))
    return img.crop((left, top, right, bottom)), (left, top, right, bottom)


def _crop_roi(img: Image.Image, roi: BBox | None) -> Image.Image:
    cropped, _ = _crop_roi_with_bounds(img, roi)
    return cropped


def _preprocess_yolo_with_meta(
    img: Image.Image, size: int = 640
) -> tuple[np.ndarray, float, int, int]:
    orig_w, orig_h = img.size
    scale = min(size / orig_w, size / orig_h)
    nw, nh = max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))
    pad_x = (size - nw) // 2
    pad_y = (size - nh) // 2
    resized = img.resize((nw, nh), Image.Resampling.BILINEAR)
    canvas = Image.new("RGB", (size, size), (114, 114, 114))
    canvas.paste(resized, (pad_x, pad_y))
    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    return np.transpose(arr, (2, 0, 1))[None, ...], scale, pad_x, pad_y


def _preprocess_yolo(img: Image.Image, size: int = 640) -> np.ndarray:
    tensor, _, _, _ = _preprocess_yolo_with_meta(img, size=size)
    return tensor


def _box_iou(a: BBox, b: BBox) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def _box_iomin(a: BBox, b: BBox) -> float:
    """Intersection divided by the smaller box's area (handles partial occlusion)."""
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    min_area = min(area_a, area_b)
    return inter / min_area if min_area > 0.0 else 0.0


def _box_area(box: BBox) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _boxes_match(
    cand: BBox, stationary: BBox, iou_thresh: float = 0.40, iomin_thresh: float = 0.75
) -> bool:
    """Matches a candidate detection against a remembered stationary vehicle box.

    Rejects matches when the candidate is significantly larger or closer to the
    camera than the parked vehicle (e.g. a foreground visitor passing in front
    of a parked car). Only uses IoMin containment when the candidate is at most
    1.2x the stationary box's area (handles partial pillar/cat occlusion).
    """
    area_cand = _box_area(cand)
    area_stat = _box_area(stationary)
    if area_stat > 0.0:
        if area_cand > area_stat * 1.6 or (cand[3] - stationary[3]) > 0.10:
            return False
    if _box_iou(cand, stationary) >= iou_thresh:
        return True
    if area_stat > 0.0 and area_cand <= area_stat * 1.2:
        return _box_iomin(cand, stationary) >= iomin_thresh
    return False


def _entry_direction_ok(
    first: BBox | None,
    last: BBox | None,
    direction: str,
    min_move_x: float,
    entry_x_max: float,
    allow_stationary_entry: bool = False,
) -> bool:
    if direction == "any" or first is None or last is None:
        return True
    first_cx = (first[0] + first[2]) * 0.5
    last_cx = (last[0] + last[2]) * 0.5
    dx = last_cx - first_cx
    if direction == "left_to_right":
        if dx >= min_move_x:
            return True
        if allow_stationary_entry and dx > -min_move_x:
            return first[0] <= entry_x_max
        return False
    if direction == "right_to_left":
        if dx <= -min_move_x:
            return True
        if allow_stationary_entry and dx < min_move_x:
            return first[2] >= (1.0 - entry_x_max)
        return False
    return True


def _coerce_bool(val: Any, default: bool) -> bool:
    """Coerce JSON booleans cleanly, including stringified 'true'/'false'/'1'/'0'."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"true", "yes", "1"}:
            return True
        if low in {"false", "no", "0", ""}:
            return False
    return default


def _parse_vision_json(raw_text: str) -> dict[str, Any] | None:
    """Extract a JSON object from a Gemini Vision reply (handles optional code fences)."""
    text = (raw_text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2:
            text = "\n".join(
                line for line in lines if not line.strip().startswith("```")
            ).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _crop_vehicle_jpeg(jpeg_bytes: bytes, vehicle_bbox: BBox) -> bytes | None:
    """Return a padded JPEG crop around `vehicle_bbox` for sharper VLM inspection."""
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            x1, y1, x2, y2 = vehicle_bbox
            pad_x = max(0.03, (x2 - x1) * 0.15)
            pad_y = max(0.03, (y2 - y1) * 0.15)
            left = max(0, int((x1 - pad_x) * w))
            top = max(0, int((y1 - pad_y) * h))
            right = min(w, int((x2 + pad_x) * w))
            bottom = min(h, int((y2 + pad_y) * h))
            if right - left < 16 or bottom - top < 16:
                return None
            crop = rgb.crop((left, top, right, bottom))
            crop.thumbnail((512, 512), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            crop.save(buf, format="JPEG", quality=82)
            return buf.getvalue()
    except (OSError, ValueError):
        return None


def _load_reference_jpeg(path_str: str) -> bytes | None:
    p = Path(path_str).expanduser()
    if not p.is_file():
        return None
    try:
        with Image.open(p) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((640, 480), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=78)
            return buf.getvalue()
    except (OSError, ValueError):
        return None


def _classify_arrival_with_vision(
    jpeg_bytes: bytes,
    camera_name: str = "Entrance",
    *,
    owner_vehicles: Sequence[str] = (),
    owner_vehicle_images: Sequence[str] = (),
    vehicle_bbox: BBox | None = None,
    models: Sequence[str] = VISION_MODEL_FALLBACKS,
) -> dict[str, Any]:
    """Classify an arrival snapshot via Gemini Vision; fails open as an unknown vehicle."""
    fail_open = {
        "is_vehicle": True,
        "is_owner_car": False,
        "vehicle_description": "",
        "people_count": 0,
        "source": "fail_open",
    }
    if not jpeg_bytes:
        return fail_open
    try:
        from actions.screen_vision import _get_gemini_api_key

        api_key = _get_gemini_api_key()
        if not api_key:
            return fail_open
        from google import genai
        from google.genai import types

        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((1024, 576), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=80)
            resized_bytes = buf.getvalue()

        has_owner_profile = bool(owner_vehicles)
        contents: list[Any] = [
            types.Part.from_text(text="LIVE CAMERA FRAME:"),
            types.Part.from_bytes(data=resized_bytes, mime_type="image/jpeg"),
        ]
        if vehicle_bbox is not None:
            crop_bytes = _crop_vehicle_jpeg(jpeg_bytes, vehicle_bbox)
            if crop_bytes:
                contents.append(types.Part.from_text(text="ZOOMED VEHICLE CROP:"))
                contents.append(
                    types.Part.from_bytes(data=crop_bytes, mime_type="image/jpeg")
                )

        loaded_refs = 0
        for ref_path in owner_vehicle_images[:4]:
            ref_bytes = _load_reference_jpeg(ref_path)
            if ref_bytes:
                loaded_refs += 1
                has_owner_profile = True
                contents.append(
                    types.Part.from_text(
                        text=f"REFERENCE PHOTO #{loaded_refs} OF THE OWNER'S CAR:"
                    )
                )
                contents.append(
                    types.Part.from_bytes(data=ref_bytes, mime_type="image/jpeg")
                )

        owner_lines = ""
        if owner_vehicles:
            joined = "; ".join(owner_vehicles)
            owner_lines += f"Owner's vehicle description(s): {joined}. "
        if loaded_refs > 0:
            owner_lines += (
                f"Compare the arriving vehicle against the {loaded_refs} reference photo(s) "
                "of the owner's car provided above. "
            )
        if not has_owner_profile:
            owner_lines = (
                "No owner vehicle profile or reference photos are configured, so always "
                "set is_owner_car to false. "
            )

        prompt = (
            f"Inspect the '{camera_name}' entrance camera frame. "
            "Determine whether a real vehicle (car/SUV/van/truck) is present in the "
            "courtyard/entrance area (ignore tiny distant cars behind the stone wall, "
            "indoor reflections, or cats). "
            f"{owner_lines}"
            "If unsure whether the vehicle belongs to the owner, set is_owner_car to false. "
            "Count any people visible near or exiting the arriving vehicle in people_count (0 if none). "
            "Reply strictly with a single JSON object and nothing else: "
            '{"is_vehicle": true/false, "is_owner_car": true/false, '
            '"vehicle_description": "short color+make/type e.g. black Audi A3 hatchback", '
            '"people_count": 0}'
        )
        contents.append(types.Part.from_text(text=prompt))

        client = genai.Client(
            api_key=api_key, http_options={"timeout": _VISION_TIMEOUT_MS}
        )
        model_chain = [m for m in models if m] or list(VISION_MODEL_FALLBACKS)
        last_err: Exception | None = None
        for model_name in model_chain:
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                )
                parsed = _parse_vision_json(resp.text or "")
                if parsed is None:
                    raw_upper = (resp.text or "").strip().upper()
                    if raw_upper.startswith("NO"):
                        return {
                            "is_vehicle": False,
                            "is_owner_car": False,
                            "vehicle_description": "",
                            "people_count": 0,
                            "source": "vision",
                        }
                    last_err = ValueError(f"Unparseable vision reply from {model_name}")
                    continue
                is_vehicle = _coerce_bool(parsed.get("is_vehicle"), True)
                is_owner = (
                    _coerce_bool(parsed.get("is_owner_car"), False)
                    and has_owner_profile
                )
                desc = str(parsed.get("vehicle_description", "") or "").strip()[:120]
                try:
                    people_count = max(0, int(parsed.get("people_count", 0) or 0))
                except (TypeError, ValueError):
                    people_count = 0
                return {
                    "is_vehicle": is_vehicle,
                    "is_owner_car": is_owner,
                    "vehicle_description": desc,
                    "people_count": people_count,
                    "source": "vision",
                }
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                last_err = exc
                continue
            except Exception as exc:  # google-genai APIError subclasses Exception
                last_err = exc
                continue
        if last_err is not None:
            print(
                f"[CameraWatcher] Vision classify skipped (fail-open): {last_err}",
                flush=True,
            )
        return fail_open
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        print(f"[CameraWatcher] Vision classify skipped (fail-open): {exc}", flush=True)
        return fail_open


def _verify_arrival_with_vision(jpeg_bytes: bytes, camera_name: str = "Entrance") -> bool:
    """Backward-compatible boolean wrapper around `_classify_arrival_with_vision`."""
    res = _classify_arrival_with_vision(jpeg_bytes, camera_name=camera_name)
    return bool(res.get("is_vehicle", True))


_DEFAULT_VERIFY_ARRIVAL_WITH_VISION = _verify_arrival_with_vision


def ensure_alert_sound_wav(path: Path | None = None) -> Path:
    """Synthesize and cache a hot-mastered (-1 dBFS) dual-tone triple-pulse alert WAV."""
    target = (
        path
        if path is not None
        else (Path.home() / ".cache" / "kurek" / "unknown_car_alert.wav")
    )
    try:
        if target.is_file() and target.stat().st_size > 100:
            return target
    except OSError:
        pass

    sample_rate = 44100
    pulse_s = 0.26
    gap_s = 0.11
    fade_samples = int(sample_rate * 0.008)
    freqs = [(880.0, 1320.0, 1760.0), (987.77, 1479.98, 1975.53), (1174.66, 1760.0, 2349.32)]
    chunks: list[np.ndarray] = []
    gap = np.zeros(int(sample_rate * gap_s), dtype=np.float32)

    for idx, (f1, f2, f3) in enumerate(freqs):
        n = int(sample_rate * pulse_s)
        t = np.arange(n, dtype=np.float32) / float(sample_rate)
        sig = (
            0.55 * np.sin(2.0 * np.pi * f1 * t)
            + 0.35 * np.sin(2.0 * np.pi * f2 * t)
            + 0.18 * np.sin(2.0 * np.pi * f3 * t)
        )
        # Gentle soft-clipping increases perceived RMS loudness without harsh aliasing
        sig = np.tanh(sig * 1.45)
        peak = float(np.max(np.abs(sig))) or 1.0
        sig = (sig / peak) * 0.891  # -1 dBFS
        if fade_samples > 0 and n > fade_samples * 2:
            ramp = np.linspace(0.0, 1.0, fade_samples, dtype=np.float32)
            sig[:fade_samples] *= ramp
            sig[-fade_samples:] *= ramp[::-1]
        chunks.append(sig)
        if idx < len(freqs) - 1:
            chunks.append(gap)

    waveform = np.concatenate(chunks)
    pcm16 = np.clip(np.round(waveform * 32767.0), -32768, 32767).astype("<i2")

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp.wav")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    tmp.replace(target)
    return target


def _get_default_sink_audio_state() -> tuple[int | None, bool]:
    """Return (volume_pct, is_muted) for PipeWire/PulseAudio @DEFAULT_SINK@ via pactl.

    Fails safe (returns ``(None, True)``) if ``pactl get-sink-mute`` fails so we never
    bump volume when mute status is unknown, and takes the max channel percentage on
    multi-channel sinks.
    """
    if not shutil.which("pactl"):
        return None, True
    try:
        mute_res = subprocess.run(
            ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if mute_res.returncode != 0:
            return None, True
        is_muted = "yes" in (mute_res.stdout or "").lower()
        vol_res = subprocess.run(
            ["pactl", "get-sink-volume", "@DEFAULT_SINK@"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if vol_res.returncode != 0:
            return None, is_muted
        pcts = [int(v) for v in re.findall(r"(\d+)%", vol_res.stdout or "")]
        return (max(pcts) if pcts else None), is_muted
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, True


def _set_default_sink_volume(pct: int) -> bool:
    if not shutil.which("pactl"):
        return False
    clamped = max(0, min(100, int(pct)))
    try:
        res = subprocess.run(
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{clamped}%"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _build_alert_sound_command(wav_path: Path, volume: int) -> list[str] | None:
    vol = max(10, min(200, int(volume)))
    if shutil.which("mpv"):
        return [
            "mpv",
            "--no-video",
            "--really-quiet",
            "--ao=pipewire",
            "--load-scripts=no",
            "--volume-max=200",
            f"--volume={vol}",
            "--af=alimiter=limit=0.95",
            str(wav_path),
        ]
    if shutil.which("paplay"):
        pa_vol = max(0, min(131072, int(round(65536 * vol / 100.0))))
        return ["paplay", f"--volume={pa_vol}", str(wav_path)]
    if shutil.which("pw-play"):
        pw_vol = max(0.0, min(1.0, vol / 100.0))
        return ["pw-play", "--media-role=Alert", f"--volume={pw_vol:.3f}", str(wav_path)]
    if shutil.which("aplay"):
        return ["aplay", "-q", str(wav_path)]
    return None


def _play_alert_sound_sync(
    wav_path: Path, volume: int = 145, min_sink_volume: int = 75
) -> bool:
    cmd = _build_alert_sound_command(wav_path, volume=volume)
    if cmd is None:
        return False
    restore_vol: int | None = None
    floor = max(0, min(100, int(min_sink_volume)))
    if floor > 0:
        with _SINK_VOL_LOCK:
            cur_vol, is_muted = _get_default_sink_audio_state()
            if not is_muted and cur_vol is not None and cur_vol < floor:
                if _set_default_sink_volume(floor):
                    restore_vol = cur_vol
            try:
                res = subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
                return res.returncode == 0
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"[CameraWatcher] Alert sound playback error: {exc}", flush=True)
                return False
            finally:
                if restore_vol is not None:
                    _set_default_sink_volume(restore_vol)
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[CameraWatcher] Alert sound playback error: {exc}", flush=True)
        return False


def play_unknown_car_alert_sound(
    *,
    sound_path: str = "",
    volume: int = 145,
    min_sink_volume: int = 75,
    async_play: bool = True,
) -> bool:
    """Play a distinct loud alert sound on a dedicated PipeWire stream (never via mpv_sink)."""
    if os.environ.get("KUREK_DISABLE_ALERT_SOUND", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        return False
    try:
        custom = Path(sound_path).expanduser() if sound_path.strip() else None
        if custom is not None and custom.is_file():
            wav_path = custom
        else:
            wav_path = ensure_alert_sound_wav()
    except (OSError, ValueError) as exc:
        print(f"[CameraWatcher] Alert sound preparation error: {exc}", flush=True)
        return False

    if not async_play:
        return _play_alert_sound_sync(
            wav_path, volume=volume, min_sink_volume=min_sink_volume
        )

    thread = threading.Thread(
        target=_play_alert_sound_sync,
        args=(wav_path, volume, min_sink_volume),
        name="kurek-camera-alert-sound",
        daemon=True,
    )
    thread.start()
    return True


def _point_in_box(x: float, y: float, box: BBox) -> bool:
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def _nms_indices(
    boxes: Sequence[BBox], scores: Sequence[float], iou_thresh: float
) -> list[int]:
    order = sorted(range(len(boxes)), key=lambda i: scores[i], reverse=True)
    kept: list[int] = []
    for idx in order:
        box = boxes[idx]
        if all(_box_iou(box, boxes[k]) < iou_thresh for k in kept):
            kept.append(idx)
    return kept


def _frame_to_gray_small(
    jpeg_bytes: bytes, size: tuple[int, int] = (160, 90)
) -> np.ndarray | None:
    try:
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            gray = img.convert("L").resize(size, Image.Resampling.BILINEAR)
            return np.asarray(gray, dtype=np.float32)
    except Exception:
        return None


def _bbox_motion_diff(
    cur: np.ndarray, ref: np.ndarray, full_bbox: BBox
) -> float:
    h, w = cur.shape
    x1 = max(0, min(w - 1, int(round(full_bbox[0] * w))))
    y1 = max(0, min(h - 1, int(round(full_bbox[1] * h))))
    x2 = max(x1 + 1, min(w, int(round(full_bbox[2] * w))))
    y2 = max(y1 + 1, min(h, int(round(full_bbox[3] * h))))
    patch_cur = cur[y1:y2, x1:x2]
    patch_ref = ref[y1:y2, x1:x2]
    if patch_cur.size == 0:
        return 0.0
    return float(np.mean(np.abs(patch_cur - patch_ref)))


def _infer_model_input_size(session: Any, default: int = 640) -> int:
    """Infer square input size from an ONNX session input shape, falling back to `default`."""
    try:
        inputs = session.get_inputs()
        if inputs:
            shape = getattr(inputs[0], "shape", None)
            if isinstance(shape, (list, tuple)) and len(shape) >= 4:
                dim = shape[2]
                if isinstance(dim, int) and dim >= 32:
                    return int(dim)
    except (AttributeError, IndexError, TypeError, ValueError):
        return default
    return default


def _decode_yolo_predictions(raw_output: Any) -> np.ndarray:
    """Validate and normalize raw YOLOv8/YOLO11 ONNX output into shape (N, 4 + num_classes)."""
    arr = np.asarray(raw_output)
    if arr.ndim != 3 or arr.shape[0] != 1:
        raise ValueError(
            f"Unsupported YOLO ONNX output shape {arr.shape}; "
            "expected (1, 84, N) raw export with nms=False"
        )
    mat = arr[0]
    d0, d1 = mat.shape
    min_cols = 4 + max(VEHICLE_CLASSES) + 1
    if min(d0, d1) <= 6:
        raise ValueError(
            f"Unsupported YOLO ONNX output shape {arr.shape}; "
            "NMS-baked/end-to-end exports are not supported, export with nms=False"
        )
    if d0 < d1 and d0 >= min_cols:
        return mat.T
    if d1 >= min_cols and d0 >= d1:
        return mat
    raise ValueError(
        f"Unsupported YOLO ONNX output shape {arr.shape}; "
        f"expected at least {min_cols} channels with nms=False"
    )


def _box_in_roi(
    full_bbox: BBox, roi: BBox | None
) -> tuple[bool, BBox, float]:
    """Post-inference ROI check returning (inside_roi, roi_relative_bbox, roi_area_fraction)."""
    if roi is None:
        return True, full_bbox, _box_area(full_bbox)
    ix1 = max(full_bbox[0], roi[0])
    iy1 = max(full_bbox[1], roi[1])
    ix2 = min(full_bbox[2], roi[2])
    iy2 = min(full_bbox[3], roi[3])
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter_area = iw * ih
    if inter_area <= 0.0:
        return False, (0.0, 0.0, 0.0, 0.0), 0.0
    full_area = _box_area(full_bbox)
    fcx = (full_bbox[0] + full_bbox[2]) * 0.5
    fcy = (full_bbox[1] + full_bbox[3]) * 0.5
    inside = (
        _point_in_box(fcx, fcy, roi)
        or _point_in_box(fcx, full_bbox[3], roi)
        or (full_area > 0.0 and (inter_area / full_area) >= 0.35)
    )
    rw = max(1e-6, roi[2] - roi[0])
    rh = max(1e-6, roi[3] - roi[1])
    roi_bbox: BBox = (
        max(0.0, min(1.0, (full_bbox[0] - roi[0]) / rw)),
        max(0.0, min(1.0, (full_bbox[1] - roi[1]) / rh)),
        max(0.0, min(1.0, (full_bbox[2] - roi[0]) / rw)),
        max(0.0, min(1.0, (full_bbox[3] - roi[1]) / rh)),
    )
    return inside, roi_bbox, _box_area(roi_bbox)


def _detect_with_occluders(
    jpeg_bytes: bytes,
    session: Any,
    roi: BBox | None = None,
    conf_thresh: float = 0.42,
    *,
    nms_iou: float = 0.45,
    min_box_area: float = 0.04,
    max_box_area: float = 0.90,
    min_full_area: float = 0.0,
    min_aspect_ratio: float = 0.45,
    max_aspect_ratio: float = 3.5,
    min_bottom_y: float = 0.0,
    exclude_zones: Sequence[BBox] | None = None,
    rejections: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Runs YOLO ONNX on the full frame and applies post-inference ROI & geometry filtering."""
    input_size = _infer_model_input_size(session, default=640)
    with Image.open(io.BytesIO(jpeg_bytes)) as raw_img:
        img = raw_img.convert("RGB")
        full_w, full_h = img.size
        inp_tensor, scale, pad_x, pad_y = _preprocess_yolo_with_meta(
            img, size=input_size
        )

    input_name = session.get_inputs()[0].name
    raw_output = session.run(None, {input_name: inp_tensor})[0]
    preds = _decode_yolo_predictions(raw_output)
    scores = preds[:, 4:]
    class_ids = np.argmax(scores, axis=1)
    confs = scores[np.arange(len(preds)), class_ids]
    probe_floor = (
        min(conf_thresh, max(0.15, conf_thresh * 0.5))
        if rejections is not None
        else conf_thresh
    )
    mask = confs >= probe_floor

    raw_boxes = preds[mask, :4]
    raw_cids = class_ids[mask]
    raw_confs = confs[mask]

    vehicle_candidates: list[dict[str, Any]] = []
    non_vehicle_boxes: list[tuple[BBox, float]] = []
    occluded = False
    dedup_rej: dict[tuple[str, str], dict[str, Any]] = {}

    def _rec_rej(reason: str, label: str, score: float, full_area: float, full_bbox: BBox) -> None:
        if rejections is None:
            return
        key = (reason, label)
        prev = dedup_rej.get(key)
        if prev is None or score > float(prev["conf"]):
            dedup_rej[key] = {
                "reason": reason,
                "label": label,
                "conf": round(score, 3),
                "area": round(full_area, 4),
                "bbox": [round(v, 3) for v in full_bbox],
            }

    def _flush_rej() -> None:
        if rejections is not None and dedup_rej:
            rejections.extend(
                sorted(dedup_rej.values(), key=lambda r: float(r["conf"]), reverse=True)
            )

    for box, cid, cf in zip(raw_boxes, raw_cids, raw_confs):
        cx, cy, bw, bh = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
        fx1 = max(0.0, min(float(full_w), (cx - bw / 2.0 - pad_x) / scale))
        fy1 = max(0.0, min(float(full_h), (cy - bh / 2.0 - pad_y) / scale))
        fx2 = max(0.0, min(float(full_w), (cx + bw / 2.0 - pad_x) / scale))
        fy2 = max(0.0, min(float(full_h), (cy + bh / 2.0 - pad_y) / scale))
        box_w = fx2 - fx1
        box_h = fy2 - fy1
        if box_w <= 0.0 or box_h <= 0.0:
            continue

        full_bbox: BBox = (
            fx1 / full_w,
            fy1 / full_h,
            fx2 / full_w,
            fy2 / full_h,
        )
        full_area = _box_area(full_bbox)
        score = float(cf)
        cid_int = int(cid)
        label = VEHICLE_CLASSES.get(cid_int)
        if label is None:
            if score >= conf_thresh:
                # People walking near/exiting a car must never suppress overlapping vehicle boxes;
                # non-person occluders (e.g. windowsill cats) still suppress false car hits.
                if cid_int != 0:
                    non_vehicle_boxes.append((full_bbox, score))
                if (
                    cid_int in OCCLUDER_CLASSES
                    and full_area >= 0.04
                    and score >= 0.35
                    and _box_in_roi(full_bbox, roi)[0]
                ):
                    occluded = True
            continue

        inside_roi, roi_bbox, area = _box_in_roi(full_bbox, roi)
        if score < conf_thresh:
            if inside_roi:
                _rec_rej("conf", label, score, full_area, full_bbox)
            continue
        if not inside_roi:
            _rec_rej("roi", label, score, full_area, full_bbox)
            continue

        aspect = box_w / box_h
        if area < min_box_area or area > max_box_area or full_area < min_full_area:
            _rec_rej("area", label, score, full_area, full_bbox)
            continue
        if aspect < min_aspect_ratio or aspect > max_aspect_ratio or full_bbox[3] < min_bottom_y:
            _rec_rej("geometry", label, score, full_area, full_bbox)
            continue
        if exclude_zones:
            fcx = (full_bbox[0] + full_bbox[2]) * 0.5
            fcy = (full_bbox[1] + full_bbox[3]) * 0.5
            if any(
                _point_in_box(fcx, fcy, zone) and _point_in_box(fcx, full_bbox[3], zone)
                for zone in exclude_zones
            ):
                _rec_rej("exclude_zone", label, score, full_area, full_bbox)
                continue

        vehicle_candidates.append(
            {
                "label": label,
                "confidence": round(score, 3),
                "_score": score,
                "bbox": [round(v, 4) for v in roi_bbox],
                "full_bbox": [round(v, 4) for v in full_bbox],
                "_full_bbox": full_bbox,
                "area": round(area, 4),
                "full_area": round(full_area, 4),
                "aspect": round(aspect, 3),
            }
        )

    if not vehicle_candidates:
        _flush_rej()
        return [], occluded

    # Suppress vehicle candidates heavily overlapped by a higher-confidence non-person box (e.g. cat)
    if non_vehicle_boxes:
        filtered: list[dict[str, Any]] = []
        for cand in vehicle_candidates:
            cbox = cand["_full_bbox"]
            cscore = cand["_score"]
            conflict = any(
                nv_score > cscore and _box_iou(cbox, nv_box) >= 0.55
                for nv_box, nv_score in non_vehicle_boxes
            )
            if conflict:
                _rec_rej("conflict", cand["label"], cscore, cand["full_area"], cbox)
            else:
                filtered.append(cand)
        vehicle_candidates = filtered

    if not vehicle_candidates:
        _flush_rej()
        return [], occluded

    _flush_rej()

    kept_idx = _nms_indices(
        [c["_full_bbox"] for c in vehicle_candidates],
        [c["_score"] for c in vehicle_candidates],
        iou_thresh=nms_iou,
    )

    results: list[dict[str, Any]] = []
    for i in kept_idx:
        c = vehicle_candidates[i]
        results.append(
            {
                "label": c["label"],
                "confidence": c["confidence"],
                "bbox": c["bbox"],
                "full_bbox": c["full_bbox"],
                "area": c["area"],
                "full_area": c["full_area"],
                "aspect": c["aspect"],
            }
        )
    return results, occluded


def detect_vehicles(
    jpeg_bytes: bytes,
    session: Any,
    roi: BBox | None = None,
    conf_thresh: float = 0.42,
    *,
    nms_iou: float = 0.45,
    min_box_area: float = 0.04,
    max_box_area: float = 0.90,
    min_full_area: float = 0.0,
    min_aspect_ratio: float = 0.45,
    max_aspect_ratio: float = 3.5,
    min_bottom_y: float = 0.0,
    exclude_zones: Sequence[BBox] | None = None,
) -> list[dict[str, Any]]:
    """Runs YOLO ONNX on a full JPEG frame and returns post-ROI, NMS-deduped vehicle hits."""
    hits, _ = _detect_with_occluders(
        jpeg_bytes,
        session,
        roi=roi,
        conf_thresh=conf_thresh,
        nms_iou=nms_iou,
        min_box_area=min_box_area,
        max_box_area=max_box_area,
        min_full_area=min_full_area,
        min_aspect_ratio=min_aspect_ratio,
        max_aspect_ratio=max_aspect_ratio,
        min_bottom_y=min_bottom_y,
        exclude_zones=exclude_zones,
    )
    return hits


@dataclass
class _StationaryBox:
    full_bbox: BBox
    last_seen_ts: float
    clear_frames: int = 0


@dataclass
class _ArrivalState:
    present: bool = False
    hit_streak: int = 0
    clear_streak: int = 0
    last_alert_ts: float = 0.0
    alerts: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=50))
    next_alert_id: int = 1
    frames_seen: int = 0
    stationary_boxes: list[_StationaryBox] = field(default_factory=list)
    reference_gray: np.ndarray | None = None
    prev_gray: np.ndarray | None = None
    streak_first_bbox: BBox | None = None
    streak_last_bbox: BBox | None = None


class CameraWatcher:
    """Background RTSP vehicle watcher with mute control and remote alert feed."""

    def __init__(
        self,
        config: CameraConfig | None = None,
        snapshot_path: Path | None = None,
        doorcam_dir: Path | None = None,
    ) -> None:
        self.config = config or load_camera_config()
        self.snapshot_path = snapshot_path or DEFAULT_SNAPSHOT_PATH
        self.doorcam_dir = doorcam_dir or DEFAULT_DOORCAM_DIR
        self._state_path = self.snapshot_path.with_name("camera_state.json")
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._session: Any = None
        self._mute_until: float = 0.0
        self._last_frame_ts: float = 0.0
        self._last_error: str = ""
        self._latest_jpeg: bytes | None = None
        self._last_state_save_ts: float = 0.0
        self._last_rejection_sig: tuple[str, ...] = ()
        self._last_rejection_log_ts: float = 0.0
        self._active_model_path: str = ""
        self._state = _ArrivalState()
        self._load_stationary_state()

    def _load_stationary_state(self, now: float | None = None) -> None:
        if not self._state_path.exists():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        items = raw.get("stationary_boxes")
        if not isinstance(items, list):
            return
        ts = time.time() if now is None else now
        ttl = self.config.stationary_ttl_seconds if self.config else 1800.0
        loaded: list[_StationaryBox] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            bbox = _parse_bbox(entry.get("full_bbox"))
            if bbox is None:
                continue
            try:
                last_seen = float(entry.get("last_seen_ts", 0.0))
            except (TypeError, ValueError):
                continue
            if ttl > 0.0 and (ts - last_seen) >= ttl:
                continue
            loaded.append(_StationaryBox(full_bbox=bbox, last_seen_ts=last_seen, clear_frames=0))
        self._state.stationary_boxes = loaded

    def _save_stationary_state(self, boxes: Sequence[_StationaryBox], ts: float) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "saved_at": ts,
                "stationary_boxes": [
                    {
                        "full_bbox": [round(v, 4) for v in b.full_bbox],
                        "last_seen_ts": b.last_seen_ts,
                    }
                    for b in boxes
                ],
            }
            tmp = self._state_path.with_suffix(".tmp.json")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self._state_path)
            self._last_state_save_ts = ts
        except Exception as exc:
            print(f"[CameraWatcher] State save error: {exc}", flush=True)

    def _ensure_session(self) -> Any:
        if self._session is not None:
            return self._session
        if not self.config:
            return None
        model_file = resolve_model_path(self.config.model_path, self.config.model_name)
        if not model_file.exists():
            if model_file.name == DEFAULT_PREFERRED_MODEL:
                fallback = model_file.with_name(DEFAULT_FALLBACK_MODEL)
                if fallback.exists():
                    print(
                        f"[CameraWatcher] Preferred model {model_file.name} not found; "
                        f"falling back to {fallback.name}",
                        flush=True,
                    )
                    model_file = fallback
        if not model_file.exists():
            self._last_error = f"ONNX model missing: {model_file}"
            return None
        import onnxruntime as ort

        cpu_cap = max(1, min(os.cpu_count() or 4, 8))
        threads = max(1, min(cpu_cap, int(self.config.intra_op_threads)))
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
        self._session = ort.InferenceSession(
            str(model_file), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._active_model_path = str(model_file)
        return self._session

    def _log_rejections(
        self, rejections: Sequence[dict[str, Any]], ts: float
    ) -> None:
        """Rate-limited, deduplicated structured logging for rejected vehicle detections."""
        if not rejections:
            self._last_rejection_sig = ()
            return
        bg_reasons = {"roi", "exclude_zone", "area", "geometry", "stationary"}
        deduped: dict[tuple[str, str], dict[str, Any]] = {}
        for item in rejections:
            key = (str(item.get("reason", "unknown")), str(item.get("label", "?")))
            try:
                conf = float(item.get("conf", 0.0) or 0.0)
            except (TypeError, ValueError):
                conf = 0.0
            prev = deduped.get(key)
            if prev is None or conf > float(prev.get("_sort_conf", -1.0)):
                entry = dict(item)
                entry["_sort_conf"] = conf
                deduped[key] = entry
        ordered = sorted(
            deduped.values(),
            key=lambda r: (
                1 if str(r.get("reason", "")) in bg_reasons else 0,
                -float(r.get("_sort_conf", 0.0)),
            ),
        )
        sig = tuple(sorted({str(r.get("reason", "unknown")) for r in ordered}))
        changed = sig != self._last_rejection_sig
        if not changed and (ts - self._last_rejection_log_ts) < _REJECTION_LOG_INTERVAL_S:
            return
        self._last_rejection_sig = sig
        self._last_rejection_log_ts = ts
        summary = ", ".join(
            f"reason={r.get('reason')} label={r.get('label', '?')} "
            f"conf={r.get('conf', '?')} area={r.get('area', '?')}"
            for r in ordered[:4]
        )
        extra = f" (+{len(ordered) - 4} more)" if len(ordered) > 4 else ""
        print(f"[CameraWatcher] Rejected vehicle(s): {summary}{extra}", flush=True)

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            if self.config is None:
                self.config = load_camera_config()
            if not self.config or not self.config.enabled or not self.config.rtsp_url:
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop, name="kurek-camera-watcher", daemon=True
            )
            self._thread.start()
            schedule_note = (
                f", schedule={self.config.active_start}-{self.config.active_end} {self.config.active_timezone}"
                if self.config.active_start and self.config.active_end
                else ""
            )
            print(
                f"[CameraWatcher] Started watching '{self.config.name}' "
                f"(poll={self.config.poll_seconds}s, conf={self.config.confidence}{schedule_note})",
                flush=True,
            )
            return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def mute(self, minutes: float = 60.0) -> float:
        until = time.time() + max(1.0, float(minutes)) * 60.0
        with self._lock:
            self._mute_until = until
        return until

    def unmute(self) -> None:
        with self._lock:
            self._mute_until = 0.0

    def is_muted(self, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        with self._lock:
            return ts < self._mute_until

    def status(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            muted_rem = max(0, int(self._mute_until - now))
            last_alert = self._state.alerts[-1] if self._state.alerts else None
            any_visible = self._state.present or any(
                b.clear_frames == 0 for b in self._state.stationary_boxes
            )
            return {
                "configured": self.config is not None and bool(self.config.rtsp_url),
                "running": self.is_running(),
                "in_active_window": is_within_active_window(self.config),
                "active_window": (
                    f"{self.config.active_start}-{self.config.active_end} {self.config.active_timezone}"
                    if self.config and self.config.active_start and self.config.active_end
                    else None
                ),
                "camera": self.config.name if self.config else "",
                "muted": muted_rem > 0,
                "muted_seconds_remaining": muted_rem,
                "vehicle_present": any_visible,
                "stationary_count": len(self._state.stationary_boxes),
                "last_frame_age_s": (
                    round(now - self._last_frame_ts, 1) if self._last_frame_ts else None
                ),
                "last_alert": last_alert,
                "last_error": self._last_error,
            }

    def get_alerts_since(self, since_id: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return [a for a in self._state.alerts if a["id"] > since_id]

    def get_latest_snapshot(self) -> bytes | None:
        with self._lock:
            if self._latest_jpeg:
                return self._latest_jpeg
        if self.snapshot_path.exists():
            try:
                return self.snapshot_path.read_bytes()
            except Exception:
                return None
        return None

    def trigger_test_alert(
        self,
        jpeg_bytes: bytes | None = None,
        message: str | None = None,
        speak: bool = True,
        play_sound: bool | None = None,
    ) -> dict[str, Any]:
        """Emits an alert/snapshot through both PC (doorcam) and remote phone alert paths."""
        ts = time.time()
        cam_name = self.config.name if self.config else "Entrance"
        with self._lock:
            st = self._state
            alert_id = max(st.next_alert_id, int(ts))
            alert = {
                "id": alert_id,
                "timestamp": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                "epoch": int(ts),
                "camera": cam_name,
                "label": "snapshot" if message else "car",
                "confidence": 1.0,
                "is_owner_car": False,
                "vehicle_description": "",
                "people_count": 0,
                "message": message or f"Test alert: Car detected at {cam_name}.",
                "has_snapshot": jpeg_bytes is not None,
            }
            st.next_alert_id = alert_id + 1
            st.alerts.append(alert)
            if jpeg_bytes is not None:
                self._latest_jpeg = jpeg_bytes
        self._emit_local_alert(
            alert,
            jpeg_bytes,
            speak_override=speak,
            play_sound_override=play_sound,
        )
        return alert

    def _detect_frame_with_occluders(
        self,
        jpeg_bytes: bytes,
        session: Any | None = None,
        rejections: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        cfg = self.config
        if cfg is None:
            return [], False
        sess = session if session is not None else self._ensure_session()
        if sess is None:
            return [], False
        floor_conf = min(cfg.confidence, cfg.clear_confidence)
        try:
            return _detect_with_occluders(
                jpeg_bytes,
                sess,
                roi=cfg.roi,
                conf_thresh=floor_conf,
                nms_iou=cfg.nms_iou,
                min_box_area=cfg.min_box_area,
                max_box_area=cfg.max_box_area,
                min_full_area=cfg.min_full_area,
                min_aspect_ratio=cfg.min_aspect_ratio,
                max_aspect_ratio=cfg.max_aspect_ratio,
                min_bottom_y=cfg.min_bottom_y,
                exclude_zones=cfg.exclude_zones,
                rejections=rejections,
            )
        except ValueError as exc:
            self._last_error = str(exc)
            print(f"[CameraWatcher] Detection error: {exc}", flush=True)
            return [], False

    def detect_frame(self, jpeg_bytes: bytes, session: Any | None = None) -> list[dict[str, Any]]:
        """Runs detect_vehicles with this watcher's full CameraConfig filters and hysteresis floor."""
        hits, _ = self._detect_frame_with_occluders(jpeg_bytes, session=session)
        return hits

    def process_frame(
        self,
        jpeg_bytes: bytes,
        session: Any | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """End-to-end single-frame detection + arrival state machine."""
        rejections: list[dict[str, Any]] = []
        hits, occluded = self._detect_frame_with_occluders(
            jpeg_bytes, session=session, rejections=rejections
        )
        return self.process_detections(
            hits,
            jpeg_bytes=jpeg_bytes,
            now=now,
            occluded=occluded,
            rejections=rejections,
        )

    def _update_reference_gray(
        self, st: _ArrivalState, gray: np.ndarray | None
    ) -> None:
        if gray is None:
            return
        if st.reference_gray is None or st.reference_gray.shape != gray.shape:
            st.reference_gray = gray.copy()
        else:
            st.reference_gray = 0.75 * st.reference_gray + 0.25 * gray

    @staticmethod
    def _format_arrival_message(
        label: str,
        camera_name: str,
        *,
        is_owner_car: bool,
        vehicle_description: str,
        people_count: int,
    ) -> str:
        people_suffix = ""
        if people_count == 1:
            people_suffix = " (1 person)"
        elif people_count > 1:
            people_suffix = f" ({people_count} people)"
        if is_owner_car:
            if vehicle_description:
                return f"Owner car ({vehicle_description}) detected at {camera_name}{people_suffix}."
            return f"Owner car detected at {camera_name}{people_suffix}."
        if vehicle_description:
            return f"Unknown {vehicle_description} detected at {camera_name}{people_suffix}."
        return f"{label.capitalize()} detected at {camera_name}{people_suffix}."

    @staticmethod
    def _format_spoken_message(alert: dict[str, Any]) -> str:
        cam_name = str(alert.get("camera", "Entrance"))
        is_owner = bool(alert.get("is_owner_car", False))
        desc = str(alert.get("vehicle_description", "") or "").strip()
        people = max(0, int(alert.get("people_count", 0) or 0))
        people_phrase = ""
        if people == 1:
            people_phrase = " with 1 person"
        elif people > 1:
            people_phrase = f" with {people} people"
        if is_owner:
            return f"Your car{people_phrase} at {cam_name}."
        if desc:
            return f"Unknown {desc}{people_phrase} at {cam_name}."
        label = str(alert.get("label", "car")).capitalize()
        return f"{label}{people_phrase} at {cam_name}."

    def process_detections(
        self,
        detections: list[dict[str, Any]],
        jpeg_bytes: bytes | None = None,
        now: float | None = None,
        *,
        occluded: bool = False,
        rejections: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Arrival state machine with hysteresis, stationary suppression, and motion gating."""
        cfg = self.config
        if cfg is None:
            return None
        ts = time.time() if now is None else now
        alert: dict[str, Any] | None = None
        rej_log: list[dict[str, Any]] = list(rejections) if rejections else []
        need_gray = jpeg_bytes is not None and (
            cfg.motion_threshold > 0.0 or cfg.interframe_motion_threshold > 0.0
        )
        cur_gray = _frame_to_gray_small(jpeg_bytes) if need_gray and jpeg_bytes is not None else None

        allowed_classes = {
            c.strip().lower()
            for c in (cfg.alert_classes or _DEFAULT_ALERT_CLASSES)
            if c.strip()
        }
        filtered_detections: list[dict[str, Any]] = []
        for det in detections:
            det_label = str(det.get("label", "")).strip().lower()
            if det_label in allowed_classes:
                filtered_detections.append(det)
            elif det_label:
                rej_log.append(
                    {
                        "reason": "class",
                        "label": det_label,
                        "conf": det.get("confidence", 0.0),
                        "area": det.get("full_area", 0.0),
                    }
                )
        detections = filtered_detections

        clear_floor = min(cfg.confidence, cfg.clear_confidence)
        present_hits = [
            d for d in detections if float(d.get("confidence", 0.0)) >= clear_floor
        ]
        spatial_hits = [
            (d, _parse_bbox(d.get("full_bbox")))
            for d in present_hits
            if _parse_bbox(d.get("full_bbox")) is not None
        ]

        pending_alert_info: tuple[str, Any, BBox | None] | None = None
        boxes_to_persist: list[_StationaryBox] | None = None

        with self._lock:
            st = self._state
            st.frames_seen += 1
            prev_gray = st.prev_gray

            # Startup baseline: seed already-parked vehicles without firing an alert
            if st.frames_seen <= cfg.startup_baseline_frames:
                added_any = False
                for _, bbox in spatial_hits:
                    assert bbox is not None
                    matched = False
                    for sbox in st.stationary_boxes:
                        if _boxes_match(bbox, sbox.full_bbox, iou_thresh=cfg.stationary_iou):
                            sbox.last_seen_ts = ts
                            sbox.clear_frames = 0
                            matched = True
                            break
                    if not matched:
                        st.stationary_boxes.append(
                            _StationaryBox(full_bbox=bbox, last_seen_ts=ts, clear_frames=0)
                        )
                        added_any = True
                if not occluded:
                    self._update_reference_gray(st, cur_gray)
                if cur_gray is not None:
                    st.prev_gray = cur_gray.copy()
                if added_any:
                    boxes_to_persist = list(st.stationary_boxes)
                if boxes_to_persist is not None:
                    self._save_stationary_state(boxes_to_persist, ts)
                return None

            # Spatial mode when detections include full_bbox (or stationary boxes are tracked)
            if spatial_hits or st.stationary_boxes:
                matched_stationary: set[int] = set()
                novel_candidates: list[tuple[dict[str, Any], BBox]] = []
                has_unmatched_vehicle = False

                for det, bbox in spatial_hits:
                    assert bbox is not None
                    hit_stationary = False
                    for idx, sbox in enumerate(st.stationary_boxes):
                        if _boxes_match(bbox, sbox.full_bbox, iou_thresh=cfg.stationary_iou):
                            sbox.last_seen_ts = ts
                            sbox.clear_frames = 0
                            matched_stationary.add(idx)
                            hit_stationary = True
                            rej_log.append(
                                {
                                    "reason": "stationary",
                                    "label": det.get("label", "car"),
                                    "conf": det.get("confidence", 0.0),
                                    "area": det.get("full_area", 0.0),
                                }
                            )
                            break
                    if not hit_stationary:
                        has_unmatched_vehicle = True
                        det_conf = float(det.get("confidence", 0.0))
                        if det_conf < cfg.confidence:
                            rej_log.append(
                                {
                                    "reason": "conf",
                                    "label": det.get("label", "car"),
                                    "conf": det_conf,
                                    "area": det.get("full_area", 0.0),
                                }
                            )
                            continue
                        # Motion gate: if we have a pre-arrival reference frame, require pixel change
                        if (
                            cfg.motion_threshold > 0.0
                            and cur_gray is not None
                            and st.reference_gray is not None
                        ):
                            diff = _bbox_motion_diff(cur_gray, st.reference_gray, bbox)
                            if diff < cfg.motion_threshold:
                                rej_log.append(
                                    {
                                        "reason": "motion",
                                        "label": det.get("label", "car"),
                                        "conf": det_conf,
                                        "area": det.get("full_area", 0.0),
                                    }
                                )
                                continue
                        novel_candidates.append((det, bbox))

                # Age unmatched stationary boxes; pause pruning when a large foreground cat/person occludes
                kept_stationary: list[_StationaryBox] = []
                state_changed = False
                for idx, sbox in enumerate(st.stationary_boxes):
                    if idx not in matched_stationary:
                        if occluded:
                            sbox.last_seen_ts = max(sbox.last_seen_ts, ts)
                        else:
                            sbox.clear_frames += 1
                    absent_s = ts - sbox.last_seen_ts
                    expired_ttl = cfg.stationary_ttl_seconds > 0.0 and absent_s >= cfg.stationary_ttl_seconds
                    cleared_away = (
                        not occluded
                        and sbox.clear_frames >= cfg.clear_frames
                        and absent_s >= cfg.stationary_clear_seconds
                    )
                    if not expired_ttl and not cleared_away:
                        kept_stationary.append(sbox)
                    else:
                        state_changed = True
                st.stationary_boxes = kept_stationary

                if novel_candidates:
                    top_det, top_bbox = novel_candidates[0]
                    if st.hit_streak == 0:
                        st.streak_first_bbox = top_bbox
                    st.streak_last_bbox = top_bbox
                    st.hit_streak += 1
                    st.clear_streak = 0
                    if st.hit_streak >= cfg.confirm_frames:
                        dir_ok = _entry_direction_ok(
                            st.streak_first_bbox,
                            st.streak_last_bbox,
                            cfg.entry_direction,
                            cfg.min_move_x,
                            cfg.entry_x_max,
                            allow_stationary_entry=cfg.allow_stationary_entry,
                        )
                        interframe_ok = True
                        if (
                            cfg.interframe_motion_threshold > 0.0
                            and cur_gray is not None
                            and prev_gray is not None
                        ):
                            inter_diff = _bbox_motion_diff(cur_gray, prev_gray, top_bbox)
                            if inter_diff < cfg.interframe_motion_threshold:
                                interframe_ok = False
                        st.hit_streak = 0
                        st.streak_first_bbox = None
                        st.streak_last_bbox = None
                        if dir_ok and interframe_ok:
                            st.stationary_boxes.append(
                                _StationaryBox(full_bbox=top_bbox, last_seen_ts=ts, clear_frames=0)
                            )
                            state_changed = True
                            muted = ts < self._mute_until
                            cooled = (ts - st.last_alert_ts) >= cfg.cooldown_seconds
                            if not muted and cooled:
                                pending_alert_info = (
                                    str(top_det["label"]),
                                    top_det["confidence"],
                                    top_bbox,
                                )
                            elif muted:
                                rej_log.append(
                                    {
                                        "reason": "muted",
                                        "label": top_det["label"],
                                        "conf": top_det["confidence"],
                                        "area": top_det.get("full_area", 0.0),
                                    }
                                )
                            else:
                                rej_log.append(
                                    {
                                        "reason": "cooldown",
                                        "label": top_det["label"],
                                        "conf": top_det["confidence"],
                                        "area": top_det.get("full_area", 0.0),
                                    }
                                )
                        else:
                            if not dir_ok:
                                rej_log.append(
                                    {
                                        "reason": "direction",
                                        "label": top_det["label"],
                                        "conf": top_det["confidence"],
                                        "area": top_det.get("full_area", 0.0),
                                    }
                                )
                            if not interframe_ok:
                                rej_log.append(
                                    {
                                        "reason": "motion",
                                        "label": top_det["label"],
                                        "conf": top_det["confidence"],
                                        "area": top_det.get("full_area", 0.0),
                                    }
                                )
                        # Never blend candidate/rejected vehicle frames into reference_gray;
                        # confirmed arrivals are now in stationary_boxes and adapt once parked.
                else:
                    st.hit_streak = 0
                    st.streak_first_bbox = None
                    st.streak_last_bbox = None
                    if not spatial_hits:
                        st.clear_streak += 1
                        if st.present and st.clear_streak >= cfg.clear_frames:
                            st.present = False
                    else:
                        st.clear_streak = 0
                    # Only blend background reference when no unconfirmed vehicle candidate is present
                    if not occluded and not has_unmatched_vehicle:
                        self._update_reference_gray(st, cur_gray)

                if state_changed or (
                    matched_stationary and (ts - self._last_state_save_ts) >= 30.0
                ):
                    boxes_to_persist = list(st.stationary_boxes)
            else:
                # Legacy mode for minimal detection dicts without full_bbox
                trigger_hits = [
                    d for d in present_hits if float(d.get("confidence", 0.0)) >= cfg.confidence
                ]
                if present_hits:
                    st.clear_streak = 0
                    if not st.present and trigger_hits:
                        st.hit_streak += 1
                        if st.hit_streak >= cfg.confirm_frames:
                            st.present = True
                            muted = ts < self._mute_until
                            cooled = (ts - st.last_alert_ts) >= cfg.cooldown_seconds
                            if not muted and cooled:
                                top = trigger_hits[0]
                                pending_alert_info = (
                                    str(top["label"]),
                                    top["confidence"],
                                    None,
                                )
                    elif not st.present:
                        st.hit_streak = 0
                else:
                    st.hit_streak = 0
                    st.clear_streak += 1
                    if st.present and st.clear_streak >= cfg.clear_frames:
                        st.present = False
                if not occluded and not present_hits:
                    self._update_reference_gray(st, cur_gray)

            if cur_gray is not None:
                st.prev_gray = cur_gray.copy()

        if boxes_to_persist is not None:
            self._save_stationary_state(boxes_to_persist, ts)

        if pending_alert_info is not None:
            label, confidence, alert_bbox = pending_alert_info
            vision_info: dict[str, Any] = {
                "is_vehicle": True,
                "is_owner_car": False,
                "vehicle_description": "",
                "people_count": 0,
                "source": "disabled",
            }
            if cfg.vision_verify and jpeg_bytes is not None:
                if _verify_arrival_with_vision is not _DEFAULT_VERIFY_ARRIVAL_WITH_VISION:
                    if not _verify_arrival_with_vision(jpeg_bytes, cfg.name):
                        rej_log.append(
                            {
                                "reason": "vision",
                                "label": label,
                                "conf": confidence,
                                "area": _box_area(alert_bbox) if alert_bbox else 0.0,
                            }
                        )
                        self._log_rejections(rej_log, ts)
                        return None
                else:
                    vision_info = _classify_arrival_with_vision(
                        jpeg_bytes,
                        cfg.name,
                        owner_vehicles=cfg.owner_vehicles,
                        owner_vehicle_images=cfg.owner_vehicle_images,
                        vehicle_bbox=alert_bbox,
                        models=cfg.vision_models,
                    )
                    if not vision_info.get("is_vehicle", True):
                        rej_log.append(
                            {
                                "reason": "vision",
                                "label": label,
                                "conf": confidence,
                                "area": _box_area(alert_bbox) if alert_bbox else 0.0,
                            }
                        )
                        self._log_rejections(rej_log, ts)
                        return None

            is_owner_car = bool(vision_info.get("is_owner_car", False))
            vehicle_desc = str(vision_info.get("vehicle_description", "") or "").strip()
            people_count = max(0, int(vision_info.get("people_count", 0) or 0))
            if is_owner_car and cfg.owner_car_mode == "ignore":
                rej_log.append(
                    {
                        "reason": "owner_car",
                        "label": label,
                        "conf": confidence,
                        "area": _box_area(alert_bbox) if alert_bbox else 0.0,
                    }
                )
                self._log_rejections(rej_log, ts)
                return None

            with self._lock:
                st = self._state
                st.last_alert_ts = ts
                msg = self._format_arrival_message(
                    label,
                    cfg.name,
                    is_owner_car=is_owner_car,
                    vehicle_description=vehicle_desc,
                    people_count=people_count,
                )
                alert_id = max(st.next_alert_id, int(ts))
                alert = {
                    "id": alert_id,
                    "timestamp": datetime.fromtimestamp(ts).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    "epoch": int(ts),
                    "camera": cfg.name,
                    "label": label,
                    "confidence": confidence,
                    "is_owner_car": is_owner_car,
                    "vehicle_description": vehicle_desc,
                    "people_count": people_count,
                    "message": msg,
                    "has_snapshot": jpeg_bytes is not None,
                }
                st.next_alert_id = alert_id + 1
                st.alerts.append(alert)
                if jpeg_bytes is not None:
                    self._latest_jpeg = jpeg_bytes

        if alert is not None:
            self._emit_local_alert(alert, jpeg_bytes)
        else:
            self._log_rejections(rej_log, ts)
        return alert

    def _emit_local_alert(
        self,
        alert: dict[str, Any],
        jpeg_bytes: bytes | None,
        speak_override: bool | None = None,
        play_sound_override: bool | None = None,
    ) -> None:
        icon_arg = str(ICON_PATH) if ICON_PATH.exists() else "camera-video"
        if jpeg_bytes:
            try:
                self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.snapshot_path.with_suffix(".tmp.jpg")
                tmp.write_bytes(jpeg_bytes)
                tmp.replace(self.snapshot_path)
                icon_arg = str(self.snapshot_path)
            except Exception as exc:
                print(f"[CameraWatcher] Snapshot save error: {exc}", flush=True)
            try:
                self.doorcam_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.fromtimestamp(alert["epoch"]).strftime(
                    "%Y-%m-%d_%H-%M-%S"
                )
                label = str(alert.get("label", "car")).lower()
                archive_path = self.doorcam_dir / f"{stamp}_{label}.jpg"
                archive_path.write_bytes(jpeg_bytes)
            except Exception as exc:
                print(f"[CameraWatcher] Doorcam archive error: {exc}", flush=True)

        is_owner = bool(alert.get("is_owner_car", False))
        owner_mode = self.config.owner_car_mode if self.config else "quiet"
        urgency = "normal" if is_owner else "critical"
        title = f"Kurek — {alert['camera']}"
        body = alert["message"]
        if shutil.which("notify-send"):
            try:
                subprocess.run(
                    ["notify-send", "-u", urgency, "-i", icon_arg, title, body],
                    timeout=3,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as exc:
                print(f"[CameraWatcher] notify-send error: {exc}", flush=True)

        should_play_sound = (
            play_sound_override
            if play_sound_override is not None
            else (
                not is_owner
                and bool(self.config and self.config.unknown_car_sound_enabled)
            )
        )
        if should_play_sound:
            play_unknown_car_alert_sound(
                sound_path=self.config.unknown_car_sound_path if self.config else "",
                volume=self.config.unknown_car_sound_volume if self.config else 145,
                min_sink_volume=(
                    self.config.unknown_car_min_sink_volume if self.config else 75
                ),
                async_play=True,
            )

        if speak_override is not None:
            should_speak = speak_override
        elif is_owner and owner_mode == "quiet":
            should_speak = False
        else:
            should_speak = bool(self.config and self.config.speak_on_pc)
        if should_speak:
            try:
                from core.tts import announce

                announce(self._format_spoken_message(alert))
            except Exception as exc:
                print(f"[CameraWatcher] TTS announce error: {exc}", flush=True)

    def _run_loop(self) -> None:
        was_active: bool | None = None
        while not self._stop_event.is_set():
            cfg = self.config
            if cfg is None or not cfg.rtsp_url:
                self._stop_event.wait(5.0)
                continue
            if not is_within_active_window(cfg):
                if was_active is not False:
                    print(
                        f"[CameraWatcher] Outside active window "
                        f"({cfg.active_start}-{cfg.active_end} {cfg.active_timezone}); "
                        f"sleeping until next window.",
                        flush=True,
                    )
                    self._session = None
                    was_active = False
                self._stop_event.wait(seconds_until_active_window(cfg, max_sleep=30.0))
                continue
            if was_active is False:
                print(
                    f"[CameraWatcher] Entered active window "
                    f"({cfg.active_start}-{cfg.active_end} {cfg.active_timezone}); "
                    f"resuming watch.",
                    flush=True,
                )
            was_active = True
            t0 = time.monotonic()
            try:
                sess = self._ensure_session()
                if sess is None:
                    self._stop_event.wait(10.0)
                    continue
                frame = capture_rtsp_frame(cfg.rtsp_url, timeout=6.0)
                if frame is None:
                    self._last_error = "RTSP frame capture failed"
                    self._stop_event.wait(min(10.0, cfg.poll_seconds * 2))
                    continue
                self._last_frame_ts = time.time()
                self._last_error = ""
                rejections: list[dict[str, Any]] = []
                hits, occluded = self._detect_frame_with_occluders(
                    frame, session=sess, rejections=rejections
                )
                self.process_detections(
                    hits,
                    jpeg_bytes=frame,
                    occluded=occluded,
                    rejections=rejections,
                )
            except Exception as exc:
                self._last_error = str(exc)
                print(f"[CameraWatcher] Loop error: {exc}", flush=True)
            elapsed = time.monotonic() - t0
            wait_s = max(0.2, cfg.poll_seconds - elapsed)
            self._stop_event.wait(wait_s)


_WATCHER_SINGLETON: CameraWatcher | None = None
_SINGLETON_LOCK = threading.Lock()


def get_camera_watcher() -> CameraWatcher:
    global _WATCHER_SINGLETON
    with _SINGLETON_LOCK:
        if _WATCHER_SINGLETON is None:
            _WATCHER_SINGLETON = CameraWatcher()
        return _WATCHER_SINGLETON


def start_camera_watcher_if_configured() -> bool:
    """Starts the singleton watcher only when camera.json exists and enabled=true."""
    watcher = get_camera_watcher()
    return watcher.start()
