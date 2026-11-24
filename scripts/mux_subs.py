#!/usr/bin/env python3
"""Add subtitle files (.srt/.ass/.ssa/.vtt) to downloaded videos as SRT tracks, as a subtitle-lane job.

    mux_subs.py config.json state.json
    mux_subs.py --check VIDEO SUB          # print the sync check as JSON

config: {"videos": [path, ...],
         "subs": [{"path": ..., "language": "tha", "title": "",
                   "offset": 13.64, "scale": 1.0}, ...],   # new time = old * scale + offset
         "default": true,        # the first added subtitle becomes the default track
         "remove": "none"}       # existing subtitle tracks: none | image (PGS/VobSub) | all

Every subtitle is converted to SRT (styling becomes plain text, so web players
and the HLS converter can use it) with its offset/scale applied. With one video
every subtitle goes into it; with several, each subtitle goes to the video whose
file name its own starts with (else the same SxxEyy episode). Every stream of the
video is copied untouched; the output is BILI_DOWNLOADS_DIR/mux/<job>/<stem>.mkv.
Subtitles that are not UTF-8 (Thai ones are often TIS-620) are decoded first.

The sync check (check_sync) compares the cue start times of a subtitle file
with those of each subtitle track already in the video (text, PGS or VobSub:
only packet times are read, no OCR) and finds the offset, and a frame-rate
scale, that lines them up best.
"""
from bisect import bisect_left, bisect_right
from collections import Counter
import json
import os
from pathlib import Path
import re
import signal
import statistics
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

SUB_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt")
IMAGE_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
REMOVE_MODES = ("none", "image", "all")
# File-name tag -> ISO 639-2 (what MKV stores); the first matching tag from the end of the name wins.
LANG_TAGS = {
    "th": "tha", "tha": "tha", "thai": "tha", "en": "eng", "eng": "eng", "english": "eng",
    "ja": "jpn", "jp": "jpn", "jpn": "jpn", "japanese": "jpn", "zh": "chi", "chi": "chi", "zho": "chi",
    "chs": "chi", "cht": "chi", "chinese": "chi", "ko": "kor", "kor": "kor", "korean": "kor",
    "vi": "vie", "vie": "vie", "id": "ind", "ind": "ind", "ms": "may", "may": "may", "msa": "may",
    "fr": "fre", "fre": "fre", "fra": "fre", "de": "ger", "ger": "ger", "deu": "ger", "es": "spa", "spa": "spa",
}
EPISODE = re.compile(r"s(\d{1,2})[ ._-]*e(\d{1,4})", re.I)

# Sync check. A subtitle made for a 25 fps (PAL) or 24 fps release runs at the wrong speed on a
# 23.976 fps video; these are the speed ratios tried besides 1.
SCALES = (1.0, 25 / 23.976, 23.976 / 25, 24 / 23.976, 23.976 / 24, 25 / 24, 24 / 25)
CHECK_SECONDS = 1800   # read the video's subtitle packets from its first 30 minutes only
MAX_OFFSET = 300       # seconds searched either way
BIN = 0.1              # offset histogram bin, seconds
MATCH = 0.3            # a cue matches a reference cue this close after the shift
PGS_CLEAR_BYTES = 100  # a PGS packet this small clears the screen instead of showing a caption
CONFIDENT = 0.5        # share of cues that must match for the result to count
MIN_MATCHED = 20


def guess_language(path):
    """ISO 639-2 language from tags in a subtitle file name ("Movie.tha.12.srt" -> "tha"), else "und"."""
    for token in reversed(re.split(r"[\s.\-_\[\]()]+", Path(path).stem.lower())):
        if token in LANG_TAGS:
            return LANG_TAGS[token]
    return "und"


