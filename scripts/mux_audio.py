"""Add the audio track of one file (e.g. a dubbed .mp4) to an existing .mkv.

Every stream of the MKV (video, audio, subtitles, fonts, chapters) is copied
untouched; the new audio is copied without re-encoding and placed after the
existing audio tracks. With --gain it is re-encoded (AAC, --bitrate) at that
gain; --gain match brings it to the loudness of the MKV's first audio track, and
--gain -22LUFS to that loudness (with a limiter when peaks would pass -1 dBTP).

  python scripts/mux_audio.py "S03E01.mkv" "E1 [1080].mp4"            # replace S03E01.mkv in place
  python scripts/mux_audio.py "S03E01.mkv" "E1 [1080].mp4" -o out.mkv  # write a new file
  python scripts/mux_audio.py "S03E01.mkv" "E1 [1080].mp4" --rebuild --gain match
  python scripts/mux_audio.py --batch "D:/movie/SPY.x.FAMILY.S03" "C:/Users/NopXx/Downloads/DownVid"

--batch pairs files by episode number: "...S03E01.mkv" <-> "E1 [1080].mp4".
"""
import argparse
import json
import os
import re
import subprocess
import sys

MAX_DURATION_DIFF = 2.0  # seconds; larger usually means a different cut / intro
MAX_INTERLEAVE_GAP = 8 * 2**20  # bytes; a few seconds of video at these bitrates
TRUE_PEAK_CEILING = -1.0  # dBTP; --gain match never pushes peaks above this
# Sample-peak lookahead limiter for --gain <N>LUFS, set 0.5 dB under the ceiling to leave
# room for inter-sample (true) peaks. level=0: no auto make-up gain; latency=1: no delay.
LIMITER = f",alimiter=limit={10 ** ((TRUE_PEAK_CEILING - 0.5) / 20):.4f}:level=0:latency=1"


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=index,codec_type:stream_tags=language",
         "-of", "json", path],
        capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return json.loads(out)


def mux(mkv, src, out, lang, title, offset, force, rebuild, gain, bitrate):
    m, s = probe(mkv), probe(src)
    if not any(st["codec_type"] == "audio" for st in s["streams"]):
        raise SystemExit(f"no audio stream in {src}")
    diff = abs(float(m["format"]["duration"]) - float(s["format"]["duration"]))
    if diff > MAX_DURATION_DIFF and not force:
        raise SystemExit(f"duration differs by {diff:.2f}s ({mkv} vs {src}); check sync, then rerun with --force")
    langs = [st.get("tags", {}).get("language") for st in m["streams"] if st["codec_type"] == "audio"]
    if lang in langs and not rebuild:
        print(f"skip {os.path.basename(mkv)}: already has a '{lang}' audio track (--rebuild to redo it)")
        return
    # with --rebuild, drop the existing track(s) in this language and mux a fresh one
    drop = [i for i, l in enumerate(langs) if l == lang]
    new_idx = len(langs) - len(drop)
    limit = False
    if gain == "match":
        ref = next((i for i in range(len(langs)) if i not in drop), None)
        if ref is None:
            raise SystemExit(f"--gain match needs another audio track in {mkv}")
        gain = match_gain(mkv, f"0:a:{ref}", src)
    elif gain is not None and gain.lower().endswith("lufs"):
        src_i, src_tp = loudness(src, "0:a:0")
        target = float(gain[:-4])
        gain = target - src_i
        # The limiter holds peaks that the gain would push past the ceiling.
        limit = src_tp + gain > TRUE_PEAK_CEILING
        print(f"loudness: new {src_i} LUFS (peak {src_tp} dBTP) -> {target} LUFS, {gain:+.2f} dB"
              + (", limiter on" if limit else ""))
    elif gain is not None:
        gain = float(gain)

    replace = out is None
    target = mkv + ".tmp.mkv" if replace else out
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y", "-i", mkv]
    if offset:
        cmd += ["-itsoffset", str(offset)]
    # keep the new audio next to the existing audio tracks, before subtitles and fonts
    cmd += ["-i", src, "-map", "0:v", "-map", "0:a?"]
    for i in drop:
        cmd += ["-map", f"-0:a:{i}"]
    cmd += ["-map", "1:a:0", "-map", "0:s?", "-map", "0:t?", "-map", "0:d?", "-c", "copy",
            f"-metadata:s:a:{new_idx}", f"language={lang}",
            f"-metadata:s:a:{new_idx}", f"title={title}",
            f"-disposition:a:{new_idx}", "0",
            *([f"-filter:a:{new_idx}", f"volume={gain:.2f}dB" + (LIMITER if limit else ""),
               f"-c:a:{new_idx}", "aac", f"-b:a:{new_idx}", bitrate] if gain is not None else []),
            # With sparse subtitle streams the default 10s interleave timeout lets ffmpeg write
            # everything else first and dump the new audio at the end of the file, which
            # players reading front-to-back play as silence. 0 = interleave strictly.
            "-max_interleave_delta", "0", target]
    how = f", {gain:+.2f} dB, aac {bitrate}" if gain is not None else ""
    print(f"mux {os.path.basename(src)} -> {os.path.basename(mkv)} (audio #{new_idx}, {lang}{how})")
    subprocess.run(cmd, check=True)

    got = probe(target)
    problem = None
    if len(got["streams"]) != len(m["streams"]) + 1 - len(drop):
        problem = "stream count mismatch"
    else:
        lag = interleave_gap(target, new_idx)
        if lag > MAX_INTERLEAVE_GAP:
            problem = f"new audio is {lag / 2**20:.0f} MiB away from the matching video (badly interleaved)"
    if problem:
        os.remove(target)
        raise SystemExit(f"{problem} in {target}; original left untouched")
    if replace:
        try:
            os.replace(target, mkv)
        except PermissionError:
            os.remove(target)
            raise SystemExit(f"{mkv} is locked (open in a player?); close it and rerun")
    print(f"done: {mkv if replace else out}")


