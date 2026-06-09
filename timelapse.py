#!/usr/bin/env python3
"""
Timelapse Camera — Raspberry Pi Zero W v1.1
BCM2835 single-core ARM11 @ 1 GHz, 512 MB RAM, legacy camera stack.

Uses the 'picamera' library (NOT picamera2 / libcamera).
Resolution defaults are conservative to respect the limited CPU/RAM.
ffmpeg encodes using the 'ultrafast' preset to finish in reasonable time.
"""

import os
import sys
import time
import signal
import subprocess
import datetime
import pathlib
import shutil

# ---------------------------------------------------------------------------
# Guard: run setup.sh first if not yet configured
# ---------------------------------------------------------------------------
_SCRIPT_DIR = pathlib.Path(__file__).parent.resolve()
_SETUP_FLAG = _SCRIPT_DIR / ".setup_complete"

if not _SETUP_FLAG.exists():
    print("\n  ⚠  First-time setup has not been run.")
    print("  Please run:  sudo bash setup.sh\n")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Lazy import with friendly error messages
# ---------------------------------------------------------------------------
try:
    import picamera  # legacy camera stack — python3-picamera package
except ImportError:
    print("\n  Error: picamera is not installed.")
    print("  Run setup.sh, or manually: sudo apt install python3-picamera")
    print("\n  Note: this app targets the Pi Zero W v1.1 legacy stack.")
    print("  Do NOT use picamera2 — it requires the newer libcamera stack.\n")
    sys.exit(1)

try:
    from tqdm import tqdm
except ImportError:
    class tqdm:  # type: ignore  # minimal fallback
        def __init__(self, total=0, **_):
            self._total = total
            self._n = 0
        def update(self, n=1):
            self._n += n
            pct = int(100 * self._n / self._total) if self._total else 0
            print(f"  Progress: {self._n}/{self._total} ({pct}%)", end="\r")
        def close(self):
            print()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

CYAN   = "\033[0;36m"
GREEN  = "\033[0;32m"
YELLOW = "\033[1;33m"
RED    = "\033[0;31m"
BOLD   = "\033[1m"
NC     = "\033[0m"

# Resolution options — Pi Zero W v1.1 CPU caps practical throughput.
# v1 camera sensor: 2592×1944 (5 MP)
# v2 camera sensor: 3280×2464 (8 MP)
RESOLUTIONS = {
    "1": ((1920, 1080), "1080p  — best quality, slow encoding (~20-30 min/hr)"),
    "2": ((1280,  720), "720p   — good balance (default)"),
    "3": (( 960,  540), "540p   — faster encoding, smaller files"),
    "4": (( 640,  480), "480p   — fastest, minimum SD card use"),
}
DEFAULT_RESOLUTION_KEY = "2"


def banner():
    print(f"{CYAN}")
    print("  ╔══════════════════════════════════════════════════════╗")
    print("  ║    📷  Pi Zero W v1.1 Timelapse Camera  📷           ║")
    print("  ║       (Legacy stack · BCM2835 · 512 MB)              ║")
    print("  ╚══════════════════════════════════════════════════════╝")
    print(f"{NC}")


def prompt_int(message: str, min_val: int = 1, max_val: int = 1_000_000) -> int:
    while True:
        try:
            raw = input(f"  {message}: ").strip()
            val = int(raw)
            if min_val <= val <= max_val:
                return val
            print(f"  {RED}Please enter a value between {min_val} and {max_val}.{NC}")
        except (ValueError, EOFError):
            print(f"  {RED}Invalid input — please enter a whole number.{NC}")


def human_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s   = divmod(rem, 60)
    parts  = []
    if h: parts.append(f"{h}h")
    if m: parts.append(f"{m}m")
    parts.append(f"{s}s")
    return " ".join(parts)


def choose_output_dir() -> pathlib.Path:
    """Prefer an attached USB drive; fall back to ~/timelapse."""
    for mount in pathlib.Path("/media").glob("**"):
        if mount.is_dir() and os.access(mount, os.W_OK):
            return mount / "timelapse"
    return pathlib.Path.home() / "timelapse"


def pick_resolution() -> tuple[int, int]:
    print(f"\n  {BOLD}Output resolution:{NC}")
    for key, (res, label) in RESOLUTIONS.items():
        marker = " (default)" if key == DEFAULT_RESOLUTION_KEY else ""
        print(f"    [{key}] {res[0]}×{res[1]}  {label}{marker}")
    print()
    choice = input(f"  Choose [1-{len(RESOLUTIONS)}, Enter for default]: ").strip()
    if choice not in RESOLUTIONS:
        choice = DEFAULT_RESOLUTION_KEY
    res, label = RESOLUTIONS[choice]
    print(f"  Using: {res[0]}×{res[1]}")
    return res


