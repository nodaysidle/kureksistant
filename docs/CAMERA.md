# Local RTSP camera watcher

The camera watcher is opt-in. It reads one RTSP stream, runs a local ONNX YOLO detector on the CPU (full-frame inference with post-inference ROI filtering), optionally classifies arrivals with Gemini Vision to distinguish the owner's car from visitors, and alerts when an arriving vehicle enters the courtyard.

## Configuration

Create `~/.config/kurek/camera.json` and restrict it to your user (`chmod 600`). Replace the placeholder URL with your camera's address and credentials.

```json
{
  "enabled": true,
  "name": "Entrance",
  "rtsp_url": "rtsp://user:password@camera-address:554/stream",
  "roi": [0.14, 0.15, 0.72, 0.88],
  "poll_seconds": 2.0,
  "confidence": 0.42,
  "clear_confidence": 0.25,
  "confirm_frames": 2,
  "clear_frames": 3,
  "cooldown_seconds": 60,
  "min_full_area": 0.04,
  "allow_stationary_entry": true,
  "interframe_motion_threshold": 0.0,
  "alert_classes": ["car", "truck", "bus"],
  "intra_op_threads": 4,
  "vision_verify": true,
  "owner_vehicles": ["silver/gray hatchback parked in the courtyard"],
  "owner_vehicle_images": ["~/.config/kurek/owner_cars/my_car.jpg"],
  "owner_car_mode": "quiet",
  "speak_on_pc": true,
  "unknown_car_sound_enabled": true,
  "unknown_car_sound_volume": 145,
  "unknown_car_min_sink_volume": 75
}
```

| Key | Default in code | Meaning |
|---|---|---|
| `roi` | `[0.14, 0.15, 0.72, 0.88]` | Region of interest as `[x1, y1, x2, y2]` in fractions of the frame, applied post-inference so cars near the ROI edge or pillars are not clipped. |
| `poll_seconds` | `2.0` | Target seconds between frames (minimum `0.5`). |
| `confidence` | `0.42` | Detection threshold for novel arrivals. |
| `clear_confidence` | `0.25` | Lower hysteresis threshold used while tracking parked vehicles. |
| `confirm_frames` | `2` | Consecutive detections needed before an arrival is reported. |
| `clear_frames` | `3` | Consecutive frames with no vehicle needed before a stationary vehicle clears. |
| `cooldown_seconds` | `60` | Minimum gap between alerts. |
| `min_full_area` | `0.04` | Minimum bounding-box fraction of the full frame. |
| `allow_stationary_entry` | `true` | Allow a newly arrived car that stops within a single ~3 s RTSP poll interval to trigger once, then register as stationary. |
| `interframe_motion_threshold` | `0.0` | Optional pixel-diff gate between consecutive frames (`0.0` disables it so cars stopping quickly are not dropped). |
| `alert_classes` | `["car", "truck", "bus"]` | COCO vehicle labels eligible to trigger alerts (prevents `car <-> truck <-> bus` flips on dark SUVs/hatchbacks from breaking `confirm_frames`). Standalone people never trigger alerts. |
| `model_name` / `model_path` | Auto (`yolo11s.onnx`, fallback `yolov8n.onnx`) | ONNX model under `~/.local/share/kurek/models/` or explicit path. Must be a raw `nms=False` YOLOv8/YOLO11 export. Input resolution is inferred dynamically from the ONNX input tensor. |
| `intra_op_threads` | `4` | ONNX Runtime CPU intra-op threads (capped safely to CPU count / 8). |
| `vision_verify` | `false` | Opt-in Gemini Vision arrival classification (`gemini-flash-lite-latest`, fallback `gemini-3.5-flash-lite`, 12 s timeout, fail-open to unknown car). |
| `owner_vehicles` | `[]` | Text descriptions of the owner's car(s) for Vision matching. |
| `owner_vehicle_images` | `[]` | Local reference photo paths of the owner's car(s) passed alongside the live frame and vehicle crop. |
| `owner_car_mode` | `"quiet"` | How to handle the owner's car: `"quiet"` (normal desktop toast only, no loud chime or TTS), `"normal"` (normal toast + TTS, no loud chime), or `"ignore"` (suppress alert while remembering it as stationary). |
| `speak_on_pc` | `true` | Speak the arrival announcement on the PC via `core.tts.announce`. |
| `unknown_car_sound_enabled` | `true` | Play a distinct loud chime on the PC when a non-owner (unknown) car arrives. |
| `unknown_car_sound_path` | `""` | Optional custom audio file; when empty, Kurek synthesizes and caches a hot-mastered (-1 dBFS) dual-tone triple-pulse WAV at `~/.cache/kurek/unknown_car_alert.wav`. |
| `unknown_car_sound_volume` | `145` | Stream volume percentage (`10`–`200`) passed to a dedicated one-shot `mpv` PipeWire stream with `--af=alimiter=limit=0.95` (never touches `kurek_mpv.sock` or active TTS). Falls back to `paplay` / `pw-play` / `aplay`. |
| `unknown_car_min_sink_volume` | `75` | Minimum master sink volume percentage (`0` disables). If unmuted and below floor, temporarily raises `@DEFAULT_SINK@` via `pactl` for the chime and restores it in `finally`. |

## Behaviour

- **Vehicles only.** Standalone animals and people never trigger alerts. People walking near or exiting a car never suppress the overlapping vehicle detection, and when `vision_verify` is enabled, Vision includes people count and vehicle description in the car arrival alert.
- **One alert per arrival.** Confirmed arrivals are recorded in `stationary_boxes` (persisted in `~/.cache/kurek/camera_state.json`) so parked cars do not re-alert. Reference background blending pauses while unconfirmed vehicle candidates are present so a car is never absorbed into the background before confirming.
- **Differentiated PC alerts.** Unknown (non-owner) cars trigger a loud dedicated chime, a critical `notify-send` toast with snapshot, and a spoken announcement. Owner cars follow `owner_car_mode`.
- **Phone alert.** Pushes a photo notification (including `is_owner_car`, `vehicle_description`, and `people_count`) to Kurek Remote over Tailscale through `/remote/alerts`. The snapshot comes from `/remote/camera/snapshot`.
- **Observability.** Rejected vehicle candidates are logged with rate-limited structured reasons (`conf`, `roi`, `area`, `geometry`, `exclude_zone`, `class`, `stationary`, `motion`, `direction`, `vision`, `owner_car`).
- **Archive.** Timestamped snapshots go to `~/Downloads/KUREK/doorcam/` on the PC and to the phone's `Pictures/doorcam/`.

## Commands

Ask Kurek, or use the Kurek Remote app:

- "Check the entrance camera" for a live check.
- "Mute entrance alerts for an hour", and "unmute entrance alerts".
- "Entrance camera status".

The camera name in these phrases is the `name` in your `camera.json`.
