import importlib.util
import itertools
import json
import random
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import mux_subs  # noqa: E402

STREAMS = [{"index": 0, "codec_type": "video", "codec_name": "h264"},
           {"index": 1, "codec_type": "audio", "codec_name": "ac3"},
           {"index": 2, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"},
           {"index": 3, "codec_type": "subtitle", "codec_name": "subrip"},
           {"index": 4, "codec_type": "attachment", "codec_name": "ttf"}]


GAPS = random.Random(1)


def after(command, flag):
    return [command[i + 1] for i, arg in enumerate(command) if arg == flag]


class NameTests(unittest.TestCase):
    def test_language_from_file_name(self):
        for name, lang in (("Movie.tha.12.srt", "tha"), ("Movie.th.srt", "tha"), ("Movie (2017) WEB-DL Tha.ass", "tha"),
                           ("S01E02.en.vtt", "eng"), ("Movie.srt", "und"), ("The.Hitman's.Bodyguard.eng.srt", "eng")):
            with self.subTest(name):
                self.assertEqual(mux_subs.guess_language(name), lang)

    def test_one_video_takes_every_subtitle(self):
        subs = [{"path": "/d/a.srt"}, {"path": "/d/other.ass"}]
        self.assertEqual(mux_subs.pair(["/d/Movie.mkv"], subs), {"/d/Movie.mkv": subs})

    def test_several_videos_pair_by_name_then_episode(self):
        videos = ["/d/Show S01E01.mkv", "/d/Show S01E01 extra.mkv", "/d/Show S01E02.mkv"]
        subs = [{"path": "/s/Show S01E01 extra.tha.srt"}, {"path": "/s/show.s01e02.th.ass"}, {"path": "/s/Show S01E01.eng.srt"}]
        paired = mux_subs.pair(videos, subs)
        self.assertEqual(paired["/d/Show S01E01 extra.mkv"], [subs[0]])  # the longest matching name wins
        self.assertEqual(paired["/d/Show S01E02.mkv"], [subs[1]])
        self.assertEqual(paired["/d/Show S01E01.mkv"], [subs[2]])
        with self.assertRaises(ValueError):
            mux_subs.pair(videos, [{"path": "/s/Unrelated.srt"}])


class SrtTests(unittest.TestCase):
    def test_tis620_srt_is_read(self):
        with tempfile.TemporaryDirectory() as directory:
            thai = Path(directory) / "a.srt"
            thai.write_bytes("1\r\n00:00:01,000 --> 00:00:02,500\r\nสวัสดี\r\n\r\n".encode("cp874"))
            self.assertEqual(mux_subs.read_cues(thai), [(1.0, 2.5, "สวัสดี")])

    def test_parse_skips_numbers_tags_and_empty_cues(self):
        text = ("1\n00:00:01,000 --> 00:00:02,000\n{\\an8}<font face=\"Tahoma\"><font size=\"22\">บน</font></font>\n<i>สอง</i>\n\n"
                "2\n00:00:03.000 --> 00:00:04,000\n{\\p1}\n\n")
        self.assertEqual(mux_subs.parse_srt(text), [(1.0, 2.0, "บน\n<i>สอง</i>")])

    def test_written_with_offset_and_scale_and_negative_cues_dropped(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "o.srt"
            count = mux_subs.write_srt([(1.0, 1.2, "a"), (10.0, 11.5, "b")], out, offset=-2.0, scale=1.5)
            self.assertEqual(count, 1)
            self.assertEqual(out.read_text(encoding="utf-8"), "1\n00:00:13,000 --> 00:00:15,250\nb\n")


class SyncTests(unittest.TestCase):
    REF = list(itertools.accumulate(GAPS.uniform(1.0, 9.0) for _ in range(300)))  # irregular, like dialogue

    def test_offset_is_found(self):
        sub = [t - 13.644 for t in self.REF[20:250]]
        result = mux_subs.estimate(self.REF, sub)
        self.assertEqual(result["scale"], 1.0)
        self.assertAlmostEqual(result["offset"], 13.644, places=2)
        self.assertGreater(result["score"], 0.95)

    def test_frame_rate_scale_is_found(self):
        sub = [(t - 7.0) * 23.976 / 25 for t in self.REF]  # timed for a 25 fps release
        result = mux_subs.estimate(self.REF, sub)
        self.assertAlmostEqual(result["scale"], 25 / 23.976)
        self.assertAlmostEqual(result["offset"], 7.0, places=2)

    def test_status_and_reference_choice(self):
        refs = [{"index": 3, "codec": "dvd_subtitle", "language": "eng", "title": "", "times": [t + 50 for t in self.REF]},
                {"index": 10, "codec": "hdmv_pgs_subtitle", "language": "tha", "title": "", "times": self.REF}]
        with patch.object(mux_subs, "read_cues", return_value=[(t, t + 1, "x") for t in self.REF]):
            result = mux_subs.check_sync("v.mkv", "s.srt", refs, language="tha")
        self.assertEqual((result["status"], result["reference"]["index"]), ("synced", 10))
        with patch.object(mux_subs, "read_cues", return_value=[(t, t + 1, "x") for t in self.REF]):
            self.assertEqual(mux_subs.check_sync("v.mkv", "s.srt", [])["reason"], "no_reference")
        noise = [{**refs[1], "times": [i * 7.77 for i in range(200)]}]
        with patch.object(mux_subs, "read_cues", return_value=[(t, t + 1, "x") for t in self.REF]):
            self.assertEqual(mux_subs.check_sync("v.mkv", "s.srt", noise)["status"], "unknown")


class CommandTests(unittest.TestCase):
    def test_new_tracks_follow_kept_streams_and_first_is_default(self):
        subs = [{"path": "a.tha.ass", "language": "tha", "title": "Thai"}, {"path": "b.vtt", "language": "eng", "title": ""}]
        command = mux_subs.build_command("v.mkv", subs, ["0.srt", "1.srt"], "out.mkv", STREAMS,
                                         default=True, remove="image")
        self.assertEqual(after(command, "-map"), ["0", "-0:2", "1:0", "2:0"])  # the PGS track is dropped
        # 4 kept streams (video, audio, subrip, font) -> new subtitles are outputs 4 and 5.
        self.assertIn("-disposition:2", command)  # the kept subrip loses its default flag
        self.assertEqual(command[command.index("-disposition:4") + 1], "default")
        self.assertEqual(command[command.index("-disposition:5") + 1], "0")
        self.assertEqual(after(command, "-metadata:s:4"), ["language=tha", "title=Thai"])
        self.assertEqual(after(command, "-metadata:s:5"), ["language=eng"])

    def test_keep_everything(self):
        command = mux_subs.build_command("v.mkv", [{"path": "a.srt"}], ["a.srt"], "out.mkv", STREAMS,
                                         default=False, remove="none")
        self.assertEqual(after(command, "-map"), ["0", "1:0"])
        self.assertEqual(command[command.index("-disposition:5") + 1], "0")
        self.assertEqual(after(command, "-metadata:s:5"), ["language=und"])

    def test_remove_all_subtitles(self):
        command = mux_subs.build_command("v.mkv", [{"path": "a.srt"}], ["a.srt"], "out.mkv", STREAMS, remove="all")
        self.assertEqual(after(command, "-map"), ["0", "-0:2", "-0:3", "1:0"])
        self.assertEqual(command[command.index("-disposition:3") + 1], "default")


class WebTests(unittest.TestCase):
    def test_job_runs_in_subtitle_lane_and_rejects_bad_input(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch.dict(
            os.environ, {"BILI_JOBS_DIR": directory, "BILI_DOWNLOADS_DIR": directory, "BILI_WEB_TOKEN": "test-token"}
        ):
            spec = importlib.util.spec_from_file_location("mux_test_web", SCRIPTS / "bili_web.py")
            web = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(web)
            video = Path(directory) / "Movie.mkv"
            sub = Path(directory) / "Movie.tha.srt"
            for path in (video, sub):
                path.write_bytes(b"x")
            item = web.jobs[web.enqueue_mux_subs({"videos": [str(video)], "subs": [{"path": str(sub), "offset": "13.64"}]})]
            self.assertEqual(item["lane"], "subtitle")
            self.assertEqual(item["command"][1], web.MUX_SUBS)
            meta = json.loads(Path(item["meta"]).read_text(encoding="utf-8"))
            self.assertEqual((meta["kind"], meta["remove"], meta["default"]), ("mux_subs", "none", True))
            # language guessed from the file name
            self.assertEqual((meta["subs"][0]["language"], meta["subs"][0]["offset"], meta["subs"][0]["scale"]),
                             ("tha", 13.64, 1.0))
            with patch.object(web.mux_subs, "reference_tracks", return_value=[]) as refs:
                [result] = web.check_mux_subs({"videos": [str(video)], "subs": [str(sub)]})
                web.check_mux_subs({"videos": [str(video)], "subs": [str(sub)]})
            self.assertEqual((result["status"], result["path"]), ("unknown", str(sub)))
            self.assertEqual(refs.call_count, 1)  # the video's tracks are read once
            good = {"videos": [str(video)], "subs": [str(sub)]}
            for bad in ({**good, "videos": []}, {**good, "subs": []}, {**good, "videos": [str(sub)]},
                        {**good, "subs": [str(video)]}, {**good, "subs": [{"path": str(sub), "offset": "x"}]},
                        {**good, "subs": [{"path": str(sub), "offset": 4000}]}, {**good, "remove": "some"},
                        {**good, "subs": [{"path": str(sub), "scale": 2}]},
                        {**good, "subs": [{"path": str(sub), "language": "../x"}]},
                        {**good, "subs": [os.path.join(directory, "missing.srt")]}):
                with self.subTest(bad), self.assertRaises(ValueError):
                    web.enqueue_mux_subs(bad)


if __name__ == "__main__":
    unittest.main()
