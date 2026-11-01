#!/usr/bin/env python3
"""Anime4K restore of downloaded videos on the GPU, as a convert-lane job.

    anime4k_upscale.py config.json state.json
    anime4k_upscale.py --preview FILE SECONDS MODEL CLAMP(0|1) [HEIGHT]   # JSON with before/after JPEGs

The preview's "after" is at strength 1; the page blends it with "before" for
any strength, which is exactly what the encode does (see Anime4KRestore).

Two engines run the same Anime4K GLSL shaders. Where ffmpeg has libplacebo and
a Vulkan device (a desktop GPU), one ffmpeg does it all through mpv's own
renderer, about 3x faster. Elsewhere (Colab, Kaggle: CUDA but no Vulkan) the
shaders run in PyTorch (anime4k_torch.py): one ffmpeg
decodes the source to raw P010 frames (NVDEC when it can), the GPU restores
them, and a second ffmpeg encodes the video (NVENC, else x265) while copying
every other stream of the source (audio, subtitles, fonts, chapters) as-is,
with the source's default/forced flags. Each output is
BILI_DOWNLOADS_DIR/anime4k/<job>/<source name>.mkv.
"""
import base64
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from process_media import DOWNLOADS, update_state, validate  # noqa: E402

SHADERS = ROOT / "anime4k_shaders"
MODELS = {
    "M": "Anime4K_Restore_CNN_M.glsl", "L": "Anime4K_Restore_CNN_L.glsl",
    "VL": "Anime4K_Restore_CNN_VL.glsl", "UL": "Anime4K_Restore_CNN_UL.glsl",
    "Soft_M": "Anime4K_Restore_CNN_Soft_M.glsl", "Soft_L": "Anime4K_Restore_CNN_Soft_L.glsl",
    "Soft_VL": "Anime4K_Restore_CNN_Soft_VL.glsl",
}
# Copied audio is ready at once while the video still waits on Anime4K and the
# encoder, so by default the muxer gives up waiting after 10 s and writes
# seconds of audio first. VLC then takes every video frame as late and drops
# it (sound, no picture). 0 = always interleave strictly by timestamp.
INTERLEAVE = ["-max_interleave_delta", "0"]
DISPOSITIONS = ("default", "dub", "original", "comment", "lyrics", "karaoke", "forced",
                "hearing_impaired", "visual_impaired", "captions", "descriptions")


# ------------------------------------------------------------------ probing ---
def probe(path):
    raw = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-show_chapters",
                                   "-of", "json", str(path)], text=True, encoding="utf-8", errors="replace")
    return json.loads(raw)


def rate(value):
    try:
        num, _, den = str(value).partition("/")
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def video_stream(info):
    return next((s for s in info["streams"] if s.get("codec_type") == "video"
                 and not (s.get("disposition") or {}).get("attached_pic")), None)


def check_source(info, path):
    video = video_stream(info)
    if not video:
        raise RuntimeError(f"no video stream: {path.name}")
    width, height = int(video["width"]), int(video["height"])
    if width % 2 or height % 2:
        raise RuntimeError(f"odd frame size {width}x{height} is not supported")
    if video.get("color_transfer") in ("smpte2084", "arib-std-b67"):
        raise RuntimeError("HDR video is not supported (Anime4K works on SDR)")
    fps = video.get("r_frame_rate") or video.get("avg_frame_rate")
    if not rate(fps):
        raise RuntimeError("cannot read the frame rate")
    if video.get("avg_frame_rate") and abs(rate(video["avg_frame_rate"]) - rate(fps)) > 0.01 * rate(fps):
        print(f"warning: variable frame rate ({video['avg_frame_rate']} avg vs {fps}); output is constant {fps}", flush=True)
    duration = float(info.get("format", {}).get("duration") or video.get("duration") or 0)
    frames = int(video.get("nb_frames") or 0) or int(round(duration * rate(fps)))
    return video, width, height, fps, frames


def output_size(width, height, target):
    if not target or int(target) == height:
        return width, height
    target = int(target)
    return int(round(width * target / height / 2)) * 2, target


