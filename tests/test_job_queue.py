import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from job_queue import JobQueue, visible_convert_gpus  # noqa: E402


class FakeProcess:
    next_pid = 1000

    def __init__(self, command, **kwargs):
        self.command = command
        self.env = kwargs["env"]
        self.returncode = None
        self.pid = FakeProcess.next_pid
        FakeProcess.next_pid += 1

    def poll(self):
        return self.returncode


class QueueTests(unittest.TestCase):
    def test_torrent_inspection_starts_during_download(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch(
            "job_queue.subprocess.Popen", FakeProcess
        ):
            queue = JobQueue(directory, convert_gpus=[])
            queue.submit("a" * 16, "download", ["fake", "download"])
            queue.pump()
            queue.submit("b" * 16, "inspect", ["fake", "inspect"])
            queue.pump()
            self.assertEqual(queue.jobs["a" * 16]["status"], "running")
            self.assertEqual(queue.jobs["b" * 16]["status"], "running")

    def test_download_starts_while_conversion_is_running(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch(
            "job_queue.subprocess.Popen", FakeProcess
        ):
            queue = JobQueue(directory, convert_gpus=[])
            queue.submit("c" * 16, "convert", ["fake", "convert"])
            queue.pump()
            self.assertEqual(queue.jobs["c" * 16]["status"], "running")

            queue.submit("d" * 16, "download", ["fake", "download"])
            queue.pump()
            self.assertEqual(queue.jobs["c" * 16]["status"], "running")
            self.assertEqual(queue.jobs["d" * 16]["status"], "running")

    def test_lanes_and_pause_resume(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch("job_queue.subprocess.Popen", FakeProcess), patch(
            "job_queue.os.killpg", create=True
        ) as signal_group, patch("job_queue.signal.SIGSTOP", 19, create=True), patch("job_queue.signal.SIGCONT", 18, create=True):
            completed = []
            queue = JobQueue(directory, lambda item, code: completed.append((item["job"], code)), download_concurrency=1, convert_gpus=[])
            for job, lane in (("a" * 16, "download"), ("b" * 16, "download"),
                              ("c" * 16, "convert"), ("d" * 16, "upload")):
                queue.submit(job, lane, ["fake", job])
            queue.pump()
            self.assertEqual(queue.jobs["a" * 16]["status"], "running")
            self.assertEqual(queue.jobs["b" * 16]["status"], "queued")
            self.assertEqual(queue.jobs["c" * 16]["status"], "running")
            self.assertEqual(queue.jobs["d" * 16]["status"], "running")

            queue.pause("a" * 16)
            queue.pump()
            self.assertEqual(queue.jobs["b" * 16]["status"], "running")
            with self.assertRaisesRegex(ValueError, "busy"):
                queue.resume("a" * 16)
            queue.jobs["b" * 16]["proc"].returncode = 0
            queue.pump()
            queue.resume("a" * 16)
            self.assertEqual(queue.jobs["a" * 16]["status"], "running")
            self.assertEqual(completed, [("b" * 16, 0)])
            self.assertTrue(signal_group.called)

    def test_queued_pause_survives_restart(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            queue = JobQueue(directory)
            queue.submit("e" * 16, "upload", ["fake"])
            queue.pause("e" * 16)
            recovered = JobQueue(directory)
            self.assertEqual(recovered.jobs["e" * 16]["status"], "paused")
            recovered.resume("e" * 16)
            self.assertEqual(recovered.jobs["e" * 16]["status"], "queued")
            state = json.loads((Path(directory) / ("e" * 16 + ".json")).read_text())
            self.assertEqual(state["status"], "queued")

    def test_two_downloads_run_together_and_third_waits(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch(
            "job_queue.subprocess.Popen", FakeProcess
        ):
            queue = JobQueue(directory, download_concurrency=2, convert_gpus=[])
            for letter in "abc":
                queue.submit(letter * 16, "download", ["fake", letter])
            queue.pump()
            self.assertEqual([queue.jobs[letter * 16]["status"] for letter in "abc"],
                             ["running", "running", "queued"])
            queue.jobs["a" * 16]["proc"].returncode = 0
            queue.pump()
            self.assertEqual([queue.jobs[letter * 16]["status"] for letter in "abc"],
                             ["completed", "running", "running"])

    def test_download_concurrency_is_bounded(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            for value in (0, 9, "abc"):
                with self.assertRaisesRegex(ValueError, "download concurrency"):
                    JobQueue(directory, download_concurrency=value)

    def test_two_conversions_use_separate_gpus(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch(
            "job_queue.subprocess.Popen", FakeProcess
        ):
            queue = JobQueue(directory, convert_gpus=[0, 1])
            for letter in "abc":
                queue.submit(letter * 16, "convert", ["fake", letter])
            queue.pump()
            self.assertEqual([queue.jobs[letter * 16]["status"] for letter in "abc"],
                             ["running", "running", "queued"])
            self.assertEqual(queue.jobs["a" * 16]["proc"].env["CUDA_VISIBLE_DEVICES"], "0")
            self.assertEqual(queue.jobs["b" * 16]["proc"].env["CUDA_VISIBLE_DEVICES"], "1")
            queue.jobs["a" * 16]["proc"].returncode = 0
            queue.pump()
            self.assertEqual(queue.jobs["c" * 16]["proc"].env["CUDA_VISIBLE_DEVICES"], "0")

    def test_single_gpu_keeps_one_conversion_slot(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch(
            "job_queue.subprocess.Popen", FakeProcess
        ):
            queue = JobQueue(directory, convert_gpus=[0])
            for letter in "ab":
                queue.submit(letter * 16, "convert", ["fake", letter])
            queue.pump()
            self.assertEqual(queue.jobs["b" * 16]["status"], "queued")

    def test_chosen_gpu_is_waited_for_without_blocking_others(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch(
            "job_queue.subprocess.Popen", FakeProcess
        ):
            queue = JobQueue(directory, convert_gpus=[0, 1])
            queue.submit("a" * 16, "convert", ["fake"], want_gpu="1")
            queue.submit("b" * 16, "convert", ["fake"], want_gpu=1)
            queue.submit("c" * 16, "convert", ["fake"])
            queue.pump()
            self.assertEqual([queue.jobs[letter * 16]["gpu"] for letter in "abc"], ["1", None, "0"])
            self.assertEqual(queue.jobs["a" * 16]["proc"].env["CUDA_VISIBLE_DEVICES"], "1")

            # GPU 0 frees up: the job waiting for GPU 1 stays queued.
            queue.jobs["c" * 16]["proc"].returncode = 0
            queue.pump()
            self.assertEqual(queue.jobs["b" * 16]["status"], "queued")
            queue.jobs["a" * 16]["proc"].returncode = 0
            queue.pump()
            self.assertEqual(queue.jobs["b" * 16]["gpu"], "1")

    def test_chosen_gpu_survives_restart_and_falls_back_when_gone(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory, patch(
            "job_queue.subprocess.Popen", FakeProcess
        ):
            JobQueue(directory, convert_gpus=[0, 1]).submit("a" * 16, "convert", ["fake"], want_gpu="1")
            self.assertEqual(JobQueue(directory, convert_gpus=[0, 1]).jobs["a" * 16]["want_gpu"], "1")
            queue = JobQueue(directory, convert_gpus=[0])
            queue.pump()
            self.assertEqual(queue.jobs["a" * 16]["gpu"], "0")

    def test_gpu_detection_respects_visible_devices(self):
        with patch.dict("job_queue.os.environ", {"CUDA_VISIBLE_DEVICES": "1,0"}):
            self.assertEqual(visible_convert_gpus(), ["1", "0"])


if __name__ == "__main__":
    unittest.main()
