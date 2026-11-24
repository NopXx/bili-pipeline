#!/usr/bin/env python3
"""Validate downloaded media, build HLS with the selected profile, then upload."""
import json
import os

import atomic_file
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
PREP = ROOT / "public" / "prep-hls.sh"
PUSH = ROOT / "scripts" / "drive_push.mjs"
DRIVE_UPLOAD = ROOT / "scripts" / "drive_upload.mjs"
RCLONE_REMOTE = os.environ.get("BILI_RCLONE_REMOTE", "").rstrip("/")
DOWNLOADS = Path(os.environ.get("BILI_DOWNLOADS_DIR", "/opt/bili-downloads")).resolve()
HLS_ROOT = Path(os.environ.get("BILI_HLS_DIR", "/opt/bili-hls")).resolve()


def find_bash():
    """A bash that can actually run prep-hls.sh (override with BILI_BASH).

    On Windows a bare `bash` is the WSL relay, which fails with no distro
    installed; prefer Git Bash, else whatever is on PATH.
    """
    override = os.environ.get("BILI_BASH")
    if override:
        return override
    if os.name == "nt":
        for candidate in (r"C:\Program Files\Git\bin\bash.exe",
                          r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if os.path.isfile(candidate):
                return candidate
    return "bash"


def to_bash_path(path):
    """ MSYS/Git Bash wants POSIX paths (D:\\movie\\x -> /d/movie/x)."""
    text = str(path).replace("\\", "/")
    if len(text) >= 3 and text[1] == ":" and text[0].isalpha() and text[2] == "/":
        return f"/{text[0].lower()}/{text[3:]}"
    return text


# rclone --stats-one-line summary. Newer builds print
# `208.382 MiB / 8.501 GiB, 2%, 32.095 MiB/s, ETA 4m24s`; older ones (e.g.
# Ubuntu's apt package) print `188.371M / 13.341 GBytes, 1%, 38.707 MBytes/s`.
# The NOTICE prefix varies by version too, so only the summary is matched.
_SIZE = r"[\d.]+\s*(?:[kKMGTPE]i?(?:B|Bytes)?|B|Bytes)?"
RCLONE_STATS = re.compile(
    rf"({_SIZE})\s*/\s*({_SIZE}),\s*(\d{{1,3}})%,\s*([\d.]+\s*[kKMGTPE]?i?(?:B|Bytes)/s)(?:,\s*ETA\s+([^\s,]+))?"
)


def update_state(path, **values):
    data = {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    data.update(values)
    temporary = Path(str(path) + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    atomic_file.replace(temporary, path)


def probe(path):
    raw = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_streams", "-show_format",
        "-of", "json", str(path),
    ], text=True, encoding="utf-8", errors="replace")
    return json.loads(raw)


def duration(stream):
    try:
        return float(stream.get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0


def validate(path):
    info = probe(path)
    video = next((x for x in info.get("streams", []) if x.get("codec_type") == "video"), None)
    audio = next((x for x in info.get("streams", []) if x.get("codec_type") == "audio"), None)
    if not video:
        raise RuntimeError(f"no video stream: {path.name}")
    vd = duration(video)
    ad = duration(audio) if audio else vd
    total = duration(info.get("format", {}))
    if not vd:
        vd = total
    if audio and vd and ad and abs(vd - ad) > max(5.0, total * 0.01):
        raise RuntimeError(
            f"media validation failed: video {vd:.1f}s but audio {ad:.1f}s; "
            "the download is incomplete or corrupt"
        )
    print(f"validated: {path.name} | {video.get('codec_name')} {video.get('width')}x{video.get('height')} | {total:.1f}s", flush=True)
    return total


def _human_speed(bytes_per_sec):
    try:
        bps = float(bytes_per_sec)
    except (TypeError, ValueError):
        return ""
    if bps >= 1e6:
        return f"{bps / 1e6:.1f} MB/s"
    if bps >= 1e3:
        return f"{bps / 1e3:.0f} KB/s"
    return f"{int(bps)} B/s"


def run_with_progress(command, env, total, label, state_path):
    proc = subprocess.Popen(
        command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    last_percent = -1
    last_hls_log_at = 0.0
    upload_total = 0
    upload_done = 0
    assert proc.stdout is not None
    for line in proc.stdout:
        text = line.rstrip()
        # A child can stream a byte-level percent with an optional bytes/sec speed
        # (drive_upload.mjs does this every 2s so a multi-GB upload's bar and speed
        # move instead of sitting idle). It already throttles, so each marker is
        # emitted as-is (not deduped) and the raw marker line is not echoed.
        pct_marker = re.match(r"UPLOAD_PCT\s+(\d+)(?:\s+(\d+))?", text)
        if pct_marker:
            percent = min(100, int(pct_marker.group(1)))
            speed = f" {_human_speed(pct_marker.group(2))}" if pct_marker.group(2) else ""
            print(f"{label} | {percent}% |{speed}", flush=True)
            update_state(state_path, progress=percent, speed=speed.strip())
            last_percent = percent
            continue
        rclone_progress = RCLONE_STATS.search(text) if label == "UPLOAD" else None
        if rclone_progress:
            percent = min(100, int(rclone_progress.group(3)))
            # The log keeps one line per percent; the state file gets every
            # reading so the queue card's speed and ETA stay live.
            eta = rclone_progress.group(5)
            update_state(
                state_path, progress=percent, speed=rclone_progress.group(4),
                done=rclone_progress.group(1), total=rclone_progress.group(2),
                eta=eta if eta and eta != "-" else "",
            )
            if percent != last_percent:
                print(
                    f"UPLOAD | {percent}% | {rclone_progress.group(4)} "
                    f"· {rclone_progress.group(1)} / {rclone_progress.group(2)}",
                    flush=True,
                )
                last_percent = percent
            continue
        # hls-prep reports `[bar] 12.34% 00:14:54 / 02:00:51 300 fps 12x`.
        # It does not emit ffmpeg's `time=`, and its terminal bar can include
        # control/ANSI sequences. Keep only compact, whole-percent milestones
        # in the job log while mirroring the value to the state file.
        hls_progress = None
        if label == "HLS":
            clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
            hls_progress = re.search(
                r"(?<!\d)(\d{1,3}(?:\.\d+)?)%\s+"
                r"(\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)\s*/\s*"
                r"(\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)",
                clean,
            )
        if hls_progress:
            percent = min(100, int(float(hls_progress.group(1))))
            now = time.monotonic()
            eta_seconds = None
            speed_match = re.search(r"(\d+(?:\.\d+)?)x\s*$", clean)
            if speed_match:
                speed_factor = float(speed_match.group(1))
                if speed_factor > 0:
                    def seconds(value):
                        hours, minutes, seconds = value.split(":")
                        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

                    media_remaining = max(0.0, seconds(hls_progress.group(3)) - seconds(hls_progress.group(2)))
                    eta_seconds = int(media_remaining / speed_factor + 0.5)
            if now - last_hls_log_at >= 1.0 or percent == 100:
                # Keep hls-prep's own bar, elapsed time, fps and speed visible
                # at most once per second, even within the same whole percent.
                print(clean, flush=True)
                last_hls_log_at = now
                update_state(state_path, progress=percent, eta_seconds=eta_seconds)
            elif percent != last_percent:
                update_state(state_path, progress=percent, eta_seconds=eta_seconds)
            if percent != last_percent:
                last_percent = percent
            continue
        print(text, flush=True)
        percent = None
        # Upload with no byte stream falls back to a count: drive_push announces
        # the file count up front and we advance one step per uploaded piece.
        marker = re.match(r"\s*to upload:\s*(\d+)", text)
        if marker:
            upload_total = int(marker.group(1))
        elif upload_total and text.lstrip().startswith("uploaded "):
            upload_done += 1
            percent = min(100, int(upload_done * 100 / upload_total))
        elif total:
            match = re.search(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", text)
            if match:
                elapsed = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
                percent = min(100, int(elapsed * 100 / total))
        if percent is not None and percent != last_percent:
            # Trailing pipe keeps the web UI's `| N% |` progress regex matching,
            # and the mirrored state value survives even when the live log tail
            # scrolls past the last percent line during a long, slow encode.
            print(f"{label} | {percent}% |", flush=True)
            update_state(state_path, progress=percent)
            last_percent = percent
    code = proc.wait()
    if code:
        raise subprocess.CalledProcessError(code, command)


def ladder_bitrates(value, keep=None):
    """'1080=8M,720:4M' -> '1080:8M,720:4M' (hls-prep's HEIGHT:RATE), optionally filtered.

    A bitrate only ever contains digits, a decimal point and a k/M suffix, so
    drop anything else from the rate. A stray IME character (e.g. a Thai vowel
    sign pasted in front of "6M", giving "ุ6M") would otherwise travel all
    the way to ffmpeg's -b:v and fail the whole encode with an unparseable value.
    """
    pairs = []
    for pair in str(value or "").split(","):
        height, _, rate = pair.replace("=", ":").partition(":")
        height = height.strip()
        rate = re.sub(r"[^0-9kKmM.]", "", rate)
        if height and rate and (keep is None or height in keep):
            pairs.append(f"{height}:{rate}")
    return ",".join(pairs)


def engine_env(config):
    """Translate a web HLS profile into prep-hls.sh (hls-prep) environment knobs.

    hls-prep has no single-rendition height or HDR mode switches; those are
    expressed as ladders: an encode at a chosen height is a one-rung ladder,
    "HDR Auto" keeps the source as the 'raw' rung beside 1080/720 SDR rungs,
    and "Preserve HDR" is a source-resolution HEVC Main 10 'hdr' rung.
    Encoded modes force a re-encode, because hls-prep otherwise stream-copies
    an H.264 source (including a ladder's top rung).
    """
    env = {}

    def put(name, value):
        if value not in (None, "", False, "auto"):
            env[name] = "1" if value is True else str(value)

    height = int(config.get("height") or 0)
    rate = config.get("video_bitrate")
    if config.get("auto_hdr"):
        env.update(PREP_LADDER="1", PREP_LADDER_HEIGHTS="raw,1080,720", PREP_FORCE_VIDEO_ENCODE="1", PREP_GPU_TONEMAP="1")
        put("PREP_LADDER_BITRATES", ladder_bitrates(config.get("ladder_bitrates"), {"1080", "720"}))
    elif config.get("preserve_hdr"):
        env.update(PREP_LADDER="1", PREP_LADDER_HEIGHTS="hdr")
        put("PREP_HDR_BITRATE", rate)
    elif config.get("ladder"):
        env.update(PREP_LADDER="1", PREP_FORCE_VIDEO_ENCODE="1")
        put("PREP_LADDER_HEIGHTS", config.get("ladder_heights"))
        put("PREP_LADDER_BITRATES", ladder_bitrates(config.get("ladder_bitrates")))
        # The 'hdr' rung (source-resolution HEVC Main 10 HDR) takes its own bitrate, not a ladder entry.
        put("PREP_HDR_BITRATE", config.get("hdr_bitrate"))
    elif config.get("reencode"):
        env["PREP_FORCE_VIDEO_ENCODE"] = "1"
        if height:
            env.update(PREP_LADDER="1", PREP_LADDER_HEIGHTS=str(height))
            put("PREP_LADDER_BITRATES", f"{height}:{rate}" if rate else "")
        else:
            put("PREP_VIDEO_BITRATE", rate)
    elif config.get("copy_video"):
        env["PREP_COPY_VIDEO"] = "1"
    put("PREP_GPU_TONEMAP", config.get("gpu_tonemap"))
    for key, name in (("copy_audio", "PREP_COPY_AUDIO"), ("audio_bitrate", "PREP_AUDIO_BITRATE"),
                      ("audio_channels", "PREP_AUDIO_CHANNELS"), ("segment_seconds", "PREP_SEGMENT_SECONDS"),
                      ("poster_seconds", "PREP_POSTER_SECONDS")):
        put(name, config.get(key))
    # A list picks subtitle tracks by "language|title" (empty = none); no list keeps them all.
    subtitles = config.get("subtitles")
    if isinstance(subtitles, list):
        env.update(PREP_SUBTITLE_FILTER="1", PREP_SUBTITLES="\n".join(str(key) for key in subtitles))
    return env


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: process_media.py config.json state.json")
    config_path, state_path = map(Path, sys.argv[1:])
    config = json.loads(config_path.read_text(encoding="utf-8"))
    files = [Path(item).resolve() for item in config.get("files", [])]
    if not files:
        raise RuntimeError("no downloaded files selected")
    for path in files:
        if DOWNLOADS not in path.parents or not path.is_file():
            raise RuntimeError(f"invalid downloaded file: {path}")

    env = {**os.environ, **engine_env(config)}
    if os.name == "nt":
        # Git Bash has no python3 (Windows Python ships python.exe only, and
        # the Store stub called python3 cannot execute), so the engine would
        # fall back to a minimal manifest. Point python3 at this interpreter
        # with an extensionless wrapper (a .cmd is invisible to MSYS bash).
        shim_dir = Path(tempfile.gettempdir()) / "bili-pipeline-bin"
        try:
            shim_dir.mkdir(exist_ok=True)
            shim = shim_dir / "python3"
            if not shim.is_file():
                shim.write_text(
                    "#!/bin/sh\nexec \"" + to_bash_path(sys.executable) + "\" \"$@\"\n",
                    encoding="utf-8", newline="\n",
                )
            env["PATH"] = str(shim_dir) + os.pathsep + env.get("PATH", "")
        except OSError as exc:
            print(f"warning: cannot install python3 shim ({exc}); manifest falls back", flush=True)

    # Upload the original files straight to Drive, no HLS conversion. Each file
    # lands in its own sub-folder (drive_upload.mjs), and the per-file "uploaded"
    # lines drive the same progress bar as an HLS upload.
    if config.get("upload_source"):
        update_state(state_path, phase="upload", status="running", progress=0, files=[str(x) for x in files])
        try:
            print(f"==> uploading: {len(files)} source file(s) to Drive", flush=True)
            if RCLONE_REMOTE:
                for index, source in enumerate(files, 1):
                    dest = f"{RCLONE_REMOTE}/{source.stem}/{source.name}"
                    run_with_progress(["rclone", "copyto", str(source), dest,
                                       "--stats=5s", "--stats-one-line", "--stats-log-level", "NOTICE"],
                                      env, 0, "UPLOAD", state_path)
                    update_state(state_path, progress=int(index * 100 / len(files)))
            else:
                folder_id = env.get("DRIVE_FOLDER_ID")
                if not folder_id:
                    raise RuntimeError("DRIVE_FOLDER_ID is not configured")
                run_with_progress(
                    ["node", str(DRIVE_UPLOAD), folder_id, *[str(x) for x in files]],
                    env, 0, "UPLOAD", state_path,
                )
            update_state(state_path, phase="completed", status="completed", progress=100)
            print("==> all selected files uploaded", flush=True)
        except Exception as exc:
            update_state(state_path, phase="failed", status="failed", error=str(exc))
            raise
        return

    # Conversion and Drive transfer are separate queue lanes. Keep every HLS
    # bundle until the upload worker confirms transfer (or the user removes it).
    job_id = config_path.name.split(".", 1)[0]
    parent = HLS_ROOT / job_id
    parent.mkdir(parents=True, exist_ok=True)
    outputs = []
    update_state(state_path, phase="validating", status="running", files=[str(x) for x in files], outputs=[])
    try:
        for index, source in enumerate(files, 1):
            total = validate(source)
            print(f"==> [{index}/{len(files)}] preparing HLS: {source.name}", flush=True)
            output = parent / source.stem.rstrip(" .")
            update_state(state_path, phase="hls", current_file=str(source), progress=0, eta_seconds=None)
            run_with_progress([find_bash(), to_bash_path(PREP), to_bash_path(source),
                               to_bash_path(output)], env, total, "HLS", state_path)
            outputs.append(str(output.resolve()))
            update_state(state_path, outputs=outputs)
        update_state(state_path, phase="converted", status="completed", progress=100, outputs=outputs, eta_seconds=None)
        print("==> HLS conversion completed; upload is a separate queued job", flush=True)
    except Exception as exc:
        update_state(state_path, phase="failed", status="failed", error=str(exc))
        raise


if __name__ == "__main__":
    main()