# ------------------------------------------------------------------ ffmpeg ---
_ENCODER = None


def pick_encoder(choice):
    """'nvenc' / 'x265', or 'auto': NVENC when a one-frame test encode works."""
    global _ENCODER
    if choice in ("nvenc", "x265"):
        return choice
    if _ENCODER is None:
        test = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
                               "-pix_fmt", "p010le", "-c:v", "hevc_nvenc", "-profile:v", "main10", "-f", "null", "-"],
                              capture_output=True, timeout=60, check=False)
        _ENCODER = "nvenc" if test.returncode == 0 else "x265"
    return _ENCODER


_PASSTHROUGH = None


def passthrough_flag():
    """Keep every decoded frame as-is: -fps_mode (ffmpeg 5.1+) or the older -vsync
    (Colab's apt ffmpeg is 4.4)."""
    global _PASSTHROUGH
    if _PASSTHROUGH is None:
        test = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "color=s=64x64:d=0.1",
                               "-fps_mode", "passthrough", "-f", "null", "-"], capture_output=True, timeout=60, check=False)
        _PASSTHROUGH = ["-fps_mode", "passthrough"] if test.returncode == 0 else ["-vsync", "passthrough"]
    return _PASSTHROUGH


def decoder_command(source, hwaccel, seek=None, frames=None):
    command = ["ffmpeg", "-v", "error", "-nostdin"]
    if hwaccel:
        command += ["-hwaccel", "cuda"]
    if seek is not None:
        command += ["-ss", str(seek)]
    command += ["-i", str(source), "-map", "0:v:0", *passthrough_flag()]
    if frames:
        command += ["-frames:v", str(frames)]
    return command + ["-f", "rawvideo", "-pix_fmt", "p010le", "-"]


def encoder_command(source, info, video, size, fps, config, encoder, output):
    width, height = size
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y"]
    start = float(video.get("start_time") or 0)
    if start > 0:
        command += ["-itsoffset", f"{start:.6f}"]
    # The raw frames are BT.709 limited range (rgb_to_p010). Say so on the
    # input: the same flags as output options make ffmpeg insert its own colour
    # conversion, which darkened the picture and shifted frames.
    command += ["-f", "rawvideo", "-pix_fmt", "p010le", "-s", f"{width}x{height}", "-r", fps,
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
                "-i", "-",
                "-i", str(source),
                # the new video, then every source stream except its own (non-cover) video
                "-map", "0:v:0", "-map", "1", "-map", "-1:V", "-map_metadata", "1", "-map_chapters", "1",
                "-c", "copy", *INTERLEAVE]
    cq = str(int(config.get("cq") or 19))
    if encoder == "nvenc":
        command += ["-c:v:0", "hevc_nvenc", "-preset", str(config.get("preset") or "p6"), "-profile:v", "main10",
                    "-rc", "vbr", "-cq", cq, "-b:v", "0"]
    else:
        command += ["-c:v:0", "libx265", "-preset", "medium", "-crf", cq, "-pix_fmt", "yuv420p10le",
                    "-x265-params", "log-level=error"]
    tags = video.get("tags") or {}
    for key in ("language", "title"):
        if tags.get(key):
            command += [f"-metadata:s:v:0", f"{key}={tags[key]}"]
    # ffmpeg would otherwise make up default flags (e.g. turn the first subtitle
    # on); give every output stream exactly the source's flags.
    kept = [video] + [s for s in info["streams"] if not (s.get("codec_type") == "video"
                                                         and not (s.get("disposition") or {}).get("attached_pic"))]
    for index, stream in enumerate(kept):
        flags = [name for name in DISPOSITIONS if (stream.get("disposition") or {}).get(name)]
        if (stream.get("disposition") or {}).get("attached_pic"):
            flags.append("attached_pic")
        command += [f"-disposition:{index}", "+".join(flags) or "0"]
    return command + [str(output)]