def loudness(path, stream):
    """(integrated LUFS, true peak dBTP) of one audio stream."""
    err = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-filter_complex",
         f"[{stream}]ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stderr
    summary = err[err.rindex("Summary:"):]
    i = float(re.search(r"I:\s*(-?[\d.]+) LUFS", summary).group(1))
    tp = float(re.search(r"True peak:\s*Peak:\s*(-?[\d.]+|-inf) dBFS", summary).group(1))
    return i, tp


def match_gain(ref_path, ref_stream, src):
    ref_i, _ = loudness(ref_path, ref_stream)
    src_i, src_tp = loudness(src, "0:a:0")
    gain = min(ref_i - src_i, TRUE_PEAK_CEILING - src_tp)
    print(f"loudness: reference {ref_i} LUFS, new {src_i} LUFS (peak {src_tp} dBTP) -> {gain:+.2f} dB")
    return gain


def first_pos_after(path, select, t):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", select, "-read_intervals", f"{t}%+5",
         "-show_entries", "packet=pts_time,pos", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        pts, pos = line.split(",")[:2]
        if pts != "N/A" and float(pts) >= t and pos != "N/A":
            return int(pos)
    return None


def interleave_gap(path, audio_idx, t=300):
    """Bytes between the video and the new audio at the same timestamp."""
    v, a = first_pos_after(path, "v:0", t), first_pos_after(path, f"a:{audio_idx}", t)
    return abs(v - a) if v is not None and a is not None else 0


def episode(name):
    hit = re.search(r"S\d+E(\d+)", name, re.I) or re.search(r"(?:^|[^A-Za-z])E(?:P)?(\d+)", name, re.I)
    return int(hit.group(1)) if hit else None


def batch(mkv_dir, src_dir, **kw):
    srcs = {episode(f): os.path.join(src_dir, f) for f in os.listdir(src_dir)
            if f.lower().endswith((".mp4", ".m4a", ".mkv", ".aac")) and episode(f) is not None}
    for f in sorted(os.listdir(mkv_dir)):
        if not f.lower().endswith(".mkv") or f.endswith(".tmp.mkv"):
            continue
        ep = episode(f)
        if ep not in srcs:
            print(f"skip {f}: no matching source for episode {ep}")
            continue
        try:
            mux(os.path.join(mkv_dir, f), srcs[ep], None, **kw)
        except SystemExit as e:
            print(f"FAILED {f}: {e}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mkv", help="target .mkv (or MKV folder with --batch)")
    ap.add_argument("src", help="file to take audio from (or source folder with --batch)")
    ap.add_argument("-o", "--out", help="write here instead of replacing the MKV")
    ap.add_argument("--batch", action="store_true", help="pair folders by episode number")
    ap.add_argument("--lang", default="tha", help="ISO 639-2 language tag (default: tha)")
    ap.add_argument("--title", default="Thai", help="track title (default: Thai)")
    ap.add_argument("--offset", type=float, default=0.0, help="delay the new audio by N seconds (negative = earlier)")
    ap.add_argument("--force", action="store_true", help="ignore a duration mismatch")
    ap.add_argument("--rebuild", action="store_true", help="replace an existing track in --lang instead of skipping")
    ap.add_argument("--gain", help="re-encode the new audio at this gain in dB, 'match' the MKV's first audio track, "
                    "or a loudness such as -22LUFS")
    ap.add_argument("--bitrate", default="256k", help="AAC bitrate when re-encoding (default: 256k)")
    a = ap.parse_args()
    kw = dict(lang=a.lang, title=a.title, offset=a.offset, force=a.force, rebuild=a.rebuild,
              gain=a.gain, bitrate=a.bitrate)
    if a.batch:
        batch(a.mkv, a.src, **kw)
    else:
        mux(a.mkv, a.src, a.out, **kw)


if __name__ == "__main__":
    main()