def pair(videos, subs):
    """{video: [sub, ...]} in the given order; raises ValueError for a subtitle with no video."""
    paired = {video: [] for video in videos}
    if len(videos) == 1:
        paired[videos[0]] = list(subs)
        return paired
    for sub in subs:
        name = Path(sub["path"]).name.lower()
        matches = [v for v in videos if name.startswith(Path(v).stem.lower())]
        if not matches:
            episode = EPISODE.search(name)
            matches = [v for v in videos if episode and (m := EPISODE.search(Path(v).name))
                       and (int(m[1]), int(m[2])) == (int(episode[1]), int(episode[2]))]
        if not matches:
            raise ValueError(f"no video matches subtitle {Path(sub['path']).name} (name it like the video)")
        paired[max(matches, key=lambda v: len(Path(v).stem))].append(sub)
    return paired


# ---------------------------------------------------------------- reading ---
def decode(raw):
    """Text of a subtitle file: UTF-8 (with or without BOM), else Thai TIS-620 / Windows-874, else Latin."""
    for encoding in ("utf-8-sig", "cp874", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def seconds(stamp):
    h, m, s = stamp.replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def parse_srt(text):
    """[(start, end, text)] from SRT text; blocks without a time line are skipped."""
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        lines = block.strip("\n").split("\n")
        for number, line in enumerate(lines):
            m = re.match(r"\s*(\d+:\d\d:\d\d[,.]\d+)\s*-->\s*(\d+:\d\d:\d\d[,.]\d+)", line)
            if m:
                body = "\n".join(lines[number + 1:])
                body = re.sub(r"\{\\[^}]*\}", "", body)  # ASS override tags ffmpeg leaves behind
                body = re.sub(r"</?font[^>]*>", "", body, flags=re.I).strip()  # ASS style font/size/colour
                if body:
                    cues.append((seconds(m[1]), seconds(m[2]), body))
                break
    return cues


def read_cues(path):
    """[(start, end, text)] of any subtitle file ffmpeg reads, sorted by start."""
    path = Path(path)
    text = decode(path.read_bytes())
    if path.suffix.lower() != ".srt":
        with tempfile.TemporaryDirectory(prefix="sub-") as workdir:
            source = Path(workdir) / ("in" + path.suffix.lower())
            source.write_text(text, encoding="utf-8")
            text = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-sub_charenc", "UTF-8",
                                   "-i", str(source), "-f", "srt", "-"],
                                  check=True, capture_output=True).stdout.decode("utf-8", "replace")
    return sorted(parse_srt(text))


def stamp(value):
    ms = max(0, int(round(value * 1000)))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(cues, path, offset=0.0, scale=1.0):
    """SRT with every time mapped to time * scale + offset; cues that end before 0 are dropped."""
    out, number = [], 0
    for start, end, text in cues:
        start, end = start * scale + offset, end * scale + offset
        if end <= 0:
            continue
        number += 1
        out.append(f"{number}\n{stamp(start)} --> {stamp(end)}\n{text}\n")
    Path(path).write_text("\n".join(out), encoding="utf-8")
    return number


# ------------------------------------------------------------- sync check ---
def probe_streams(path):
    raw = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                                   "stream=index,codec_type,codec_name:stream_tags=language,title",
                                   "-of", "json", str(path)], text=True, encoding="utf-8", errors="replace")
    return json.loads(raw).get("streams", [])


def reference_tracks(video, streams=None):
    """[{index, codec, language, title, times}] for each subtitle track of the video:
    caption start times within its first CHECK_SECONDS (one demux pass)."""
    streams = probe_streams(video) if streams is None else streams
    tracks = {s["index"]: {"index": s["index"], "codec": s.get("codec_name", ""),
                           "language": (s.get("tags") or {}).get("language", "und"),
                           "title": (s.get("tags") or {}).get("title", ""), "times": []}
              for s in streams if s.get("codec_type") == "subtitle"}
    if not tracks:
        return []
    raw = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s", "-read_intervals", f"%+{CHECK_SECONDS}",
                          "-show_entries", "packet=stream_index,pts_time,size", "-of", "csv=p=0", str(video)],
                         check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    for line in raw.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 3 or parts[1] in ("", "N/A"):
            continue
        track = tracks.get(int(parts[0]))
        if not track:
            continue
        if track["codec"] == "hdmv_pgs_subtitle" and int(parts[2] or 0) < PGS_CLEAR_BYTES:
            continue
        track["times"].append(float(parts[1]))
    for track in tracks.values():
        track["times"] = sorted(set(round(t, 3) for t in track["times"]))
    return [t for t in tracks.values() if len(t["times"]) >= MIN_MATCHED]