# ---------------------------------------------------------------------------
# Camera helpers — picamera (legacy)
# ---------------------------------------------------------------------------

def build_camera(resolution: tuple[int, int]) -> picamera.PiCamera:
    """
    Open the legacy PiCamera.
    - framerate=1  keeps the sensor in low-power still mode between captures.
    - awb_mode / exposure_mode set to 'auto' for natural colours.
    - sharpness / contrast mild boost — helps on the v1 sensor.
    """
    cam = picamera.PiCamera(resolution=resolution, framerate=1)
    cam.awb_mode      = "auto"
    cam.exposure_mode = "auto"
    cam.meter_mode    = "average"
    cam.sharpness     = 25   # range -100..100
    cam.contrast      = 10   # range -100..100
    cam.image_effect  = "none"
    return cam


# ---------------------------------------------------------------------------
# Core capture loop
# ---------------------------------------------------------------------------

_STOP_REQUESTED = False


def _handle_signal(signum, frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    print(f"\n  {YELLOW}Interrupt received — stopping after current frame...{NC}")


def capture_session(
    interval_s: int,
    duration_min: int,
    resolution: tuple[int, int],
    photo_dir: pathlib.Path,
) -> list[pathlib.Path]:
    """
    Capture JPEG stills at *interval_s* second intervals for *duration_min* minutes.
    Returns list of captured file paths in order.
    """
    global _STOP_REQUESTED
    _STOP_REQUESTED = False

    signal.signal(signal.SIGINT,  _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    photo_dir.mkdir(parents=True, exist_ok=True)

    duration_s    = duration_min * 60
    total_photos  = max(1, duration_s // interval_s)
    captured: list[pathlib.Path] = []

    print(f"\n  {BOLD}Session summary{NC}")
    print(f"  ├─ Interval    : {interval_s}s")
    print(f"  ├─ Duration    : {duration_min} min ({human_duration(duration_s)})")
    print(f"  ├─ Resolution  : {resolution[0]}×{resolution[1]}")
    print(f"  ├─ Est. photos : ~{total_photos}")
    print(f"  └─ Output dir  : {photo_dir}")
    print()

    print(f"  {CYAN}Initialising legacy camera (allow 3 s for auto-exposure)...{NC}")

    with build_camera(resolution) as cam:
        # Warm-up — let AWB and AE converge before first shot
        time.sleep(3)

        start_time = time.monotonic()
        end_time   = start_time + duration_s

        bar = tqdm(
            total=total_photos,
            unit="photo",
            bar_format="  {l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}]",
            ncols=70,
        )

        photo_num  = 0
        next_shot  = start_time

        try:
            while not _STOP_REQUESTED:
                now = time.monotonic()
                if now >= end_time:
                    break

                if now >= next_shot:
                    photo_num += 1
                    filename = photo_dir / f"frame_{photo_num:06d}.jpg"

                    # capture_continuous is lighter on the BCM2835 bus than
                    # repeated open/close, but for simplicity we use capture().
                    # use_video_port=False → full-resolution still pipeline.
                    cam.capture(str(filename), format="jpeg", use_video_port=False)
                    captured.append(filename)
                    bar.update(1)
                    next_shot += interval_s

                # Sleep in short bursts so Ctrl+C is responsive
                remaining = next_shot - time.monotonic()
                if remaining > 0:
                    time.sleep(min(0.25, remaining))

        finally:
            bar.close()

    if _STOP_REQUESTED:
        print(f"\n  {YELLOW}Capture stopped early — {len(captured)} frames saved.{NC}")
    else:
        print(f"\n  {GREEN}Capture complete — {len(captured)} frames saved.{NC}")

    return captured


# ---------------------------------------------------------------------------
# Video compilation
# ---------------------------------------------------------------------------

def compile_video(
    photo_dir: pathlib.Path,
    output_path: pathlib.Path,
    fps: int = 24,
) -> pathlib.Path:
    """
    Compile JPEG frames → H.264 MP4 using ffmpeg.

    On the BCM2835 (single-core ARM11 @ 1 GHz) encoding is CPU-bound.
    'ultrafast' preset sacrifices a little file size for much shorter
    encode time, which is the right trade-off on this hardware.
    Encoding ~2500 frames at 720p still takes ~5-10 minutes.
    """
    print(f"\n  {CYAN}Compiling video ({fps} fps) — this will take several minutes on BCM2835...{NC}")
    print(f"  Output: {output_path}")

    if not shutil.which("ffmpeg"):
        raise EnvironmentError("ffmpeg not found — run: sudo apt install ffmpeg")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "ffmpeg",
        "-y",
        "-framerate", str(fps),
        "-i", str(photo_dir / "frame_%06d.jpg"),
        "-c:v", "libx264",
        "-preset", "ultrafast",   # critical on single-core BCM2835
        "-crf", "28",             # slightly lower quality vs default 23,
                                  # saves SD card space & encode time
        "-pix_fmt", "yuv420p",    # broad player compatibility
        "-movflags", "+faststart",
        str(output_path),
    ]

    result = subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )

    if result.returncode != 0:
        print(f"  {RED}ffmpeg error:{NC}")
        for line in result.stderr.strip().splitlines()[-20:]:
            print(f"    {line}")
        raise RuntimeError("ffmpeg failed — see output above.")

    size_mb = output_path.stat().st_size / 1_048_576
    print(f"  {GREEN}Video saved ({size_mb:.1f} MB): {output_path}{NC}")
    return output_path


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    banner()

    # ── Parameters ──────────────────────────────────────────────────────────
    print(f"{YELLOW}── Session Parameters ──────────────────────────────────────────────────{NC}\n")

    interval_s   = prompt_int("Photo interval in seconds (e.g. 10)", min_val=1, max_val=3600)
    duration_min = prompt_int("Session duration in minutes (e.g. 30)", min_val=1, max_val=1440)
    resolution   = pick_resolution()

    # Playback FPS
    print()
    use_custom_fps = input("  Custom playback FPS? [default 24, press Enter to skip]: ").strip()
    fps = 24
    if use_custom_fps:
        try:
            fps = max(1, min(60, int(use_custom_fps)))
        except ValueError:
            fps = 24
    print(f"  Playback FPS: {fps}")

    # ── Output paths ─────────────────────────────────────────────────────────
    timestamp  = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    base_dir   = choose_output_dir()
    session_dir = base_dir / timestamp
    photo_dir  = session_dir / "frames"
    video_path = session_dir / f"timelapse_{timestamp}.mp4"

    # ── Estimates ────────────────────────────────────────────────────────────
    total_frames  = (duration_min * 60) // interval_s
    video_seconds = total_frames / fps

    # Very rough encode-time estimate: ~0.3 s per frame at 720p ultrafast on BCM2835
    encode_est_s  = total_frames * 0.3
    if resolution[0] > 1280:
        encode_est_s *= 2.5   # 1080p is significantly heavier

    print(f"\n  Est. video length  : {human_duration(video_seconds)} at {fps} fps")
    print(f"  Est. encode time   : ~{human_duration(encode_est_s)} (BCM2835 is slow)")
    print(f"  Output directory   : {session_dir}\n")

    input(f"  {BOLD}Press Enter to start — Ctrl+C to stop early...{NC} ")

    # ── Capture ───────────────────────────────────────────────────────────────
    print(f"\n{YELLOW}── Capturing ───────────────────────────────────────────────────────────{NC}")
    captured = capture_session(interval_s, duration_min, resolution, photo_dir)

    if not captured:
        print(f"  {RED}No frames were captured. Exiting.{NC}\n")
        sys.exit(1)

    # ── Compile ───────────────────────────────────────────────────────────────
    print(f"\n{YELLOW}── Compiling Video ─────────────────────────────────────────────────────{NC}")
    try:
        compile_video(photo_dir, video_path, fps=fps)
    except (EnvironmentError, RuntimeError) as exc:
        print(f"  {RED}Compilation failed: {exc}{NC}")
        print(f"  Frames are preserved at: {photo_dir}")
        sys.exit(1)

    # ── Done ──────────────────────────────────────────────────────────────────
    print()
    print(f"{GREEN}══ All done! ═══════════════════════════════════════════════════════════{NC}")
    print(f"  Frames : {photo_dir}")
    print(f"  Video  : {video_path}")
    print()

    keep = input("  Keep raw JPEG frames? [Y/n]: ").strip().lower()
    if keep in ("n", "no"):
        shutil.rmtree(photo_dir)
        print(f"  {YELLOW}Frames deleted.{NC}")
    else:
        print("  Frames kept.")
    print()


if __name__ == "__main__":
    main()
