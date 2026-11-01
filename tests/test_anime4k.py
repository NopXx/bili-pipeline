import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import torch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import anime4k_torch  # noqa: E402


def shader(name):
    return (SCRIPTS / "anime4k_shaders" / f"Anime4K_Restore_CNN_{name}.glsl").read_text(encoding="utf-8")


class ModelTests(unittest.TestCase):
    def test_every_shader_takes_the_fast_path(self):
        for name in ("M", "L", "VL", "UL", "Soft_M", "Soft_L", "Soft_VL"):
            with self.subTest(name):
                self.assertIsNotNone(anime4k_torch.Anime4KRestore(shader(name)).fast)

    def test_fast_path_matches_general_path(self):
        torch.manual_seed(0)
        rgb = torch.rand(1, 3, 24, 32, dtype=torch.float64)
        for name in ("M", "VL"):
            with self.subTest(name):
                model = anime4k_torch.Anime4KRestore(shader(name)).double()
                with torch.no_grad():
                    fast = model(rgb)
                    model.fast = None
                    general = model(rgb)
                self.assertLess((fast - general).abs().max().item(), 1e-9)

    def test_restore_changes_the_image_but_not_its_size(self):
        rgb = torch.rand(1, 3, 16, 20)
        with torch.no_grad():
            out = anime4k_torch.Anime4KRestore(shader("L")).eval()(rgb)
        self.assertEqual(out.shape, rgb.shape)
        self.assertGreater((out - rgb).abs().mean().item(), 1e-4)

    def test_strength_blends_between_source_and_anime4k(self):
        torch.manual_seed(1)
        rgb = torch.rand(1, 3, 12, 16, dtype=torch.float64)
        text = shader("M")
        with torch.no_grad():
            full = anime4k_torch.Anime4KRestore(text).double()(rgb)
            none = anime4k_torch.Anime4KRestore(text, strength=0).double()(rgb)
            half = anime4k_torch.Anime4KRestore(text, strength=0.5).double()(rgb)
        self.assertLess((none - rgb).abs().max().item(), 1e-12)
        self.assertLess((half - (rgb + 0.5 * (full - rgb))).abs().max().item(), 1e-12)

    def test_p010_round_trip(self):
        width, height = 16, 8
        # A luma ramp over neutral chroma: every value stays inside the RGB
        # gamut, so the BT.709 conversion must give back the same codes.
        y = (torch.arange(width * height) * 7 % 876 + 64).to(torch.int32)
        uv = torch.full((width * height // 2,), 512, dtype=torch.int32)
        raw = (torch.cat([y, uv]) << 6).to(torch.int16).numpy().tobytes()
        back = anime4k_torch.rgb_to_p010(anime4k_torch.p010_to_rgb(raw, width, height, "cpu", torch.float64))
        a = torch.frombuffer(bytearray(raw), dtype=torch.int16).to(torch.int32) & 0xFFFF
        b = torch.frombuffer(bytearray(back), dtype=torch.int16).to(torch.int32) & 0xFFFF
        self.assertLessEqual(((a >> 6) - (b >> 6))[: width * height].abs().max().item(), 1)


class WorkerCommandTests(unittest.TestCase):
    def test_encoders_interleave_strictly(self):
        # Without this the muxer writes seconds of copied audio before the first
        # (slower) video frame, and VLC drops every frame: sound, no picture.
        import anime4k_upscale
        video = {"index": 0, "codec_type": "video", "disposition": {"default": 1}, "tags": {}}
        info = {"streams": [video, {"index": 1, "codec_type": "audio", "disposition": {"default": 1}}]}
        command = anime4k_upscale.encoder_command(Path("in.mkv"), info, video, (1920, 1080), "24000/1001", {}, "nvenc",
                                                  Path("out.mkv"))
        self.assertEqual(command[command.index("-max_interleave_delta") + 1], "0")
        self.assertIn("-max_interleave_delta", anime4k_upscale.INTERLEAVE)


class WebTests(unittest.TestCase):
    def load_web(self, directory):
        spec = importlib.util.spec_from_file_location("anime4k_test_web", SCRIPTS / "bili_web.py")
        web = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(web)
        return web

    def test_job_runs_in_convert_lane_and_uploads_after(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch.dict(
            os.environ, {"BILI_JOBS_DIR": directory, "BILI_DOWNLOADS_DIR": directory, "BILI_WEB_TOKEN": "test-token"}
        ):
            web = self.load_web(directory)
            source = Path(directory) / "Episode 01.mkv"
            source.write_bytes(b"x")
            job = web.enqueue_anime4k({"files": [str(source)], "model": "UL", "cq": 20, "upload": True})
            item = web.jobs[job]
            self.assertEqual(item["lane"], "convert")
            self.assertEqual(item["command"][1], web.ANIME4K_UPSCALE)
            meta = json.loads(Path(item["meta"]).read_text(encoding="utf-8"))
            self.assertEqual((meta["kind"], meta["model"], meta["cq"]), ("anime4k", "UL", 20))
            output = Path(directory) / "anime4k" / job / "Episode 01.mkv"
            Path(item["state"]).write_text(json.dumps({"outputs": [str(output)]}), encoding="utf-8")
            web.on_job_complete(item, 0)
            upload = next(other for other in web.jobs.values() if other["lane"] == "upload")
            config = json.loads((Path(directory) / f"{upload['job']}.config.json").read_text(encoding="utf-8"))
            self.assertEqual(config["kind"], "source")
            self.assertEqual(config["paths"], [str(output)])
            self.assertTrue(config["remove_source"])

    def test_no_upload_queues_nothing(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch.dict(
            os.environ, {"BILI_JOBS_DIR": directory, "BILI_DOWNLOADS_DIR": directory, "BILI_WEB_TOKEN": "test-token"}
        ):
            web = self.load_web(directory)
            source = Path(directory) / "a.mkv"
            source.write_bytes(b"x")
            item = web.jobs[web.enqueue_anime4k({"files": [str(source)]})]
            Path(item["state"]).write_text(json.dumps({"outputs": [str(source)]}), encoding="utf-8")
            web.on_job_complete(item, 0)
            self.assertFalse(any(other["lane"] == "upload" for other in web.jobs.values()))

    def test_bad_options_are_rejected(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch.dict(
            os.environ, {"BILI_JOBS_DIR": directory, "BILI_DOWNLOADS_DIR": directory, "BILI_WEB_TOKEN": "test-token"}
        ):
            web = self.load_web(directory)
            self.assertEqual(web.anime4k_config({"strength": 1.3})["strength"], 1.3)
            for body in ({"model": "XL"}, {"cq": 99}, {"height": 900}, {"preset": "slow"}, {"encoder": "qsv"},
                         {"strength": 2.5}, {"strength": "x"}):
                with self.subTest(body), self.assertRaises(ValueError):
                    web.anime4k_config(body)
            with self.assertRaises(ValueError):
                web.enqueue_anime4k({"files": [os.path.join(directory, "missing.mkv")]})


if __name__ == "__main__":
    unittest.main()
