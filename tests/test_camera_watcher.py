"""Isolated unit tests for core/camera_watcher.py and actions/camera_watch.py."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw

from actions.camera_watch import TOOL, camera_watch
from core.camera_watcher import (
    CameraConfig,
    CameraWatcher,
    detect_vehicles,
    load_camera_config,
)


def _make_jpeg(
    size: tuple[int, int] = (320, 180),
    color: tuple[int, int, int] = (40, 50, 60),
    rect: tuple[float, float, float, float] | None = None,
    rect_color: tuple[int, int, int] = (210, 210, 210),
) -> bytes:
    img = Image.new("RGB", size, color)
    if rect is not None:
        draw = ImageDraw.Draw(img)
        w, h = size
        draw.rectangle(
            [rect[0] * w, rect[1] * h, rect[2] * w, rect[3] * h],
            fill=rect_color,
        )
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class _FakeInput:
    name = "images"


class _FakeSession:
    """Returns synthetic YOLOv8 (1, 84, 8400) predictions with configurable boxes."""

    def __init__(
        self,
        detections: dict[int, float] | list[tuple[int, float, tuple[float, float, float, float]]],
    ) -> None:
        if isinstance(detections, dict):
            # Default valid centered courtyard box in 640x640 letterboxed space
            self._dets = [
                (cid, score, (320.0, 340.0, 260.0, 180.0))
                for cid, score in detections.items()
            ]
        else:
            self._dets = list(detections)

    def get_inputs(self):
        return [_FakeInput()]

    def run(self, _outputs, _feeds):
        preds = np.zeros((1, 84, 8400), dtype=np.float32)
        for idx, (cid, score, (cx, cy, bw, bh)) in enumerate(self._dets):
            preds[0, 0, idx] = cx
            preds[0, 1, idx] = cy
            preds[0, 2, idx] = bw
            preds[0, 3, idx] = bh
            preds[0, 4 + cid, idx] = score
        return [preds]


def test_detect_vehicles_ignores_cats_and_keeps_cars():
    jpeg = _make_jpeg()
    # Non-overlapping cat (0.95), car (0.72), person (0.88)
    sess = _FakeSession(
        [
            (15, 0.95, (100.0, 400.0, 120.0, 100.0)),
            (2, 0.72, (360.0, 340.0, 220.0, 150.0)),
            (0, 0.88, (540.0, 340.0, 80.0, 160.0)),
        ]
    )
    hits = detect_vehicles(jpeg, sess, roi=(0.1, 0.1, 0.9, 0.9), conf_thresh=0.45)
    assert len(hits) == 1
    assert hits[0]["label"] == "car"
    assert hits[0]["confidence"] == 0.72
    assert "bbox" in hits[0] and "full_bbox" in hits[0]
    assert hits[0]["area"] >= 0.04


def test_detect_vehicles_cat_only_returns_empty():
    jpeg = _make_jpeg()
    sess = _FakeSession({15: 0.99})
    hits = detect_vehicles(jpeg, sess, conf_thresh=0.45)
    assert hits == []


def test_detect_vehicles_nms_and_non_vehicle_conflict():
    jpeg = _make_jpeg()
    # Two overlapping car/truck boxes for the same vehicle -> NMS keeps highest conf only
    # Plus a second "car" heavily overlapped by a higher-confidence cat -> suppressed
    sess = _FakeSession(
        [
            (2, 0.78, (320.0, 340.0, 220.0, 150.0)),  # car
            (7, 0.69, (325.0, 342.0, 215.0, 148.0)),  # overlapping truck
            (2, 0.60, (140.0, 360.0, 140.0, 120.0)),  # false car on cat
            (15, 0.85, (142.0, 360.0, 138.0, 120.0)),  # real cat
        ]
    )
    hits = detect_vehicles(jpeg, sess, roi=(0.1, 0.1, 0.9, 0.9), conf_thresh=0.45)
    assert len(hits) == 1
    assert hits[0]["label"] == "car"
    assert hits[0]["confidence"] == 0.78


def test_detect_vehicles_geometry_filters_reject_neighbor_car_and_exclusions():
    jpeg = _make_jpeg(size=(640, 360))
    # Tiny box high in the frame (neighbor car behind stone wall: area ~ 0.01, y2 ~ 0.28)
    # Plus a genuine courtyard car (area ~ 0.25, y2 ~ 0.65)
    sess = _FakeSession(
        [
            (2, 0.66, (110.0, 195.0, 55.0, 35.0)),   # tiny neighbor car
            (2, 0.80, (340.0, 360.0, 280.0, 180.0)),  # courtyard car
        ]
    )
    hits = detect_vehicles(
        jpeg,
        sess,
        roi=(0.14, 0.18, 0.72, 0.88),
        conf_thresh=0.45,
        min_box_area=0.04,
        min_bottom_y=0.38,
    )
    assert len(hits) == 1
    assert hits[0]["confidence"] == 0.80
    assert hits[0]["full_bbox"][3] >= 0.38

    # Exclude zone covering the full-frame courtyard car box [0.3125, 0.3611, 0.75, 0.8611]
    hits_excl = detect_vehicles(
        jpeg,
        sess,
        roi=(0.14, 0.18, 0.72, 0.88),
        conf_thresh=0.45,
        min_box_area=0.04,
        min_bottom_y=0.38,
        exclude_zones=[(0.25, 0.30, 0.80, 0.90)],
    )
    assert hits_excl == []


def test_arrival_state_machine_requires_confirm_and_clear(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confirm_frames=2,
        clear_frames=2,
        cooldown_seconds=60.0,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(
        config=cfg,
        snapshot_path=tmp_path / "snap.jpg",
        doorcam_dir=tmp_path / "doorcam",
    )
    car = [{"label": "car", "confidence": 0.8}]
    jpeg = _make_jpeg()

    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        for label in ("motorcycle", "person"):
            for _ in range(3):
                assert watcher.process_detections([{"label": label, "confidence": 0.99}], jpeg, now=995) is None
        emit_mock.assert_not_called()
        # 1st frame alone does not trigger
        assert watcher.process_detections(car, jpeg, now=1000.0) is None
        # 2nd consecutive frame triggers arrival alert
        alert = watcher.process_detections(car, jpeg, now=1002.0)
        assert alert is not None
        assert alert["id"] >= 1002
        assert alert["label"] == "car"
        assert emit_mock.call_count == 1

        # Parked car staying in frame does NOT re-trigger even past cooldown
        assert watcher.process_detections(car, jpeg, now=1100.0) is None
        assert watcher.process_detections(car, jpeg, now=1200.0) is None

        # Clear for 2 frames resets presence; next arrival triggers alert #2
        assert watcher.process_detections([], jpeg, now=1202.0) is None
        assert watcher.process_detections([], jpeg, now=1204.0) is None
        assert watcher.process_detections(car, jpeg, now=1206.0) is None
        alert2 = watcher.process_detections(car, jpeg, now=1208.0)
        assert alert2 is not None
        assert alert2["id"] > alert["id"]
        assert len(watcher.get_alerts_since(alert["id"])) == 1


def test_parked_car_hysteresis_cat_occlusion_and_startup_baseline(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.65,
        clear_confidence=0.35,
        confirm_frames=2,
        clear_frames=3,
        cooldown_seconds=60.0,
        stationary_iou=0.40,
        stationary_clear_seconds=120.0,
        motion_threshold=8.0,
        startup_baseline_frames=2,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(
        config=cfg,
        snapshot_path=tmp_path / "snap.jpg",
        doorcam_dir=tmp_path / "doorcam",
    )
    parked_box = [0.51, 0.23, 0.68, 0.56]
    jitter_box = [0.51, 0.22, 0.63, 0.48]  # partial pillar occlusion jitter
    parked_jpeg = _make_jpeg(rect=(0.51, 0.23, 0.68, 0.56))
    parked_hit = [{"label": "car", "confidence": 0.80, "full_bbox": parked_box}]
    flicker_hit = [{"label": "truck", "confidence": 0.42, "full_bbox": jitter_box}]

    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        # Startup baseline frames seed the already-parked car without alerting
        assert watcher.process_detections(parked_hit, parked_jpeg, now=1000.0) is None
        assert watcher.process_detections(parked_hit, parked_jpeg, now=1002.0) is None
        assert watcher.status()["stationary_count"] == 1

        # IR flicker + bbox jitter + class flip stays suppressed
        assert watcher.process_detections(flicker_hit, parked_jpeg, now=1004.0) is None
        assert watcher.process_detections(parked_hit, parked_jpeg, now=1100.0) is None

        # Cat occludes parked car for 30s (< 120s stationary_clear_seconds)
        for step in range(15):
            assert watcher.process_detections([], parked_jpeg, now=1102.0 + step * 2.0) is None

        # Cat leaves and parked car reappears -> still suppressed!
        assert watcher.process_detections(parked_hit, parked_jpeg, now=1134.0) is None
        assert watcher.process_detections(parked_hit, parked_jpeg, now=1136.0) is None
        assert emit_mock.call_count == 0

        # Meanwhile, a NEW car drives into the middle of the courtyard -> DOES trigger!
        new_box = [0.20, 0.30, 0.50, 0.70]
        both_jpeg = _make_jpeg(rect=(0.20, 0.30, 0.50, 0.70), rect_color=(230, 230, 230))
        both_hits = [
            {"label": "car", "confidence": 0.85, "full_bbox": new_box},
            {"label": "car", "confidence": 0.80, "full_bbox": parked_box},
        ]
        assert watcher.process_detections(both_hits, both_jpeg, now=1200.0) is None
        alert = watcher.process_detections(both_hits, both_jpeg, now=1202.0)
        assert alert is not None
        assert alert["label"] == "car"
        assert emit_mock.call_count == 1


def test_true_arrival_then_departure_then_return_triggers_twice(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.65,
        clear_confidence=0.35,
        confirm_frames=2,
        clear_frames=3,
        cooldown_seconds=60.0,
        stationary_iou=0.40,
        stationary_clear_seconds=120.0,
        motion_threshold=8.0,
        startup_baseline_frames=0,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(
        config=cfg,
        snapshot_path=tmp_path / "snap.jpg",
        doorcam_dir=tmp_path / "doorcam",
    )
    empty_jpeg = _make_jpeg()
    car_box = [0.25, 0.28, 0.62, 0.66]
    car_jpeg = _make_jpeg(rect=(0.25, 0.28, 0.62, 0.66), rect_color=(220, 220, 220))
    car_hit = [{"label": "car", "confidence": 0.82, "full_bbox": car_box}]

    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        # Establish empty courtyard reference frame
        assert watcher.process_detections([], empty_jpeg, now=1000.0) is None

        # Car arrives and stops within 2s (frame 1 & 2 both identical car_jpeg, diff vs frozen empty ref)
        assert watcher.process_detections(car_hit, car_jpeg, now=1002.0) is None
        alert1 = watcher.process_detections(car_hit, car_jpeg, now=1004.0)
        assert alert1 is not None
        assert emit_mock.call_count == 1

        # Car stays parked for 10 minutes -> no re-alert
        assert watcher.process_detections(car_hit, car_jpeg, now=1600.0) is None

        # Car leaves and stays gone for > 120s and >= 3 clear frames
        assert watcher.process_detections([], empty_jpeg, now=1602.0) is None
        assert watcher.process_detections([], empty_jpeg, now=1660.0) is None
        assert watcher.process_detections([], empty_jpeg, now=1730.0) is None
        assert watcher.status()["stationary_count"] == 0

        # Car returns to the exact same spot -> triggers alert #2!
        assert watcher.process_detections(car_hit, car_jpeg, now=1740.0) is None
        alert2 = watcher.process_detections(car_hit, car_jpeg, now=1742.0)
        assert alert2 is not None
        assert alert2["id"] > alert1["id"]
        assert emit_mock.call_count == 2


def test_motion_gate_suppresses_static_false_positive_without_change(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.65,
        confirm_frames=2,
        motion_threshold=8.0,
        startup_baseline_frames=0,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(
        config=cfg,
        snapshot_path=tmp_path / "snap.jpg",
        doorcam_dir=tmp_path / "doorcam",
    )
    static_jpeg = _make_jpeg()
    hit = [{"label": "car", "confidence": 0.75, "full_bbox": [0.25, 0.30, 0.55, 0.65]}]

    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        # Seed reference frame with the exact same static image
        assert watcher.process_detections([], static_jpeg, now=1000.0) is None
        # Static hallucination with 0 pixel change inside bbox is suppressed
        assert watcher.process_detections(hit, static_jpeg, now=1002.0) is None
        assert watcher.process_detections(hit, static_jpeg, now=1004.0) is None
        assert emit_mock.call_count == 0


def test_detect_vehicles_min_full_area_and_foreground_vs_exclude_zone():
    jpeg = _make_jpeg(size=(640, 360))
    # ROI = (0.14, 0.18, 0.72, 0.88) -> crop is 371x252; letterbox scale=640/371=1.725, pad_y=102.6
    # Car 1: parked bay car around full=(0.39, 0.22, 0.70, 0.51), full_area ~ 0.09, y2=0.51
    # Car 2: big foreground car around full=(0.28, 0.21, 0.72, 0.70), full_area ~ 0.21, y2=0.70
    # In 640x640 letterbox coords:
    #   parked: cx~446, cy~222, bw~342, bh~180 -> full ~ (0.39, 0.22, 0.70, 0.51)
    #   big:    cx~395, cy~285, bw~480, bh~305 -> full ~ (0.28, 0.21, 0.72, 0.70)
    sess = _FakeSession(
        [
            (2, 0.82, (446.0, 222.0, 342.0, 180.0)),  # parked bay car
            (2, 0.79, (395.0, 285.0, 480.0, 305.0)),  # big foreground car
        ]
    )
    # Exclude zone covering parked gray car bay [0.37, 0.19, 0.73, 0.57] + min_full_area=0.14
    hits = detect_vehicles(
        jpeg,
        sess,
        roi=(0.14, 0.18, 0.72, 0.88),
        conf_thresh=0.55,
        min_full_area=0.14,
        exclude_zones=[(0.37, 0.19, 0.73, 0.57)],
    )
    assert len(hits) == 1
    assert hits[0]["full_area"] >= 0.14
    assert hits[0]["full_bbox"][3] > 0.57


def test_foreground_car_not_swallowed_by_parked_stationary_box(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.55,
        confirm_frames=2,
        motion_threshold=8.0,
        stationary_iou=0.40,
        startup_baseline_frames=1,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(
        config=cfg,
        snapshot_path=tmp_path / "snap.jpg",
        doorcam_dir=tmp_path / "doorcam",
    )
    parked_box = [0.39, 0.21, 0.70, 0.51]  # full_area=0.093, y2=0.51
    big_box = [0.28, 0.21, 0.72, 0.70]     # full_area=0.216, y2=0.70 (IoU=0.47, IoMin=0.94 with parked_box!)
    parked_jpeg = _make_jpeg(rect=(0.39, 0.21, 0.70, 0.51), rect_color=(120, 120, 120))
    big_jpeg = _make_jpeg(rect=(0.28, 0.21, 0.72, 0.70), rect_color=(240, 240, 240))

    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        # Startup seeds the parked gray car
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.80, "full_bbox": parked_box}],
            parked_jpeg,
            now=1000.0,
        ) is None
        assert watcher.status()["stationary_count"] == 1

        # Big foreground car drives in front of parked car -> MUST trigger despite high IoU/IoMin
        big_hit = [{"label": "car", "confidence": 0.79, "full_bbox": big_box}]
        assert watcher.process_detections(big_hit, big_jpeg, now=1002.0) is None
        alert = watcher.process_detections(big_hit, big_jpeg, now=1004.0)
        assert alert is not None
        assert emit_mock.call_count == 1


def test_entry_direction_left_to_right_rejects_stationary_and_backing_out(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.55,
        confirm_frames=2,
        motion_threshold=8.0,
        entry_direction="left_to_right",
        min_move_x=0.025,
        entry_x_max=0.45,
        allow_stationary_entry=False,
        startup_baseline_frames=0,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    empty_jpeg = _make_jpeg()
    car_jpeg = _make_jpeg(rect=(0.15, 0.25, 0.70, 0.70), rect_color=(230, 230, 230))

    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        assert watcher.process_detections([], empty_jpeg, now=1000.0) is None

        # Stationary car with x1=0.25 <= entry_x_max and dx=0.0 -> REJECTED when allow_stationary_entry=False
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.8, "full_bbox": [0.25, 0.22, 0.70, 0.75]}],
            car_jpeg,
            now=1002.0,
        ) is None
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.8, "full_bbox": [0.25, 0.22, 0.70, 0.75]}],
            car_jpeg,
            now=1004.0,
        ) is None
        assert emit_mock.call_count == 0

        # Refresh empty courtyard
        assert watcher.process_detections([], empty_jpeg, now=1006.0) is None

        # Backing out right -> left (dx = -0.15) -> suppressed
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.8, "full_bbox": [0.35, 0.25, 0.65, 0.68]}],
            car_jpeg,
            now=1008.0,
        ) is None
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.8, "full_bbox": [0.20, 0.25, 0.50, 0.68]}],
            car_jpeg,
            now=1010.0,
        ) is None
        assert emit_mock.call_count == 0

        # Refresh empty courtyard
        assert watcher.process_detections([], empty_jpeg, now=1012.0) is None

        # Entering left -> right (dx = +0.12 >= 0.025) -> triggers!
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.8, "full_bbox": [0.16, 0.22, 0.56, 0.70]}],
            car_jpeg,
            now=1014.0,
        ) is None
        alert = watcher.process_detections(
            [{"label": "car", "confidence": 0.8, "full_bbox": [0.28, 0.22, 0.68, 0.70]}],
            car_jpeg,
            now=1016.0,
        )
        assert alert is not None
        assert emit_mock.call_count == 1


def test_interframe_motion_rejects_cat_reveal_static_car_and_accepts_moving(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.55,
        confirm_frames=2,
        motion_threshold=8.0,
        interframe_motion_threshold=4.0,
        entry_direction="any",
        startup_baseline_frames=0,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    # Frame 0: cat covers the frame (bright white), reference blends to cat
    cat_jpeg = _make_jpeg(color=(240, 240, 240))
    # Frame 1 & 2: cat walks away revealing a static parked car (identical pixels on both frames)
    parked_jpeg = _make_jpeg(
        color=(40, 50, 60),
        rect=(0.24, 0.20, 0.70, 0.78),
        rect_color=(130, 130, 130),
    )
    parked_hit = [{"label": "car", "confidence": 0.80, "full_bbox": [0.24, 0.20, 0.70, 0.78]}]

    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        assert watcher.process_detections([], cat_jpeg, now=1000.0) is None
        # Frame 1: big diff vs cat reference, hit_streak=1
        assert watcher.process_detections(parked_hit, parked_jpeg, now=1001.5) is None
        # Frame 2: parked car is static (cur == prev, interframe diff == 0 < 4.0) -> REJECTED!
        assert watcher.process_detections(parked_hit, parked_jpeg, now=1003.0) is None
        assert emit_mock.call_count == 0

        # Now a genuinely moving car changes pixels between frame 1 and frame 2 -> ACCEPTED!
        empty_jpeg = _make_jpeg(color=(40, 50, 60))
        assert watcher.process_detections([], empty_jpeg, now=1010.0) is None
        car_f1 = _make_jpeg(
            color=(40, 50, 60),
            rect=(0.15, 0.22, 0.50, 0.72),
            rect_color=(220, 220, 220),
        )
        car_f2 = _make_jpeg(
            color=(40, 50, 60),
            rect=(0.30, 0.22, 0.68, 0.72),
            rect_color=(220, 220, 220),
        )
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.82, "full_bbox": [0.15, 0.22, 0.50, 0.72]}],
            car_f1,
            now=1011.5,
        ) is None
        alert = watcher.process_detections(
            [{"label": "car", "confidence": 0.84, "full_bbox": [0.30, 0.22, 0.68, 0.72]}],
            car_f2,
            now=1013.0,
        )
        assert alert is not None
        assert emit_mock.call_count == 1


def test_stationary_boxes_persist_across_restart_and_drop_expired(tmp_path: Path):
    import time as _time

    snap_path = tmp_path / "snap.jpg"
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.55,
        confirm_frames=2,
        stationary_ttl_seconds=3600.0,
        motion_threshold=0.0,
        startup_baseline_frames=1,
        speak_on_pc=False,
    )
    now_ts = _time.time()
    parked_box = [0.24, 0.20, 0.70, 0.78]
    parked_hit = [{"label": "car", "confidence": 0.82, "full_bbox": parked_box}]

    w1 = CameraWatcher(config=cfg, snapshot_path=snap_path)
    with patch.object(w1, "_emit_local_alert"):
        assert w1.process_detections(parked_hit, now=now_ts) is None
    assert (tmp_path / "camera_state.json").exists()

    # Simulated restart with startup_baseline_frames=0: loaded stationary box suppresses re-alert!
    cfg_restarted = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.55,
        confirm_frames=2,
        stationary_ttl_seconds=3600.0,
        motion_threshold=0.0,
        startup_baseline_frames=0,
        speak_on_pc=False,
    )
    w2 = CameraWatcher(config=cfg_restarted, snapshot_path=snap_path)
    assert w2.status()["stationary_count"] == 1
    with patch.object(w2, "_emit_local_alert") as emit_mock:
        assert w2.process_detections(parked_hit, now=now_ts + 5.0) is None
        assert w2.process_detections(parked_hit, now=now_ts + 7.0) is None
        assert emit_mock.call_count == 0

    # Expired state file entries are dropped on load
    (tmp_path / "camera_state.json").write_text(
        json.dumps(
            {
                "saved_at": now_ts - 9999.0,
                "stationary_boxes": [
                    {"full_bbox": parked_box, "last_seen_ts": now_ts - 9999.0}
                ],
            }
        ),
        encoding="utf-8",
    )
    w3 = CameraWatcher(config=cfg_restarted, snapshot_path=snap_path)
    assert w3.status()["stationary_count"] == 0


def test_cat_occlusion_pauses_stationary_pruning(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.55,
        confirm_frames=2,
        clear_frames=3,
        stationary_clear_seconds=60.0,
        stationary_ttl_seconds=3600.0,
        motion_threshold=0.0,
        startup_baseline_frames=1,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    parked_box = [0.24, 0.20, 0.70, 0.78]
    parked_hit = [{"label": "car", "confidence": 0.82, "full_bbox": parked_box}]

    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        assert watcher.process_detections(parked_hit, now=1000.0) is None
        assert watcher.status()["stationary_count"] == 1

        # Cat sits on windowsill for 5 minutes (> 60s stationary_clear_seconds, > 3 clear_frames)
        for i in range(10):
            assert watcher.process_detections([], now=1030.0 + i * 30.0, occluded=True) is None

        # Parked car is STILL remembered and does NOT re-trigger when cat leaves!
        assert watcher.status()["stationary_count"] == 1
        assert watcher.process_detections(parked_hit, now=1350.0, occluded=False) is None
        assert watcher.process_detections(parked_hit, now=1352.0, occluded=False) is None
        assert emit_mock.call_count == 0

        # End-to-end: large foreground cat (COCO 15, full_area >= 0.04) sets occluded=True
        jpeg = _make_jpeg(size=(640, 360))
        cat_sess = _FakeSession([(15, 0.78, (120.0, 340.0, 180.0, 360.0))])
        hits, occluded = watcher._detect_frame_with_occluders(jpeg, session=cat_sess)
        assert hits == []
        assert occluded is True


def test_vision_verify_gate(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.55,
        confirm_frames=1,
        motion_threshold=0.0,
        vision_verify=True,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    jpeg = _make_jpeg()
    hit = [{"label": "car", "confidence": 0.80, "full_bbox": [0.25, 0.22, 0.70, 0.70]}]

    with (
        patch.object(watcher, "_emit_local_alert") as emit_mock,
        patch("core.camera_watcher._verify_arrival_with_vision", return_value=False) as vmock,
    ):
        assert watcher.process_detections(hit, jpeg, now=1000.0) is None
        assert vmock.call_count == 1
        assert emit_mock.call_count == 0

    watcher2 = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap2.jpg")
    with (
        patch.object(watcher2, "_emit_local_alert") as emit_mock2,
        patch("core.camera_watcher._verify_arrival_with_vision", return_value=True) as vmock2,
    ):
        alert = watcher2.process_detections(hit, jpeg, now=1000.0)
        assert alert is not None
        assert vmock2.call_count == 1
        assert emit_mock2.call_count == 1


def test_mute_suppresses_alerts(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confirm_frames=1,
        cooldown_seconds=5.0,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    watcher.mute(minutes=30)
    assert watcher.is_muted()
    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        assert watcher.process_detections([{"label": "car", "confidence": 0.9}]) is None
        assert emit_mock.call_count == 0
    watcher.unmute()
    assert not watcher.is_muted()


def test_load_camera_config_and_tool_actions(tmp_path: Path):
    cfg_file = tmp_path / "camera.json"
    cfg_file.write_text(
        json.dumps(
            {
                "enabled": True,
                "name": "Okno Vhod",
                "rtsp_url": "rtsp://x/1",
                "confidence": 0.65,
                "clear_confidence": 0.35,
                "min_box_area": 0.04,
                "min_full_area": 0.14,
                "min_bottom_y": 0.38,
                "exclude_zones": [[0.37, 0.19, 0.73, 0.57]],
                "startup_baseline_frames": 2,
                "entry_direction": "left_to_right",
                "min_move_x": 0.025,
                "entry_x_max": 0.42,
                "allow_stationary_entry": False,
                "interframe_motion_threshold": 4.0,
                "vision_verify": True,
            }
        ),
        encoding="utf-8",
    )
    cfg = load_camera_config(cfg_file)
    assert cfg is not None
    assert cfg.name == "Okno Vhod"
    assert cfg.clear_confidence == 0.35
    assert cfg.min_box_area == 0.04
    assert cfg.min_full_area == 0.14
    assert cfg.min_bottom_y == 0.38
    assert cfg.exclude_zones == [(0.37, 0.19, 0.73, 0.57)]
    assert cfg.startup_baseline_frames == 2
    assert cfg.entry_direction == "left_to_right"
    assert cfg.min_move_x == 0.025
    assert cfg.entry_x_max == 0.42
    assert cfg.allow_stationary_entry is False
    assert cfg.interframe_motion_threshold == 4.0
    assert cfg.vision_verify is True
    assert TOOL["name"] == "camera_watch"

    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    with patch("actions.camera_watch.get_camera_watcher", return_value=watcher):
        out_mute = camera_watch({"action": "mute", "minutes": 45})
        assert "45 minutes" in out_mute
        out_status = camera_watch({"action": "status"})
        assert "Okno Vhod" in out_status
        out_unmute = camera_watch({"action": "unmute"})
        assert "Unmuted" in out_unmute


def test_active_window_slovenia_boundaries_and_dst():
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from core.camera_watcher import is_within_active_window, seconds_until_active_window

    lj = ZoneInfo("Europe/Ljubljana")
    cfg = CameraConfig(
        enabled=True,
        rtsp_url="rtsp://x/1",
        active_start="08:00",
        active_end="17:00",
        active_timezone="Europe/Ljubljana",
    )

    # Exact local boundary checks in CET (winter)
    assert not is_within_active_window(cfg, datetime(2026, 12, 6, 7, 59, 59, tzinfo=lj))
    assert is_within_active_window(cfg, datetime(2026, 12, 6, 8, 0, 0, tzinfo=lj))
    assert is_within_active_window(cfg, datetime(2026, 12, 6, 16, 59, 59, tzinfo=lj))
    assert not is_within_active_window(cfg, datetime(2026, 12, 6, 17, 0, 0, tzinfo=lj))
    assert not is_within_active_window(cfg, datetime(2026, 12, 6, 0, 10, 0, tzinfo=lj))

    # UTC -> Europe/Ljubljana DST handling: CET (UTC+1) vs CEST (UTC+2)
    assert not is_within_active_window(cfg, datetime(2026, 1, 15, 6, 59, 59, tzinfo=timezone.utc))
    assert is_within_active_window(cfg, datetime(2026, 1, 15, 7, 0, 0, tzinfo=timezone.utc))
    assert not is_within_active_window(cfg, datetime(2026, 1, 15, 16, 0, 0, tzinfo=timezone.utc))

    assert not is_within_active_window(cfg, datetime(2026, 7, 15, 5, 59, 59, tzinfo=timezone.utc))
    assert is_within_active_window(cfg, datetime(2026, 7, 15, 6, 0, 0, tzinfo=timezone.utc))
    assert is_within_active_window(cfg, datetime(2026, 7, 15, 14, 59, 59, tzinfo=timezone.utc))
    assert not is_within_active_window(cfg, datetime(2026, 7, 15, 15, 0, 0, tzinfo=timezone.utc))

    # Sleep calculation caps at max_sleep and wakes precisely near 08:00
    assert seconds_until_active_window(cfg, datetime(2026, 12, 6, 0, 10, 0, tzinfo=lj), max_sleep=30.0) == 30.0
    near_open = seconds_until_active_window(cfg, datetime(2026, 12, 6, 7, 59, 50, tzinfo=lj), max_sleep=30.0)
    assert 9.5 <= near_open <= 10.5
    assert seconds_until_active_window(cfg, datetime(2026, 12, 6, 12, 0, 0, tzinfo=lj)) == 0.0


def test_active_window_wraparound_and_unset():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from core.camera_watcher import is_within_active_window

    lj = ZoneInfo("Europe/Ljubljana")
    night_cfg = CameraConfig(
        enabled=True,
        rtsp_url="rtsp://x/1",
        active_start="22:00",
        active_end="06:00",
        active_timezone="Europe/Ljubljana",
    )
    assert not is_within_active_window(night_cfg, datetime(2026, 12, 6, 21, 59, 59, tzinfo=lj))
    assert is_within_active_window(night_cfg, datetime(2026, 12, 6, 22, 0, 0, tzinfo=lj))
    assert is_within_active_window(night_cfg, datetime(2026, 12, 6, 2, 30, 0, tzinfo=lj))
    assert is_within_active_window(night_cfg, datetime(2026, 12, 6, 5, 59, 59, tzinfo=lj))
    assert not is_within_active_window(night_cfg, datetime(2026, 12, 6, 6, 0, 0, tzinfo=lj))

    always_cfg = CameraConfig(enabled=True, rtsp_url="rtsp://x/1")
    assert is_within_active_window(always_cfg, datetime(2026, 12, 6, 3, 0, 0, tzinfo=lj))


def test_run_loop_sleeps_outside_window_and_releases_session(tmp_path: Path):
    cfg_file = tmp_path / "camera.json"
    cfg_file.write_text(
        json.dumps(
            {
                "enabled": True,
                "name": "Okno Vhod",
                "rtsp_url": "rtsp://x/1",
                "active_start": "08:00",
                "active_end": "17:00",
                "active_timezone": "Europe/Ljubljana",
            }
        ),
        encoding="utf-8",
    )
    cfg = load_camera_config(cfg_file)
    assert cfg is not None
    assert cfg.active_start == "08:00"
    assert cfg.active_end == "17:00"
    assert cfg.active_timezone == "Europe/Ljubljana"

    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    watcher._session = object()  # simulate previously loaded ONNX session

    def stop_on_wait(_timeout=None):
        watcher._stop_event.set()
        return True

    with (
        patch("core.camera_watcher.is_within_active_window", return_value=False),
        patch.object(watcher, "_ensure_session") as ensure_mock,
        patch("core.camera_watcher.capture_rtsp_frame") as capture_mock,
        patch.object(watcher._stop_event, "wait", side_effect=stop_on_wait),
    ):
        watcher._run_loop()

    assert ensure_mock.call_count == 0
    assert capture_mock.call_count == 0
    assert watcher._session is None


def test_model_resolution_prefers_yolo11s_and_falls_back_to_yolov8n(tmp_path: Path):
    from core.camera_watcher import resolve_model_path

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    v8 = models_dir / "yolov8n.onnx"
    v8.write_bytes(b"v8")
    assert resolve_model_path(models_dir=models_dir) == v8

    y11 = models_dir / "yolo11s.onnx"
    y11.write_bytes(b"y11")
    assert resolve_model_path(models_dir=models_dir) == y11

    # Explicit model_name wins over default preference
    assert resolve_model_path(model_name="yolov8n", models_dir=models_dir) == v8
    assert resolve_model_path(model_name="yolo11m.onnx", models_dir=models_dir) == (
        models_dir / "yolo11m.onnx"
    )
    custom = tmp_path / "custom.onnx"
    assert resolve_model_path(model_path=str(custom), models_dir=models_dir) == custom


def test_dynamic_input_size_and_incompatible_output_shape_guard(tmp_path: Path):
    import pytest
    from core.camera_watcher import _decode_yolo_predictions, _infer_model_input_size

    class _SizedInput:
        name = "images"
        shape = [1, 3, 800, 800]

    class _SizedSession:
        def __init__(self, out_arr):
            self.seen_shapes = []
            self._out = out_arr

        def get_inputs(self):
            return [_SizedInput()]

        def run(self, _outputs, feeds):
            self.seen_shapes.append(feeds["images"].shape)
            return [self._out]

    good_out = np.zeros((1, 84, 8400), dtype=np.float32)
    sess = _SizedSession(good_out)
    assert _infer_model_input_size(sess) == 800
    detect_vehicles(_make_jpeg(size=(640, 360)), sess)
    assert sess.seen_shapes == [(1, 3, 800, 800)]

    # End-to-end / NMS-baked (1, 300, 6) output is rejected cleanly
    bad_nms_out = np.zeros((1, 300, 6), dtype=np.float32)
    with pytest.raises(ValueError, match="Unsupported YOLO ONNX output shape"):
        _decode_yolo_predictions(bad_nms_out)

    # Watcher catches ValueError gracefully without crashing
    cfg = CameraConfig(enabled=True, rtsp_url="rtsp://x/1", speak_on_pc=False)
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    hits, occ = watcher._detect_frame_with_occluders(
        _make_jpeg(), session=_SizedSession(bad_nms_out)
    )
    assert hits == []
    assert occ is False
    assert "Unsupported YOLO ONNX output shape" in watcher.status()["last_error"]


def test_full_frame_inference_preserves_edge_clipped_car_and_person_does_not_suppress():
    jpeg = _make_jpeg(size=(640, 360))
    # Car partially crossing left ROI edge x=0.14 (full x: 0.06..0.44, y: 0.35..0.80)
    # Plus an overlapping higher-confidence person exiting the car (MUST NOT suppress the car!)
    # Plus a car completely outside ROI on the right (full x: 0.80..0.98) -> MUST be rejected by ROI
    sess = _FakeSession(
        [
            (2, 0.72, (160.0, 347.0, 243.0, 162.0)),  # edge-crossing courtyard car
            (0, 0.91, (165.0, 347.0, 235.0, 160.0)),  # overlapping person next to car
            (2, 0.88, (570.0, 347.0, 115.0, 140.0)),  # outside-ROI car
        ]
    )
    rejections: list[dict] = []
    from core.camera_watcher import _detect_with_occluders

    hits, occluded = _detect_with_occluders(
        jpeg,
        sess,
        roi=(0.14, 0.18, 0.72, 0.88),
        conf_thresh=0.42,
        rejections=rejections,
    )
    assert len(hits) == 1
    assert hits[0]["label"] == "car"
    assert hits[0]["confidence"] == 0.72
    assert occluded is True
    assert any(r["reason"] == "roi" for r in rejections)


def test_alert_classes_allows_car_truck_flip_and_stationary_arrival_within_3s(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confirm_frames=2,
        motion_threshold=8.0,
        startup_baseline_frames=0,
        speak_on_pc=False,
    )
    assert cfg.allow_stationary_entry is True
    assert cfg.alert_classes == ["car", "truck", "bus"]

    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    empty_jpeg = _make_jpeg(color=(40, 50, 60))
    car_box = [0.22, 0.28, 0.56, 0.72]
    # Car pulls in and is already stopped on frames 1 and 2 (3s RTSP cadence), flipping car -> truck
    car_jpeg = _make_jpeg(color=(40, 50, 60), rect=(0.22, 0.28, 0.56, 0.72), rect_color=(15, 15, 20))
    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        assert watcher.process_detections([], empty_jpeg, now=1000.0) is None
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.48, "full_bbox": car_box}],
            car_jpeg,
            now=1003.0,
        ) is None
        alert = watcher.process_detections(
            [{"label": "truck", "confidence": 0.46, "full_bbox": car_box}],
            car_jpeg,
            now=1006.0,
        )
        assert alert is not None
        assert alert["is_owner_car"] is False
        assert emit_mock.call_count == 1
        # Now registered in stationary_boxes -> does not re-alert while parked
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.55, "full_bbox": car_box}],
            car_jpeg,
            now=1100.0,
        ) is None
        assert emit_mock.call_count == 1


def test_reference_gray_does_not_bleed_rejected_vehicle_into_background(tmp_path: Path):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.45,
        clear_confidence=0.25,
        confirm_frames=2,
        motion_threshold=8.0,
        startup_baseline_frames=0,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    empty_jpeg = _make_jpeg(color=(180, 180, 180))
    car_box = [0.22, 0.28, 0.56, 0.72]
    dark_car_jpeg = _make_jpeg(
        color=(180, 180, 180), rect=(0.22, 0.28, 0.56, 0.72), rect_color=(15, 15, 15)
    )
    with patch.object(watcher, "_emit_local_alert") as emit_mock:
        assert watcher.process_detections([], empty_jpeg, now=1000.0) is None
        ref_before = watcher._state.reference_gray.copy()
        # 5 frames where the dark car is detected below trigger confidence (0.32 >= clear_confidence 0.25)
        for i in range(5):
            assert watcher.process_detections(
                [{"label": "car", "confidence": 0.32, "full_bbox": car_box}],
                dark_car_jpeg,
                now=1003.0 + i * 3.0,
            ) is None
        # reference_gray must NOT have absorbed the unconfirmed dark car!
        assert np.allclose(watcher._state.reference_gray, ref_before)
        # Once confidence crosses threshold on next 2 frames, motion diff vs empty ref still passes!
        assert watcher.process_detections(
            [{"label": "car", "confidence": 0.55, "full_bbox": car_box}],
            dark_car_jpeg,
            now=1020.0,
        ) is None
        alert = watcher.process_detections(
            [{"label": "car", "confidence": 0.58, "full_bbox": car_box}],
            dark_car_jpeg,
            now=1023.0,
        )
        assert alert is not None
        assert emit_mock.call_count == 1


def test_rejection_logging_is_structured_and_rate_limited(tmp_path: Path, capsys):
    cfg = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confidence=0.50,
        clear_confidence=0.25,
        confirm_frames=2,
        motion_threshold=0.0,
        speak_on_pc=False,
    )
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    low_hit = [{"label": "car", "confidence": 0.32, "full_bbox": [0.2, 0.3, 0.5, 0.7]}]

    watcher.process_detections(low_hit, now=1000.0)
    out1 = capsys.readouterr().out
    assert "reason=conf" in out1

    # Same reason within 15s is suppressed
    watcher.process_detections(low_hit, now=1005.0)
    assert capsys.readouterr().out == ""

    # After 15s it logs again
    watcher.process_detections(low_hit, now=1020.0)
    assert "reason=conf" in capsys.readouterr().out


def test_vision_classification_owner_vs_unknown_modes_and_fail_open(tmp_path: Path):
    jpeg = _make_jpeg()
    hit = [{"label": "car", "confidence": 0.78, "full_bbox": [0.22, 0.28, 0.56, 0.72]}]

    # 1. Unknown black Audi A3 with 2 people -> loud sound + critical toast + TTS
    cfg_unknown = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confirm_frames=1,
        motion_threshold=0.0,
        vision_verify=True,
        owner_vehicles=["silver hatchback"],
        speak_on_pc=True,
        unknown_car_sound_enabled=True,
    )
    w1 = CameraWatcher(config=cfg_unknown, snapshot_path=tmp_path / "s1.jpg", doorcam_dir=tmp_path / "d1")
    with (
        patch(
            "core.camera_watcher._classify_arrival_with_vision",
            return_value={
                "is_vehicle": True,
                "is_owner_car": False,
                "vehicle_description": "black Audi A3",
                "people_count": 2,
                "source": "vision",
            },
        ),
        patch("core.camera_watcher.play_unknown_car_alert_sound") as sound_mock,
        patch("core.camera_watcher.subprocess.run") as run_mock,
        patch("core.camera_watcher.shutil.which", return_value="/usr/bin/notify-send"),
        patch("core.tts.announce") as announce_mock,
    ):
        alert = w1.process_detections(hit, jpeg, now=1000.0)
        assert alert is not None
        assert alert["is_owner_car"] is False
        assert alert["vehicle_description"] == "black Audi A3"
        assert alert["people_count"] == 2
        assert "black Audi A3" in alert["message"]
        assert "2 people" in alert["message"]
        sound_mock.assert_called_once()
        notify_cmd = run_mock.call_args[0][0]
        assert "-u" in notify_cmd and notify_cmd[notify_cmd.index("-u") + 1] == "critical"
        announce_mock.assert_called_once()
        assert "Unknown black Audi A3 with 2 people" in announce_mock.call_args[0][0]

    # 2. Owner car in "quiet" mode -> normal toast only, NO loud sound, NO TTS
    cfg_quiet = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confirm_frames=1,
        motion_threshold=0.0,
        vision_verify=True,
        owner_vehicles=["silver hatchback"],
        owner_car_mode="quiet",
        speak_on_pc=True,
        unknown_car_sound_enabled=True,
    )
    w2 = CameraWatcher(config=cfg_quiet, snapshot_path=tmp_path / "s2.jpg", doorcam_dir=tmp_path / "d2")
    with (
        patch(
            "core.camera_watcher._classify_arrival_with_vision",
            return_value={
                "is_vehicle": True,
                "is_owner_car": True,
                "vehicle_description": "silver hatchback",
                "people_count": 0,
                "source": "vision",
            },
        ),
        patch("core.camera_watcher.play_unknown_car_alert_sound") as sound_mock,
        patch("core.camera_watcher.subprocess.run") as run_mock,
        patch("core.camera_watcher.shutil.which", return_value="/usr/bin/notify-send"),
        patch("core.tts.announce") as announce_mock,
    ):
        alert2 = w2.process_detections(hit, jpeg, now=1000.0)
        assert alert2 is not None
        assert alert2["is_owner_car"] is True
        sound_mock.assert_not_called()
        announce_mock.assert_not_called()
        notify_cmd = run_mock.call_args[0][0]
        assert notify_cmd[notify_cmd.index("-u") + 1] == "normal"

    # 3. Owner car in "ignore" mode -> suppressed completely, but added to stationary_boxes
    cfg_ignore = CameraConfig(
        enabled=True,
        name="Okno Vhod",
        rtsp_url="rtsp://example/stream",
        confirm_frames=1,
        motion_threshold=0.0,
        vision_verify=True,
        owner_vehicles=["silver hatchback"],
        owner_car_mode="ignore",
        speak_on_pc=True,
        unknown_car_sound_enabled=True,
    )
    w3 = CameraWatcher(config=cfg_ignore, snapshot_path=tmp_path / "s3.jpg", doorcam_dir=tmp_path / "d3")
    with (
        patch(
            "core.camera_watcher._classify_arrival_with_vision",
            return_value={
                "is_vehicle": True,
                "is_owner_car": True,
                "vehicle_description": "silver hatchback",
                "people_count": 0,
                "source": "vision",
            },
        ),
        patch.object(w3, "_emit_local_alert") as emit_mock,
    ):
        assert w3.process_detections(hit, jpeg, now=1000.0) is None
        emit_mock.assert_not_called()
        assert w3.status()["stationary_count"] == 1

    # 4. Fail-open when offline / no API key -> is_owner_car=False so loud alert fires
    from core.camera_watcher import _classify_arrival_with_vision

    with patch("actions.screen_vision._get_gemini_api_key", return_value=""):
        res = _classify_arrival_with_vision(jpeg, "Okno Vhod", owner_vehicles=["silver hatchback"])
        assert res["is_vehicle"] is True
        assert res["is_owner_car"] is False
        assert res["source"] == "fail_open"


def test_alert_sound_wav_synthesis_player_fallbacks_and_sink_floor(tmp_path: Path, monkeypatch):
    import wave
    from core.camera_watcher import (
        _build_alert_sound_command,
        _play_alert_sound_sync,
        ensure_alert_sound_wav,
        play_unknown_car_alert_sound,
    )

    # 1. WAV synthesis creates a valid hot-mastered 44.1 kHz 16-bit mono WAV
    wav_path = ensure_alert_sound_wav(tmp_path / "alert.wav")
    assert wav_path.is_file()
    with wave.open(str(wav_path), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 44100
        assert wf.getnframes() > 40000

    # 2. Player selection chain: mpv -> paplay -> pw-play -> aplay
    with patch("core.camera_watcher.shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c == "mpv" else None):
        cmd = _build_alert_sound_command(wav_path, volume=145)
        assert cmd is not None and cmd[0] == "mpv"
        assert "--ao=pipewire" in cmd
        assert "--load-scripts=no" in cmd
        assert "--volume=145" in cmd
        assert "--af=alimiter=limit=0.95" in cmd

    with patch("core.camera_watcher.shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c == "paplay" else None):
        cmd = _build_alert_sound_command(wav_path, volume=145)
        assert cmd is not None and cmd[0] == "paplay" and cmd[1].startswith("--volume=")

    with patch("core.camera_watcher.shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c == "pw-play" else None):
        cmd = _build_alert_sound_command(wav_path, volume=145)
        assert cmd is not None and cmd[0] == "pw-play" and "--volume=1.000" in cmd

    # 3. Sink volume floor bumps when unmuted & below floor, then restores in finally
    calls: list[list[str]] = []

    class _Res:
        def __init__(self, rc=0, stdout=""):
            self.returncode = rc
            self.stdout = stdout

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[:2] == ["pactl", "get-sink-mute"]:
            return _Res(0, "Mute: no\n")
        if cmd[:2] == ["pactl", "get-sink-volume"]:
            return _Res(0, "Volume: front-left: 36045 /  55% / -15.5 dB\n")
        return _Res(0, "")

    with (
        patch("core.camera_watcher.shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c in {"mpv", "pactl"} else None),
        patch("core.camera_watcher.subprocess.run", side_effect=fake_run),
    ):
        assert _play_alert_sound_sync(wav_path, volume=145, min_sink_volume=75) is True
    assert ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "75%"] in calls
    assert calls[-1] == ["pactl", "set-sink-volume", "@DEFAULT_SINK@", "55%"]

    # 4. Muted sink is NOT unmuted or volume-bumped
    calls.clear()

    def fake_run_muted(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[:2] == ["pactl", "get-sink-mute"]:
            return _Res(0, "Mute: yes\n")
        if cmd[:2] == ["pactl", "get-sink-volume"]:
            return _Res(0, "Volume: front-left: 20000 /  30%\n")
        return _Res(0, "")

    with (
        patch("core.camera_watcher.shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c in {"mpv", "pactl"} else None),
        patch("core.camera_watcher.subprocess.run", side_effect=fake_run_muted),
    ):
        _play_alert_sound_sync(wav_path, volume=145, min_sink_volume=75)
    assert not any(c[:2] == ["pactl", "set-sink-volume"] for c in calls)

    # 5. KUREK_DISABLE_ALERT_SOUND=1 keeps test runs silent
    monkeypatch.setenv("KUREK_DISABLE_ALERT_SOUND", "1")
    assert play_unknown_car_alert_sound(sound_path=str(wav_path), async_play=False) is False


def test_vision_classify_model_fallback_and_reference_images(tmp_path: Path):
    import sys
    import types as pytypes
    from core.camera_watcher import VISION_MODEL_FALLBACKS, _classify_arrival_with_vision

    ref_img = tmp_path / "owner_car.jpg"
    ref_img.write_bytes(_make_jpeg(size=(320, 180), color=(150, 150, 155)))
    live_jpeg = _make_jpeg(size=(640, 360), color=(20, 20, 25))

    tried_models: list[str] = []
    seen_parts: list[int] = []

    class _FakeResp:
        def __init__(self, text: str):
            self.text = text

    class _FakeModels:
        def generate_content(self, *, model, contents):
            tried_models.append(model)
            seen_parts.append(len(contents))
            if model == VISION_MODEL_FALLBACKS[0]:
                raise RuntimeError("transient 503")
            return _FakeResp(
                '```json\n{"is_vehicle": true, "is_owner_car": false, '
                '"vehicle_description": "black Audi A3", "people_count": 2}\n```'
            )

    class _FakeClient:
        def __init__(self, **_kwargs):
            self.models = _FakeModels()

    fake_types = pytypes.SimpleNamespace(
        Part=pytypes.SimpleNamespace(
            from_text=lambda text: ("text", text),
            from_bytes=lambda data, mime_type: ("bytes", len(data), mime_type),
        )
    )
    fake_genai = pytypes.SimpleNamespace(Client=_FakeClient, types=fake_types)
    fake_google = pytypes.SimpleNamespace(genai=fake_genai)

    with (
        patch("actions.screen_vision._get_gemini_api_key", return_value="fake-key"),
        patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai, "google.genai.types": fake_types}),
    ):
        res = _classify_arrival_with_vision(
            live_jpeg,
            "Okno Vhod",
            owner_vehicles=["silver hatchback"],
            owner_vehicle_images=[str(ref_img)],
            vehicle_bbox=(0.2, 0.25, 0.6, 0.75),
        )
    assert tried_models == list(VISION_MODEL_FALLBACKS)
    assert res["is_vehicle"] is True
    assert res["is_owner_car"] is False
    assert res["vehicle_description"] == "black Audi A3"
    assert res["people_count"] == 2
    # Live frame (2) + zoomed crop (2) + reference image (2) + final prompt (1) = 7 parts
    assert seen_parts[-1] == 7


def test_load_camera_config_new_fields_and_camera_watch_check_mutes_alarm(tmp_path: Path):
    cfg_file = tmp_path / "camera.json"
    cfg_file.write_text(
        json.dumps(
            {
                "enabled": True,
                "name": "Okno Vhod",
                "rtsp_url": "rtsp://x/1",
                "model_name": "yolo11s",
                "intra_op_threads": 4,
                "alert_classes": ["car", "truck", "bus"],
                "owner_vehicles": ["silver hatchback"],
                "owner_vehicle_images": [str(tmp_path / "owner.jpg")],
                "owner_car_mode": "quiet",
                "unknown_car_sound_enabled": True,
                "unknown_car_sound_volume": 150,
                "unknown_car_min_sink_volume": 80,
            }
        ),
        encoding="utf-8",
    )
    cfg = load_camera_config(cfg_file)
    assert cfg is not None
    assert cfg.model_name == "yolo11s"
    assert cfg.model_path.endswith("yolo11s.onnx")
    assert cfg.intra_op_threads == 4
    assert cfg.alert_classes == ["car", "truck", "bus"]
    assert cfg.owner_vehicles == ["silver hatchback"]
    assert cfg.owner_car_mode == "quiet"
    assert cfg.unknown_car_sound_volume == 150
    assert cfg.unknown_car_min_sink_volume == 80

    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    with (
        patch("actions.camera_watch.get_camera_watcher", return_value=watcher),
        patch("actions.camera_watch.capture_rtsp_frame", return_value=_make_jpeg()),
        patch("actions.camera_watch._describe_frame_with_vision", return_value="Empty courtyard."),
        patch.object(watcher, "trigger_test_alert") as trig_mock,
    ):
        out = camera_watch({"action": "check"})
        assert out == "Empty courtyard."
        assert trig_mock.call_args.kwargs.get("play_sound") is False
        assert trig_mock.call_args.kwargs.get("speak") is False


def test_camera_watch_describe_falls_back_on_api_error():
    import sys
    import types as pytypes
    from actions.camera_watch import _describe_frame_with_vision
    from core.camera_watcher import VISION_MODEL_FALLBACKS

    class _FakeAPIError(Exception):
        """Simulates google.genai.errors.APIError / httpx.TimeoutException."""

    tried: list[str] = []

    class _FakeModels:
        def generate_content(self, *, model, contents):
            tried.append(model)
            if model == VISION_MODEL_FALLBACKS[0]:
                raise _FakeAPIError("429 rate limited")
            return pytypes.SimpleNamespace(text="A black Audi A3 is parked outside.")

    class _FakeClient:
        def __init__(self, **_kwargs):
            self.models = _FakeModels()

    fake_types = pytypes.SimpleNamespace(
        Part=pytypes.SimpleNamespace(
            from_text=lambda text: ("text", text),
            from_bytes=lambda data, mime_type: ("bytes", len(data), mime_type),
        )
    )
    fake_genai = pytypes.SimpleNamespace(Client=_FakeClient, types=fake_types)
    fake_google = pytypes.SimpleNamespace(genai=fake_genai)

    with (
        patch("actions.screen_vision._get_gemini_api_key", return_value="fake-key"),
        patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai, "google.genai.types": fake_types}),
    ):
        desc = _describe_frame_with_vision(_make_jpeg(), "")
    assert tried == list(VISION_MODEL_FALLBACKS)
    assert desc == "A black Audi A3 is parked outside."


def test_out_of_roi_person_or_cat_does_not_set_occluded():
    from core.camera_watcher import _detect_with_occluders

    jpeg = _make_jpeg(size=(640, 360))
    # Large indoor person/cat on far right (x: 0.78..0.99) outside roi=(0.08, 0.20, 0.66, 0.88)
    sess_outside = _FakeSession(
        [
            (0, 0.92, (565.0, 320.0, 130.0, 260.0)),
            (15, 0.88, (560.0, 330.0, 120.0, 220.0)),
        ]
    )
    hits, occluded = _detect_with_occluders(
        jpeg, sess_outside, roi=(0.08, 0.20, 0.66, 0.88), conf_thresh=0.38
    )
    assert hits == []
    assert occluded is False

    # Same large cat INSIDE roi sets occluded=True
    sess_inside = _FakeSession([(15, 0.88, (240.0, 330.0, 160.0, 220.0))])
    _, occluded_in = _detect_with_occluders(
        jpeg, sess_inside, roi=(0.08, 0.20, 0.66, 0.88), conf_thresh=0.38
    )
    assert occluded_in is True


def test_rejections_deduplicated_and_prioritized_over_background_anchors(tmp_path: Path, capsys):
    from core.camera_watcher import _detect_with_occluders

    jpeg = _make_jpeg(size=(640, 360))
    # 10 overlapping low-conf pre-NMS car anchors + 1 higher-conf truck anchor + 5 out-of-ROI car anchors
    dets = [(2, 0.16 + i * 0.01, (240.0 + i, 330.0, 160.0, 120.0)) for i in range(10)]
    dets.append((7, 0.34, (245.0, 330.0, 165.0, 125.0)))
    dets.extend([(2, 0.70 + i * 0.01, (570.0, 330.0, 100.0, 100.0)) for i in range(5)])
    sess = _FakeSession(dets)

    rejs: list[dict] = []
    hits, _ = _detect_with_occluders(
        jpeg, sess, roi=(0.08, 0.20, 0.66, 0.88), conf_thresh=0.38, rejections=rejs
    )
    assert hits == []
    # Deduplicated to 1 per (reason, label): ('roi','car'), ('conf','truck'), ('conf','car')
    assert len(rejs) == 3
    truck_rej = next(r for r in rejs if r["label"] == "truck")
    assert truck_rej["conf"] == 0.34

    # _log_rejections puts high-priority state/conf rejections ahead of background 'roi'/'area'
    cfg = CameraConfig(enabled=True, rtsp_url="rtsp://x/1", speak_on_pc=False)
    watcher = CameraWatcher(config=cfg, snapshot_path=tmp_path / "snap.jpg")
    watcher._log_rejections(rejs, ts=1000.0)
    out = capsys.readouterr().out
    assert out.index("reason=conf label=truck conf=0.34") < out.index("reason=roi label=car")


def test_sink_audio_state_multichannel_and_failed_mute_check(tmp_path: Path):
    from core.camera_watcher import _get_default_sink_audio_state, _play_alert_sound_sync, ensure_alert_sound_wav

    class _Res:
        def __init__(self, rc=0, stdout=""):
            self.returncode = rc
            self.stdout = stdout

    # Multi-channel unbalanced output takes max channel (80%)
    def fake_multich(cmd, **_kwargs):
        if cmd[:2] == ["pactl", "get-sink-mute"]:
            return _Res(0, "Mute: no\n")
        return _Res(0, "Volume: front-left: 26214 / 40% / -23 dB, front-right: 52428 / 80% / -5 dB\n")

    with (
        patch("core.camera_watcher.shutil.which", return_value="/usr/bin/pactl"),
        patch("core.camera_watcher.subprocess.run", side_effect=fake_multich),
    ):
        vol, muted = _get_default_sink_audio_state()
        assert vol == 80
        assert muted is False

    # Failed get-sink-mute fails safe as muted=True so volume is NEVER bumped blindly
    calls: list[list[str]] = []

    def fake_mute_fail(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[:2] == ["pactl", "get-sink-mute"]:
            return _Res(1, "")
        return _Res(0, "")

    wav = ensure_alert_sound_wav(tmp_path / "a.wav")
    with (
        patch("core.camera_watcher.shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c in {"mpv", "pactl"} else None),
        patch("core.camera_watcher.subprocess.run", side_effect=fake_mute_fail),
    ):
        _play_alert_sound_sync(wav, volume=145, min_sink_volume=75)
    assert not any(c[:2] == ["pactl", "set-sink-volume"] for c in calls)


def test_coerce_bool_handles_stringified_json_booleans():
    from core.camera_watcher import _coerce_bool

    assert _coerce_bool("false", True) is False
    assert _coerce_bool("0", True) is False
    assert _coerce_bool("no", True) is False
    assert _coerce_bool("true", False) is True
    assert _coerce_bool("1", False) is True
    assert _coerce_bool(False, True) is False
    assert _coerce_bool(None, False) is False