def estimate(ref, sub):
    """Best {offset, scale, matched, total, score} mapping sub times onto ref times (sub * scale + offset)."""
    if len(ref) < MIN_MATCHED or len(sub) < MIN_MATCHED:
        return None
    best = None
    for scale in SCALES:
        hist = Counter()
        for s in sub:
            x = s * scale
            for r in ref[bisect_left(ref, x - MAX_OFFSET):bisect_right(ref, x + MAX_OFFSET)]:
                hist[round((r - x) / BIN)] += 1
        if not hist:
            continue
        top = max(hist, key=lambda b: hist[b] + hist[b - 1] + hist[b + 1])
        votes = hist[top] + hist[top - 1] + hist[top + 1]
        if best is None or votes > best[0]:
            best = (votes, scale, top * BIN)
    if best is None:
        return None
    _, scale, rough = best
    diffs, considered = [], 0
    for s in sub:
        x = s * scale + rough
        if not ref[0] - 1 <= x <= ref[-1] + 1:
            continue  # beyond the part of the video that was read
        considered += 1
        i = bisect_left(ref, x)
        nearest = min((ref[j] for j in (i - 1, i) if 0 <= j < len(ref)), key=lambda r: abs(r - x))
        if abs(nearest - x) <= MATCH:
            diffs.append(nearest - s * scale)
    offset = statistics.median(diffs) if diffs else rough
    return {"offset": round(offset, 3), "scale": scale, "matched": len(diffs), "total": considered,
            "score": round(len(diffs) / considered, 3) if considered else 0.0}


def check_sync(video, sub_path, references=None, language=None):
    """How the subtitle file lines up with the video's own subtitle tracks:
    {status: synced | shift | unknown, offset, scale, score, matched, total, reference, reason}."""
    references = reference_tracks(video) if references is None else references
    if not references:
        return {"status": "unknown", "offset": 0.0, "scale": 1.0, "reason": "no_reference"}
    times = [start for start, _, _ in read_cues(sub_path)]
    results = []
    for track in references:
        result = estimate(track["times"], times)
        if result:
            # A track in the subtitle's own language wins a near tie (same translation, same cue times).
            same = bool(language) and track["language"] == language
            results.append((result["score"] + (0.05 if same else 0), result, track))
    if not results:
        return {"status": "unknown", "offset": 0.0, "scale": 1.0, "reason": "too_few_cues"}
    _, result, track = max(results, key=lambda item: item[0])
    reference = {k: track[k] for k in ("index", "codec", "language", "title")}
    if result["score"] < CONFIDENT or result["matched"] < MIN_MATCHED:
        return {**result, "status": "unknown", "offset": 0.0, "scale": 1.0, "reason": "no_match",
                "reference": reference}
    synced = abs(result["offset"]) < 0.15 and result["scale"] == 1.0
    return {**result, "status": "synced" if synced else "shift", "reference": reference}