# ----------------------------------------------------------------- restore ---
def load_model(name, clamp, strength=1.0):
    import torch
    from anime4k_torch import Anime4KRestore
    if name not in MODELS:
        raise RuntimeError(f"unknown Anime4K model: {name}")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cpu":
        print("warning: no CUDA GPU; running on the CPU will be very slow", flush=True)
    torch.backends.cudnn.benchmark = True
    model = Anime4KRestore((SHADERS / MODELS[name]).read_text(encoding="utf-8"), clamp_highlights=clamp,
                           strength=strength)
    dtype = torch.float16 if device == "cuda" else torch.float32
    return model.to(device=device, dtype=dtype).eval(), device, dtype


def restore(model, buf, width, height, out_size, device, dtype):
    import torch
    import torch.nn.functional as F
    from anime4k_torch import p010_to_rgb, rgb_to_p010
    with torch.inference_mode():
        rgb = model(p010_to_rgb(buf, width, height, device, dtype))
        if out_size != (width, height):
            rgb = F.interpolate(rgb.float(), size=(out_size[1], out_size[0]), mode="bicubic",
                                align_corners=False, antialias=out_size[1] < height)
        return rgb_to_p010(rgb)


def run_file(source, output, config, model, device, dtype, state_path, index, count):
    info = probe(source)
    video, width, height, fps, total = check_source(info, source)
    out_size = output_size(width, height, config.get("height"))
    encoder = pick_encoder(config.get("encoder") or "auto")
    print(f"==> [{index}/{count}] Anime4K {config.get('model', 'VL')}: {source.name} | {width}x{height} -> "
          f"{out_size[0]}x{out_size[1]} | {fps} fps | ~{total} frames | {encoder}", flush=True)
    frame_bytes = width * height * 3
    partial = output.with_name(output.stem + ".part.mkv")
    hwaccel = device == "cuda"
    procs = []

    def start_decoder():
        return subprocess.Popen(decoder_command(source, hwaccel), stdout=subprocess.PIPE, bufsize=frame_bytes * 2)

    try:
        decoder = start_decoder()
        procs.append(decoder)
        first = decoder.stdout.read(frame_bytes)
        if len(first) < frame_bytes and hwaccel:
            # NVDEC cannot decode this one (codec/profile); decode on the CPU.
            decoder.wait()
            hwaccel = False
            print("NVDEC failed for this file; decoding on the CPU", flush=True)
            decoder = start_decoder()
            procs.append(decoder)
            first = decoder.stdout.read(frame_bytes)
        if len(first) < frame_bytes:
            raise RuntimeError("could not decode the first video frame")
        encoder_proc = subprocess.Popen(encoder_command(source, info, video, out_size, fps, config, encoder, partial),
                                        stdin=subprocess.PIPE)
        procs.append(encoder_proc)

        # Decode, restore and encode overlap: a reader thread fills `inbox`,
        # the GPU works here, a writer thread drains `outbox` into the encoder.
        inbox, outbox = queue.Queue(maxsize=6), queue.Queue(maxsize=6)
        failure = []

        def reader():
            inbox.put(first)
            while True:
                buf = decoder.stdout.read(frame_bytes)
                if len(buf) < frame_bytes:
                    break
                inbox.put(buf)
            inbox.put(None)

        def writer():
            try:
                while True:
                    buf = outbox.get()
                    if buf is None:
                        break
                    encoder_proc.stdin.write(buf)
            except Exception as exc:  # encoder died; the main loop reports it
                failure.append(exc)
                while outbox.get() is not None:
                    pass
            finally:
                try:
                    encoder_proc.stdin.close()
                except OSError:
                    pass

        threads = [threading.Thread(target=reader, daemon=True), threading.Thread(target=writer, daemon=True)]
        for thread in threads:
            thread.start()
        done, started, last_report, last_percent = 0, time.monotonic(), 0.0, -1
        update_state(state_path, phase="anime4k", current_file=str(source), file_index=index, file_count=count,
                     progress=0, eta_seconds=None)
        while True:
            buf = inbox.get()
            if buf is None:
                break
            outbox.put(restore(model, buf, width, height, out_size, device, dtype))
            done += 1
            now = time.monotonic()
            if now - last_report >= 1.0:
                last_report = now
                fps_now = done / max(1e-6, now - started)
                percent = min(99, int(done * 100 / total)) if total else 0
                eta = int((total - done) / fps_now) if total and fps_now else None
                update_state(state_path, progress=percent, speed=f"{fps_now:.1f} fps", eta_seconds=eta,
                             done=str(done), total=str(total or "?"))
                if percent != last_percent:
                    print(f"ANIME4K | {percent}% | {fps_now:.1f} fps · frame {done}/{total or '?'}", flush=True)
                    last_percent = percent
            if failure:
                raise RuntimeError(f"encoder stopped: {failure[0]}")
        outbox.put(None)
        for thread in threads:
            thread.join()
        if decoder.wait() != 0:
            raise RuntimeError(f"decoder failed (exit {decoder.returncode})")
        if encoder_proc.wait() != 0 or failure:
            raise RuntimeError(f"encoder failed (exit {encoder_proc.returncode})")
        # The muxed file must hold every frame that went in.
        counted = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                                           "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(partial)],
                                          text=True).strip()
        if counted != str(done):
            raise RuntimeError(f"output has {counted} video frames, expected {done}")
        os.replace(partial, output)
        took = time.monotonic() - started
        print(f"==> done: {output.name} | {done} frames in {took:.0f}s ({done / max(1, took):.1f} fps) | "
              f"{output.stat().st_size / 1e6:.0f} MB", flush=True)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if partial.exists():
            partial.unlink()


