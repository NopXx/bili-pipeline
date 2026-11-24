import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import pgs_to_srt  # noqa: E402

# Palette: 1 = light fill (text), 2 = dark outline.
FILL, OUTLINE = 1, 2


def segment(seconds, kind, payload):
    pts = int(seconds * 90000).to_bytes(4, "big")
    return b"PG" + pts + b"\0\0\0\0" + bytes([kind]) + len(payload).to_bytes(2, "big") + payload


def composition(seconds, objects, state=0x80):
    body = (1920).to_bytes(2, "big") + (1080).to_bytes(2, "big") + b"\x10" + b"\0\1" + bytes([state, 0, 0, len(objects)])
    for object_id, x, y in objects:
        body += object_id.to_bytes(2, "big") + b"\0\0" + x.to_bytes(2, "big") + y.to_bytes(2, "big")
    return segment(seconds, 0x16, body)


def palette(seconds, alpha=255):
    entries = bytes([FILL, 235, 128, 128, alpha, OUTLINE, 16, 128, 128, alpha])
    return segment(seconds, 0x14, b"\0\0" + entries)


def bitmap(seconds, object_id, width, height, rle):
    body = object_id.to_bytes(2, "big") + b"\0\xc0" + (len(rle) + 4).to_bytes(3, "big")
    return segment(seconds, 0x15, body + width.to_bytes(2, "big") + height.to_bytes(2, "big") + rle)


def end(seconds):
    return segment(seconds, 0x80, b"")


# 4x2 object: row 0 = fill, fill, outline, transparent; row 1 = transparent.
RLE = bytes([FILL, FILL, OUTLINE, 0, 0x01, 0, 0, 0, 0x04, 0, 0])


def shown(start, rle=RLE, objects=((0, 100, 900),)):
    return composition(start, list(objects)) + palette(start) + bitmap(start, 0, 4, 2, rle) + end(start)


def cleared(at):
    return composition(at, [], state=0) + end(at)


class DecodeTests(unittest.TestCase):
    def test_rle_runs(self):
        # 2 pixels of colour 5 (short coloured run), 70 transparent (long run), end of line.
        data = bytes([0, 0x80 | 2, 5, 0, 0x40, 70, 0, 0])
        self.assertEqual(pgs_to_srt.decode_rle(data, 72, 1), bytes([5, 5]) + bytes(70))
        long_coloured = bytes([0, 0xC0 | 1, 0x2C, 9])  # 300 pixels of colour 9
        self.assertEqual(pgs_to_srt.decode_rle(long_coloured, 300, 1), bytes([9]) * 300)

    def test_caption_is_dark_text_on_white_with_timing(self):
        events = pgs_to_srt.captions(shown(1.0) + cleared(3.5))
        self.assertEqual(len(events), 1)
        start, stop, width, height, pixels = events[0]
        self.assertEqual((start, stop, width, height), (1.0, 3.5, 4, 2))
        self.assertEqual(pixels, bytes([0, 0, 255, 255, 255, 255, 255, 255]))

    def test_refreshed_caption_is_one_event_and_next_caption_closes_it(self):
        other = bytes([OUTLINE, FILL, FILL, FILL, 0, 0, 0, 0x04, 0, 0])
        stream = shown(1.0) + shown(2.0) + shown(4.0, rle=other) + cleared(6.0)
        self.assertEqual([(e[0], e[1]) for e in pgs_to_srt.captions(stream)], [(1.0, 4.0), (4.0, 6.0)])

    def test_palette_made_transparent_hides_the_caption(self):
        hide = composition(2.5, [(0, 100, 900)], state=0) + palette(2.5, alpha=0) + end(2.5)
        events = pgs_to_srt.captions(shown(1.0) + hide)
        self.assertEqual([(e[0], e[1]) for e in events], [(1.0, 2.5)])

    def test_missing_clear_is_capped(self):
        events = pgs_to_srt.captions(shown(1.0) + shown(60.0, rle=bytes([OUTLINE, FILL, 0, 0x02, 0, 0, 0, 0x04, 0, 0])))
        self.assertEqual(events[0][1], 1.0 + pgs_to_srt.MAX_SHOW)

    def test_two_objects_are_composed_into_one_image(self):
        stream = (composition(1.0, [(0, 10, 900), (1, 10, 950)]) + palette(1.0) + bitmap(1.0, 0, 4, 2, RLE)
                  + bitmap(1.0, 1, 4, 2, RLE) + end(1.0) + cleared(2.0))
        _, _, width, height, pixels = pgs_to_srt.captions(stream)[0]
        self.assertEqual((width, height), (4, 52))
        self.assertEqual(pixels[50 * 4:51 * 4], bytes([0, 0, 255, 255]))

    def test_not_pgs_is_rejected(self):
        with self.assertRaises(ValueError):
            pgs_to_srt.captions(b"WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n")