# ------------------------------------------------------------------- mux ---
def build_command(video, subs, inputs, output, streams, default=True, remove="none"):
    """ffmpeg arguments that copy every stream of the video and append the SRT inputs."""
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(video)]
    for path in inputs:
        command += ["-sub_charenc", "UTF-8", "-i", str(path)]
    dropped = [s["index"] for s in streams if s.get("codec_type") == "subtitle"
               and (remove == "all" or (remove == "image" and s.get("codec_name") in IMAGE_CODECS))]
    command += ["-map", "0", *[arg for index in dropped for arg in ("-map", f"-0:{index}")]]
    for number in range(len(inputs)):
        command += ["-map", f"{number + 1}:0"]
    command += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0", "-max_interleave_delta", "0"]
    kept_streams = [s for s in streams if s["index"] not in dropped]
    kept = len(kept_streams)
    if default:  # only the new first track is default: clear it on the subtitles already there
        for out_index, stream in enumerate(kept_streams):
            if stream.get("codec_type") == "subtitle":
                command += [f"-disposition:{out_index}", "0"]
    for number, sub in enumerate(subs):
        out_index = kept + number
        command += [f"-metadata:s:{out_index}", f"language={sub.get('language') or 'und'}"]
        if sub.get("title"):
            command += [f"-metadata:s:{out_index}", f"title={sub['title']}"]
        command += [f"-disposition:{out_index}", "default" if default and number == 0 else "0"]
    command.append(str(output))
    return command


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--check":
        print(json.dumps(check_sync(sys.argv[2], sys.argv[3], language=guess_language(sys.argv[3])),
                         ensure_ascii=False, indent=2))
        return
    from process_media import DOWNLOADS, update_state

    if len(sys.argv) != 3:
        raise SystemExit("usage: mux_subs.py config.json state.json | --check VIDEO SUB")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    config_path, state_path = map(Path, sys.argv[1:])
    config = json.loads(config_path.read_text(encoding="utf-8"))
    videos = [str(Path(v).resolve()) for v in config.get("videos", [])]
    subs = [{**s, "path": str(Path(s["path"]).resolve())} for s in config.get("subs", [])]
    for path in videos + [s["path"] for s in subs]:
        if DOWNLOADS not in Path(path).parents or not Path(path).is_file():
            raise RuntimeError(f"invalid downloaded file: {path}")
    remove = config.get("remove") or "none"
    if remove not in REMOVE_MODES:
        raise RuntimeError(f"invalid remove mode: {remove}")
    parent = DOWNLOADS / "mux" / config_path.name.split(".", 1)[0]
    parent.mkdir(parents=True, exist_ok=True)
    outputs = []
    update_state(state_path, phase="muxing", status="running", files=videos, outputs=[])
    try:
        jobs = [(v, s) for v, s in pair(videos, subs).items() if s]
        for number, (video, video_subs) in enumerate(jobs, 1):
            update_state(state_path, progress=int((number - 1) / len(jobs) * 100), current_file=video,
                         speed=f"{number}/{len(jobs)}")
            output = parent / (Path(video).stem.rstrip(" .") + ".mkv")
            partial = output.with_name(output.stem + ".part.mkv")
            notes = []
            with tempfile.TemporaryDirectory(prefix="mux-") as workdir:
                inputs = []
                for n, sub in enumerate(video_subs):
                    srt = Path(workdir) / f"{n}.srt"
                    offset, scale = float(sub.get("offset") or 0), float(sub.get("scale") or 1)
                    count = write_srt(read_cues(sub["path"]), srt, offset, scale)
                    inputs.append(srt)
                    shift = f" {offset:+.3f}s" if offset else ""
                    speed = f" x{scale:.5f}" if scale != 1 else ""
                    notes.append(f"{Path(sub['path']).name} ({sub.get('language') or 'und'}, {count} cues{shift}{speed})")
                command = build_command(video, video_subs, inputs, partial, probe_streams(video),
                                        bool(config.get("default", True)), remove)
                try:
                    subprocess.run(command, check=True)
                    os.replace(partial, output)
                finally:
                    partial.unlink(missing_ok=True)
            print(f"==> [{number}/{len(jobs)}] {Path(video).name} + {', '.join(notes)} -> {output.name}", flush=True)
            outputs.append(str(output))
            update_state(state_path, outputs=outputs)
        update_state(state_path, phase="completed", status="completed", progress=100, outputs=outputs,
                     video_files=outputs)
        print(f"==> Subtitle mux completed: {len(outputs)} file(s)", flush=True)
    except BaseException as exc:
        update_state(state_path, phase="failed", status="failed", error=str(exc) or type(exc).__name__)
        raise


if __name__ == "__main__":
    main()