# --------------------------------------------------------------- libplacebo ---
_LIBPLACEBO = None


def libplacebo_available():
    """True when this ffmpeg has the libplacebo filter and a working Vulkan device."""
    global _LIBPLACEBO
    if _LIBPLACEBO is None:
        test = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-init_hw_device", "vulkan", "-f", "lavfi",
                               "-i", "color=s=64x64:d=0.1", "-vf", "libplacebo", "-f", "null", "-"],
                              capture_output=True, timeout=60, check=False)
        _LIBPLACEBO = test.returncode == 0
    return _LIBPLACEBO


def pick_engine(choice):
    """'libplacebo' (mpv's own renderer, about 3x faster where Vulkan exists, e.g. a
    desktop GPU) or 'pytorch' (CUDA only: Colab, Kaggle). 'auto' prefers libplacebo."""
    if choice == "libplacebo" and not libplacebo_available():
        raise RuntimeError("libplacebo/Vulkan is not available in this ffmpeg")
    if choice in ("libplacebo", "pytorch"):
        return choice
    return "libplacebo" if libplacebo_available() else "pytorch"


def write_shader(path, model, clamp, strength):
    """The mpv shader chain for libplacebo: Clamp_Highlights around the model, with
    the model's residual scaled by strength."""
    text = (SHADERS / MODELS[model]).read_text(encoding="utf-8")
    if strength != 1.0:
        final = "return result + MAIN_tex(MAIN_pos);"
        if text.count(final) != 1:
            raise RuntimeError("cannot apply strength to this shader")
        text = text.replace(final, f"return result * {strength:.4f} + MAIN_tex(MAIN_pos);")
    if clamp:
        text = (SHADERS / "Anime4K_Clamp_Highlights.glsl").read_text(encoding="utf-8") + "\n" + text
    path.write_text(text, encoding="utf-8")
    return path


