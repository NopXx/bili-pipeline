#!/usr/bin/env python3
"""OCR the PGS (Blu-ray image) subtitles of downloaded videos into SRT, as a subtitle-lane job.

    pgs_to_srt.py config.json state.json
    pgs_to_srt.py --sup FILE.sup LANG OUT.srt        # one .sup stream, for testing

PGS subtitles are bitmaps, so web players and the HLS converter cannot use
them. ffmpeg copies each PGS track out as a .sup stream; this script decodes
the display sets itself (palette + run-length bitmaps), renders each caption
as dark text on white, and hands all captions of a track to one Tesseract run
(a list file), so the OCR model loads once per track. The OCR language comes
from the track's language tag unless config "ocr_lang" overrides it.

Outputs go to BILI_DOWNLOADS_DIR/srt/<job>/: <stem>.<lang>[.<track>].srt for
every PGS track (except SKIP_LANGS: Thai stays as PGS) and, with config "mux", <stem>.mkv: the source with the SRT
tracks added (and, with "drop_pgs", its PGS tracks removed), every other
stream copied as-is.
"""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from process_media import DOWNLOADS, update_state  # noqa: E402

# Track language tag (ISO 639-2, as MKV stores it) -> Tesseract model.
TESSERACT_LANGS = {
    "tha": "tha", "eng": "eng", "jpn": "jpn", "chi": "chi_sim", "zho": "chi_sim", "kor": "kor",
    "fre": "fra", "fra": "fra", "ger": "deu", "deu": "deu", "spa": "spa", "ita": "ita", "por": "por",
    "rus": "rus", "vie": "vie", "ind": "ind", "may": "msa", "msa": "msa", "dut": "nld", "nld": "nld",
    "dan": "dan", "fin": "fin", "nor": "nor", "swe": "swe", "pol": "pol", "tur": "tur", "ara": "ara",
    "heb": "heb", "hin": "hin", "ces": "ces", "cze": "ces", "hun": "hun", "gre": "ell", "ell": "ell",
}
# PGS tracks in these languages are never OCR'd (and so never dropped by
# "drop_pgs"): Tesseract's Thai misreads too much to replace the original.
SKIP_LANGS = {"tha"}
INTERLEAVE = ["-max_interleave_delta", "0"]
# Blu-ray captions are ~50-75 px per line, already above Tesseract's best size:
# upscaling them loses Thai tone marks. Only small (SD/720p) captions get 2x.
SMALL_CAPTION = 40
MAX_SHOW = 10  # seconds; longest a caption stays up when its clear is missing


# ------------------------------------------------------------- PGS decoding ---
def segments(data):
    """(pts seconds, type, payload) for each PGS segment of a .sup stream."""
    pos, size = 0, len(data)
    while pos + 13 <= size:
        if data[pos:pos + 2] != b"PG":
            raise ValueError(f"not a PGS stream (bad magic at byte {pos})")
        pts = int.from_bytes(data[pos + 2:pos + 6], "big") / 90000
        kind = data[pos + 10]
        length = int.from_bytes(data[pos + 11:pos + 13], "big")
        yield pts, kind, data[pos + 13:pos + 13 + length]
        pos += 13 + length


def decode_rle(data, width, height):
    """Palette indexes of a PGS object bitmap, row-major, width*height bytes."""
    out = bytearray()
    pos, size = 0, len(data)
    while pos < size and len(out) < width * height:
        byte = data[pos]
        pos += 1
        if byte:
            out.append(byte)
            continue
        flag = data[pos] if pos < size else 0
        pos += 1
        if flag == 0:  # end of line: pad a short row
            row = len(out) % width
            if row:
                out.extend(b"\0" * (width - row))
            continue
        long_run, colored = flag & 0x40, flag & 0x80
        count = flag & 0x3F
        if long_run:
            count = (count << 8) | data[pos]
            pos += 1
        color = 0
        if colored:
            color = data[pos]
            pos += 1
        out.extend(bytes([color]) * count)
    out.extend(b"\0" * (width * height - len(out)))
    return bytes(out[:width * height])


def ink_table(palette):
    """256-byte translate table: palette index -> 0 (text) or 255 (background).

    Captions are a light fill (white, yellow) with a dark outline over a
    transparent background, so text = opaque and lighter than the midpoint of
    the opaque entries' luma. A caption drawn in one flat colour (no outline)
    makes every opaque entry text.
    """
    opaque = {i: y for i, (y, alpha) in palette.items() if alpha >= 128}
    table = bytearray([255]) * 256
    if not opaque:
        return bytes(table)
    low, high = min(opaque.values()), max(opaque.values())
    cut = (low + high) / 2 if high - low > 40 else -1  # one flat colour: all opaque = text
    for i, y in opaque.items():
        if y > cut:
            table[i] = 0
    return bytes(table)