class TextTests(unittest.TestCase):
    def test_thai_sara_am_and_ae_are_joined(self):
        self.assertEqual(pgs_to_srt.tidy_line("นํา เเมว", "tha"), "นำ แมว")

    def test_thai_phrase_spaces_are_kept(self):
        self.assertEqual(pgs_to_srt.tidy_line("ต้องฝึกฝนหลายปี พอล", "tha"), "ต้องฝึกฝนหลายปี พอล")

    def test_latin_bar_becomes_capital_i(self):
        self.assertEqual(pgs_to_srt.tidy_line("  |'m here  ", "eng"), "I'm here")

    def test_srt_written_from_ocr_text(self):
        with tempfile.TemporaryDirectory() as directory:
            sup = Path(directory) / "a.sup"
            sup.write_bytes(shown(1.0) + cleared(2.25) + shown(3.0, rle=bytes([OUTLINE, FILL, 0, 0x02, 0, 0, 0, 0x04, 0, 0]))
                            + cleared(4.0))
            out = Path(directory) / "a.srt"
            with patch.object(pgs_to_srt, "ocr_images", return_value=["Hello\n\n", "  \n"]):
                self.assertEqual(pgs_to_srt.sup_to_srt(sup, "eng", out), 1)
            self.assertEqual(out.read_bytes().decode("utf-8-sig"),
                             "1\r\n00:00:01,000 --> 00:00:02,250\r\nHello\r\n\r\n")


class JobTests(unittest.TestCase):
    def test_thai_tracks_are_skipped_and_kept_in_the_mux(self):
        tracks = [{"index": 3, "language": "tha", "title": "Thai PGS"},
                  {"index": 4, "language": "eng", "title": "English"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Movie.mkv"
            source.write_bytes(b"x")
            config = root / "job1.config.json"
            config.write_text(json.dumps({"files": [str(source)], "mux": True, "drop_pgs": True}), encoding="utf-8")
            ocr, muxed = [], []
            with patch.object(pgs_to_srt, "DOWNLOADS", root), \
                    patch.object(pgs_to_srt, "pgs_tracks", return_value=tracks), \
                    patch.object(pgs_to_srt, "installed_langs", return_value=["eng", "tha"]), \
                    patch.object(pgs_to_srt, "update_state"), \
                    patch.object(pgs_to_srt.subprocess, "run"), \
                    patch.object(pgs_to_srt, "sup_to_srt", side_effect=lambda sup, lang, out, progress=None: ocr.append(lang) or 1), \
                    patch.object(pgs_to_srt, "mux", side_effect=lambda *args: muxed.append(args)), \
                    patch.object(sys, "argv", ["pgs_to_srt.py", str(config), str(root / "job1.json")]):
                pgs_to_srt.main()
            self.assertEqual(ocr, ["eng"])
            [(_, srts, _, drop, dropped)] = muxed
            self.assertEqual([track["index"] for _, track in srts], [4])
            self.assertEqual((drop, dropped), (True, [4]))  # the Thai PGS track stays in the file


class WebTests(unittest.TestCase):
    def test_job_runs_in_subtitle_lane_and_rejects_bad_input(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch.dict(
            os.environ, {"BILI_JOBS_DIR": directory, "BILI_DOWNLOADS_DIR": directory, "BILI_WEB_TOKEN": "test-token"}
        ):
            spec = importlib.util.spec_from_file_location("pgs_test_web", SCRIPTS / "bili_web.py")
            web = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(web)
            source = Path(directory) / "Movie.mkv"
            source.write_bytes(b"x")
            item = web.jobs[web.enqueue_pgs({"files": [str(source)], "ocr_lang": "tha", "mux": True, "drop_pgs": True})]
            self.assertEqual(item["lane"], "subtitle")
            self.assertEqual(item["command"][1], web.PGS_TO_SRT)
            meta = json.loads(Path(item["meta"]).read_text(encoding="utf-8"))
            self.assertEqual((meta["kind"], meta["ocr_lang"], meta["mux"], meta["drop_pgs"]), ("pgs_srt", "tha", True, True))
            for body in ({"files": []}, {"files": [os.path.join(directory, "missing.mkv")]},
                         {"files": [str(source)], "ocr_lang": "../x"}):
                with self.subTest(body), self.assertRaises(ValueError):
                    web.enqueue_pgs(body)


if __name__ == "__main__":
    unittest.main()