def run_file_libplacebo(source, output, config, shader, state_path, index, count):
    """One ffmpeg: decode, libplacebo with the Anime4K shaders, encode, copy the rest."""
    info = probe(source)
    video, width, height, fps, total = check_source(info, source)
    out_size = output_size(width, height, config.get("height"))
    encoder = pick_encoder(config.get("encoder") or "auto")
    print(f"==> [{index}/{count}] Anime4K {config.get('model', 'VL')} (libplacebo): {source.name} | {width}x{height} -> "
          f"{out_size[0]}x{out_size[1]} | {fps} fps | ~{total} frames | {encoder}", flush=True)
    partial = output.with_name(output.stem + ".part.mkv")
    vindex = info["streams"].index(video)
    cq = str(int(config.get("cq") or 19))
    # The shader path is relative (ffmpeg's filter syntax reads a drive colon as
    # an option separator), so ffmpeg runs in the shader's folder.
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-init_hw_device", "vulkan", "-i", str(source),
               "-map", "0", "-map_chapters", "0", "-c", "copy", *INTERLEAVE,
               f"-filter:{vindex}", f"libplacebo=w={out_size[0]}:h={out_size[1]}:custom_shader_path={shader.name}"
                                    ":format=yuv420p10le"]
    if encoder == "nvenc":
        command += [f"-c:{vindex}", "hevc_nvenc", "-preset", str(config.get("preset") or "p6"), "-profile:v", "main10",
                    "-rc", "vbr", "-cq", cq, "-b:v", "0"]
    else:
        command += [f"-c:{vindex}", "libx265", "-preset", "medium", "-crf", cq, "-x265-params", "log-level=error"]
    for stream in info["streams"]:  # the source's own flags, not ffmpeg's guesses
        flags = [name for name in DISPOSITIONS + ("attached_pic",) if (stream.get("disposition") or {}).get(name)]
        command += [f"-disposition:{stream['index']}", "+".join(flags) or "0"]
    command += ["-progress", "pipe:1", "-nostats", str(partial)]
    started, last_percent, last_report, done = time.monotonic(), -1, 0.0, 0
    update_state(state_path, phase="anime4k", current_file=str(source), file_index=index, file_count=count,
                 progress=0, eta_seconds=None)
    proc = subprocess.Popen(command, cwd=shader.parent, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace")
    try:
        for line in proc.stdout:
            if not line.startswith("frame="):
                continue
            done = int(line.split("=", 1)[1].strip() or 0)
            now = time.monotonic()
            if now - last_report < 1.0:
                continue
            last_report = now
            fps_now = done / max(1e-6, now - started)
            percent = min(99, int(done * 100 / total)) if total else 0
            eta = int((total - done) / fps_now) if total and fps_now else None
            update_state(state_path, progress=percent, speed=f"{fps_now:.1f} fps", eta_seconds=eta,
                         done=str(done), total=str(total or "?"))
            if percent != last_percent:
                print(f"ANIME4K | {percent}% | {fps_now:.1f} fps · frame {done}/{total or '?'}", flush=True)
                last_percent = percent
        if proc.wait() != 0:
            raise RuntimeError(f"ffmpeg/libplacebo failed (exit {proc.returncode})")
        count_packets = lambda path: subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", f"{vindex}" if path == source else "v:0", "-count_packets",
             "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)], text=True).strip()
        produced, expected = count_packets(partial), count_packets(source)
        if produced != expected:
            raise RuntimeError(f"output has {produced} video frames, source has {expected}")
        os.replace(partial, output)
        took = time.monotonic() - started
        print(f"==> done: {output.name} | {produced} frames in {took:.0f}s ({int(produced) / max(1, took):.1f} fps) | "
              f"{output.stat().st_size / 1e6:.0f} MB", flush=True)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if partial.exists():
            partial.unlink()


# ------------------------------------------------------------------ preview ---
def preview(source, seconds, model_name, clamp, height=None):
    """One frame before/after as JPEG data URIs (JSON on stdout)."""
    import numpy as np
    import torch
    from anime4k_torch import p010_to_rgb
    source = Path(source).resolve()
    info = probe(source)
    _, width, src_height, _, _ = check_source(info, source)
    out_size = output_size(width, src_height, height)
    raw = subprocess.run(decoder_command(source, False, seek=seconds, frames=1),
                         capture_output=True, check=False).stdout
    if len(raw) < width * src_height * 3:
        raise RuntimeError("could not read a frame at that time")
    model, device, dtype = load_model(model_name, clamp)
    started = time.monotonic()
    with torch.inference_mode():
        before = p010_to_rgb(raw[:width * src_height * 3], width, src_height, device, dtype)
        after = model(before)
        if out_size != (width, src_height):
            resize = lambda t: torch.nn.functional.interpolate(t.float(), size=(out_size[1], out_size[0]), mode="bicubic",
                                                              align_corners=False, antialias=out_size[1] < src_height)
            before, after = resize(before), resize(after)
    took = time.monotonic() - started

    def jpeg(t):
        image = (t[0].float().clamp(0, 1).permute(1, 2, 0).cpu().numpy() * 255 + 0.5).astype(np.uint8)
        try:
            import cv2
            ok, data = cv2.imencode(".jpg", image[:, :, ::-1], [cv2.IMWRITE_JPEG_QUALITY, 92])
            data = data.tobytes()
        except ImportError:
            from io import BytesIO
            from PIL import Image
            out = BytesIO()
            Image.fromarray(image).save(out, "JPEG", quality=92)
            data = out.getvalue()
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")

    print(json.dumps({"before": jpeg(before), "after": jpeg(after), "width": out_size[0], "height": out_size[1],
                      "device": device, "ms": int(took * 1000)}))


# --------------------------------------------------------------------- main ---
def main():
    if len(sys.argv) >= 6 and sys.argv[1] == "--preview":
        preview(sys.argv[2], float(sys.argv[3]), sys.argv[4], sys.argv[5] == "1",
                int(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] else None)
        return
    if len(sys.argv) != 3:
        raise SystemExit("usage: anime4k_upscale.py config.json state.json")
    # A cancel (SIGTERM) unwinds through the finally blocks: ffmpeg children are
    # killed and the half-written .part file removed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    config_path, state_path = map(Path, sys.argv[1:])
    config = json.loads(config_path.read_text(encoding="utf-8"))
    files = [Path(item).resolve() for item in config.get("files", [])]
    if not files:
        raise RuntimeError("no downloaded files selected")
    for path in files:
        if DOWNLOADS not in path.parents or not path.is_file():
            raise RuntimeError(f"invalid downloaded file: {path}")
    job_id = config_path.name.split(".", 1)[0]
    parent = DOWNLOADS / "anime4k" / job_id
    parent.mkdir(parents=True, exist_ok=True)
    outputs = []
    update_state(state_path, phase="validating", status="running", files=[str(x) for x in files], outputs=[])
    try:
        strength = float(config.get("strength", 1.0))
        name, clamp = config.get("model") or "VL", config.get("clamp_highlights", True)
        if name not in MODELS:
            raise RuntimeError(f"unknown Anime4K model: {name}")
        engine = pick_engine(config.get("engine") or "auto")
        if engine == "libplacebo":
            shader = write_shader(config_path.parent / f"{job_id}.glsl", name, clamp, strength)
            print(f"==> model {name} · strength {strength * 100:.0f}% on libplacebo (Vulkan)", flush=True)
        else:
            model, device, dtype = load_model(name, clamp, strength)
            print(f"==> model {name} · strength {strength * 100:.0f}% on {device}"
                  f"{' (' + __import__('torch').cuda.get_device_name(0) + ')' if device == 'cuda' else ''}", flush=True)
        for index, source in enumerate(files, 1):
            validate(source)
            output = parent / (source.stem.rstrip(" .") + ".mkv")
            if engine == "libplacebo":
                run_file_libplacebo(source, output, config, shader, state_path, index, len(files))
            else:
                run_file(source, output, config, model, device, dtype, state_path, index, len(files))
            outputs.append(str(output))
            update_state(state_path, outputs=outputs)
        update_state(state_path, phase="completed", status="completed", progress=100, outputs=outputs,
                     eta_seconds=None, video_files=outputs)
        print("==> Anime4K completed", flush=True)
    except BaseException as exc:
        update_state(state_path, phase="failed", status="failed", error=str(exc) or type(exc).__name__)
        raise


if __name__ == "__main__":
    main()