def captions(data):
    """[(start, end, width, height, gray bytes)] — one rendered image per shown caption."""
    palettes, objects, pending = {}, {}, {}
    events = []
    current = None  # (start, key, image) of the caption on screen
    composition = None

    def close(at):
        nonlocal current
        if current and at > current[0]:
            # A damaged stream can lose the display set that clears a caption.
            events.append((current[0], min(at, current[0] + MAX_SHOW), *current[2]))
        current = None

    for pts, kind, body in segments(data):
        if kind == 0x16:  # PCS: presentation composition, starts a display set
            state, palette_id, count = body[7], body[9], body[10]
            if state & 0x80:  # epoch start: earlier objects and palettes are gone
                palettes.clear(); objects.clear(); pending.clear()
            placed, pos = [], 11
            for _ in range(count):
                object_id = int.from_bytes(body[pos:pos + 2], "big")
                cropped = body[pos + 3] & 0x40
                x, y = int.from_bytes(body[pos + 4:pos + 6], "big"), int.from_bytes(body[pos + 6:pos + 8], "big")
                placed.append((object_id, x, y))
                pos += 16 if cropped else 8
            composition = (pts, palette_id, placed)
        elif kind == 0x14:  # PDS: palette entries id, Y, Cr, Cb, alpha
            palette = palettes.setdefault(body[0], {})
            for pos in range(2, len(body) - 4, 5):
                palette[body[pos]] = (body[pos + 1], body[pos + 4])
        elif kind == 0x15:  # ODS: object bitmap, possibly split over segments
            object_id, sequence = int.from_bytes(body[0:2], "big"), body[3]
            if sequence & 0x80:
                width, height = int.from_bytes(body[7:9], "big"), int.from_bytes(body[9:11], "big")
                pending[object_id] = [width, height, bytearray(body[11:])]
            elif object_id in pending:
                pending[object_id][2].extend(body[4:])
            if sequence & 0x40 and object_id in pending:
                width, height, rle = pending.pop(object_id)
                objects[object_id] = (width, height, bytes(rle))
        elif kind == 0x80 and composition:  # END of display set: show or clear
            at, palette_id, placed = composition
            composition = None
            shown = [(objects[o], x, y) for o, x, y in placed if o in objects]
            if not shown:
                close(at)
                continue
            image = render(shown, ink_table(palettes.get(palette_id, {})))
            if 0 not in image[2]:
                # Hidden by a palette update to transparent: same objects, no ink.
                close(at)
                continue
            if current and current[1] == image[2]:
                continue  # the same caption refreshed (acquisition point)
            close(at)
            current = (at, image[2], image)
    if current:
        close(current[0] + 5)
    return events


def render(shown, table):
    """Compose the shown objects into one dark-on-white image (width, height, bytes)."""
    left = min(x for _, x, _ in shown)
    top = min(y for _, _, y in shown)
    right = max(x + obj[0] for obj, x, _ in shown)
    bottom = max(y + obj[1] for obj, _, y in shown)
    width, height = right - left, bottom - top
    canvas = bytearray([255]) * (width * height)
    for (obj_width, obj_height, rle), x, y in shown:
        pixels = decode_rle(rle, obj_width, obj_height).translate(table)
        for row in range(obj_height):
            start = (y - top + row) * width + (x - left)
            line = pixels[row * obj_width:(row + 1) * obj_width]
            # Overlapping objects: keep text from either.
            canvas[start:start + obj_width] = bytes(map(min, canvas[start:start + obj_width], line))
    return width, height, bytes(canvas)


def write_pgm(path, width, height, pixels, scale=None, pad=12):
    """Binary PGM (Tesseract reads it natively) with a white margin; small captions upscaled."""
    if scale is None:
        scale = 2 if height < SMALL_CAPTION else 1
    out_width = width * scale + 2 * pad
    blank = b"\xff" * out_width
    rows = [blank] * pad
    for row in range(height):
        line = pixels[row * width:(row + 1) * width]
        wide = b"\xff" * pad + bytes(b for b in line for _ in range(scale)) + b"\xff" * pad
        rows.extend([wide] * scale)
    rows.extend([blank] * pad)
    with open(path, "wb") as out:
        out.write(b"P5\n%d %d\n255\n" % (out_width, height * scale + 2 * pad))
        out.write(b"".join(rows))


# --------------------------------------------------------------------- OCR ---
def tesseract():
    found = shutil.which("tesseract")
    if not found and os.name == "nt":
        candidate = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tesseract-OCR" / "tesseract.exe"
        found = str(candidate) if candidate.is_file() else None
    return found


def installed_langs():
    """Tesseract models available here, or None when Tesseract is missing."""
    exe = tesseract()
    if not exe:
        return None
    result = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return sorted(line.strip() for line in result.stdout.splitlines()[1:] if line.strip())


def ocr_images(paths, lang, workdir):
    """Text of each image, in order. Each Tesseract run reads a list file (the
    model loads once per run); one single-threaded run per CPU core."""
    exe = tesseract()
    if not exe:
        raise RuntimeError("Tesseract is not installed (apt-get install tesseract-ocr tesseract-ocr-<lang>)")
    runs = max(1, min(os.cpu_count() or 1, 8, len(paths) // 20 or 1))
    chunks = [paths[i::runs] for i in range(runs)]
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    processes = []
    for number, chunk in enumerate(chunks):
        listing = Path(workdir) / f"images{number}.txt"
        listing.write_text("\n".join(str(p) for p in chunk) + "\n", encoding="utf-8")
        base = Path(workdir) / f"ocr{number}"
        processes.append((base, chunk, subprocess.Popen(
            [exe, str(listing), str(base), "-l", lang, "--psm", "6", "-c", "page_separator=\f"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)))
    texts = [""] * len(paths)
    for number, (base, chunk, process) in enumerate(processes):
        _, error = process.communicate()
        if process.returncode:
            raise RuntimeError("tesseract failed: " + error.decode("utf-8", "replace").strip()[-500:])
        pages = base.with_suffix(".txt").read_text(encoding="utf-8", errors="replace").split("\f")
        if len(pages) < len(chunk):
            raise RuntimeError(f"tesseract returned {len(pages)} pages for {len(chunk)} images")
        for offset, page in enumerate(pages[:len(chunk)]):
            texts[number + offset * runs] = page
    return texts


def tidy_line(line, lang):
    line = line.strip()
    if lang != "tha":
        line = line.replace("|", "I")  # Latin-script models read a capital I as a bar
    else:
        # Fonts draw sara am as nikhahit + sara aa, and sara ae as two sara e.
        line = line.replace("ํา", "ำ").replace("เเ", "แ")
    return re.sub(r"\s{2,}", " ", line)


def stamp(seconds):
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def sup_to_srt(sup_path, lang, srt_path, progress=None):
    """OCR one .sup stream into an SRT; returns the number of subtitles written."""
    events = captions(Path(sup_path).read_bytes())
    with tempfile.TemporaryDirectory(prefix="pgs-") as workdir:
        images = []
        for number, (_, _, width, height, pixels) in enumerate(events):
            image = Path(workdir) / f"{number:05}.pgm"
            write_pgm(image, width, height, pixels)
            images.append(image)
            if progress and number % 50 == 0:
                progress(number, len(events), "rendering")
        if progress:
            progress(len(events), len(events), "OCR")
        texts = ocr_images(images, lang, workdir) if images else []
    entries = []
    for (start, end, *_), text in zip(events, texts):
        lines = [tidy_line(line, lang) for line in text.splitlines()]
        lines = [line for line in lines if line]
        if lines:
            entries.append((start, end, "\n".join(lines)))
    partial = Path(str(srt_path) + ".partial")
    with partial.open("w", encoding="utf-8-sig", newline="\r\n") as out:
        for number, (start, end, text) in enumerate(entries, 1):
            out.write(f"{number}\n{stamp(start)} --> {stamp(end)}\n{text}\n\n")
    os.replace(partial, srt_path)
    return len(entries)


# --------------------------------------------------------------------- job ---
def pgs_tracks(path):
    raw = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
                                   "stream=index,codec_name:stream_tags=language,title", "-of", "json", str(path)],
                                  text=True, encoding="utf-8", errors="replace")
    return [{"index": s["index"], "language": (s.get("tags") or {}).get("language", "und"),
             "title": (s.get("tags") or {}).get("title", "")}
            for s in json.loads(raw).get("streams", []) if s.get("codec_name") == "hdmv_pgs_subtitle"]


def mux(source, srts, output, drop_pgs, pgs_indexes):
    """Copy every stream of the source and add the SRT tracks (language + title kept)."""
    partial = output.with_name(output.stem + ".part.mkv")
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    for srt, _ in srts:
        command += ["-sub_charenc", "UTF-8", "-i", str(srt)]
    command += ["-map", "0"]
    if drop_pgs:
        command += [arg for index in pgs_indexes for arg in ("-map", f"-0:{index}")]
    for number in range(len(srts)):
        command += ["-map", f"{number + 1}:0"]
    command += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0", *INTERLEAVE]
    # The SRT inputs are mapped last, so they are the last output streams.
    probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=index", "-of", "json",
                                                str(source)], text=True))
    kept = len(probe.get("streams", [])) - (len(pgs_indexes) if drop_pgs else 0)
    for number, (_, track) in enumerate(srts):
        out_index = kept + number
        title = re.sub(r"\s*\bPGS\b", "", track["title"]).strip(" -[]")
        command += [f"-c:{out_index}", "srt", f"-metadata:s:{out_index}", f"language={track['language']}",
                    f"-metadata:s:{out_index}", f"title={title + ' ' if title else ''}(OCR)",
                    f"-disposition:{out_index}", "0"]
    command.append(str(partial))
    try:
        subprocess.run(command, check=True)
        os.replace(partial, output)
    finally:
        partial.unlink(missing_ok=True)


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "--sup":
        count = sup_to_srt(sys.argv[2], sys.argv[3], sys.argv[4])
        print(f"{count} subtitles -> {sys.argv[4]}")
        return
    if len(sys.argv) != 3:
        raise SystemExit("usage: pgs_to_srt.py config.json state.json")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    config_path, state_path = map(Path, sys.argv[1:])
    config = json.loads(config_path.read_text(encoding="utf-8"))
    files = [Path(item).resolve() for item in config.get("files", [])]
    for path in files:
        if DOWNLOADS not in path.parents or not path.is_file():
            raise RuntimeError(f"invalid downloaded file: {path}")
    job_id = config_path.name.split(".", 1)[0]
    parent = DOWNLOADS / "srt" / job_id
    parent.mkdir(parents=True, exist_ok=True)
    available = installed_langs()
    outputs = []
    update_state(state_path, phase="ocr", status="running", files=[str(x) for x in files], outputs=[])
    try:
        if available is None:
            raise RuntimeError("Tesseract is not installed (apt-get install tesseract-ocr tesseract-ocr-tha ...)")
        for file_number, source in enumerate(files, 1):
            found = pgs_tracks(source)
            tracks = [t for t in found if t["language"] not in SKIP_LANGS]
            skipped = len(found) - len(tracks)
            print(f"==> [{file_number}/{len(files)}] {source.name}: {len(found)} PGS track(s)"
                  + (f", {skipped} skipped ({', '.join(sorted(SKIP_LANGS))})" if skipped else ""), flush=True)
            if not tracks:
                continue
            stem = source.stem.rstrip(" .")
            langs = [t["language"] for t in tracks]
            srts = []
            with tempfile.TemporaryDirectory(prefix="pgs-") as workdir:
                for track_number, track in enumerate(tracks, 1):
                    lang = config.get("ocr_lang") or TESSERACT_LANGS.get(track["language"], "eng")
                    if lang not in available:
                        raise RuntimeError(f"no Tesseract model '{lang}' for track {track['index']} ({track['language']}); "
                                           f"installed: {', '.join(available) or 'none'}")
                    tag = track["language"] if track["language"] != "und" else lang.split("_")[0]
                    name = f"{stem}.{tag}.srt" if langs.count(track["language"]) == 1 else f"{stem}.{tag}.{track['index']}.srt"
                    sup = Path(workdir) / f"{track['index']}.sup"
                    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
                                    "-map", f"0:{track['index']}", "-c", "copy", str(sup)], check=True)
                    began = time.time()

                    def progress(done, total, step, _n=track_number):
                        share = ((file_number - 1) + (_n - 1 + (done / max(1, total)) * 0.5) / len(tracks)) / len(files)
                        update_state(state_path, progress=int(share * 100), current_file=str(source),
                                     speed=f"track {_n}/{len(tracks)} · {step}")

                    count = sup_to_srt(sup, lang, parent / name, progress)
                    print(f"    track {track['index']} {track['language']} {track['title']!r}: {count} subtitles "
                          f"({lang}, {time.time() - began:.0f}s) -> {name}", flush=True)
                    srts.append((parent / name, track))
                    outputs.append(str(parent / name))
                    update_state(state_path, outputs=outputs)
            if config.get("mux") and srts:
                output = parent / f"{stem}.mkv"
                mux(source, srts, output, bool(config.get("drop_pgs")), [t["index"] for t in tracks])
                outputs.append(str(output))
                print(f"    muxed {len(srts)} SRT track(s) -> {output.name}", flush=True)
                update_state(state_path, outputs=outputs)
        videos = [path for path in outputs if path.endswith(".mkv")]
        update_state(state_path, phase="completed", status="completed", progress=100, outputs=outputs,
                     video_files=videos)
        print(f"==> PGS to SRT completed: {len(outputs)} file(s)", flush=True)
    except BaseException as exc:
        update_state(state_path, phase="failed", status="failed", error=str(exc) or type(exc).__name__)
        raise


if __name__ == "__main__":
    main()
