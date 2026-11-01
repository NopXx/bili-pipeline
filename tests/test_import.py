import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


class ImportTests(unittest.TestCase):
    """Import from a local folder: hardlinks into downloads/imported/<folder>/."""

    def serve(self, directory, extra_env=None):
        env = {"BILI_JOBS_DIR": str(Path(directory) / "jobs"), "BILI_DOWNLOADS_DIR": str(Path(directory) / "downloads"),
               "BILI_WEB_TOKEN": "test-token", **(extra_env or {})}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        (Path(directory) / "downloads").mkdir(exist_ok=True)
        spec = importlib.util.spec_from_file_location("import_test_web", SCRIPTS / "bili_web.py")
        web = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(web)
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.addCleanup(stop)

        def post(route, body):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{route}", data=json.dumps(body).encode(),
                                         headers={"X-Token": "test-token", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as response:
                return json.load(response)
        return web, post

    def make_library(self, directory):
        library = Path(directory) / "library" / "Season 2"
        (library / "extras").mkdir(parents=True)
        for name in ("E10.mkv", "E2.mkv", "notes.txt"):
            (library / name).write_bytes(b"video " + name.encode())
        return library

    def test_list_shows_media_in_natural_order(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            library = self.make_library(directory)
            _, post = self.serve(directory)
            listing = post("/api/import/list", {"path": str(library)})
            self.assertEqual([f["name"] for f in listing["files"]], ["E2.mkv", "E10.mkv"])
            self.assertTrue(all(f["linkable"] for f in listing["files"]))
            self.assertEqual([d["name"] for d in listing["dirs"]], ["extras"])
            self.assertEqual(listing["parent"], os.path.realpath(library.parent))

    def test_import_hardlinks_without_copying(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            library = self.make_library(directory)
            web, post = self.serve(directory)
            paths = [str(library / "E2.mkv"), str(library / "E10.mkv")]
            result = post("/api/import", {"paths": paths})
            self.assertEqual((result["linked"], result["copied"], result["errors"]), (2, 0, []))
            linked = Path(web.IMPORT_DIR) / "Season 2" / "E2.mkv"
            self.assertTrue(os.path.samefile(linked, library / "E2.mkv"))
            self.assertEqual(os.stat(library / "E2.mkv").st_nlink, 2)
            # importing again is a no-op; deleting the link keeps the original
            self.assertEqual(post("/api/import", {"paths": paths})["skipped"], 2)
            linked.unlink()
            self.assertTrue((library / "E2.mkv").is_file())
            # the linked file is now an ordinary downloaded file to the rest of the app
            names = [f["relative"] for f in post("/api/files/downloads", {})]
            self.assertIn(os.path.join("imported", "Season 2", "E10.mkv"), names)

    def test_import_rejects_non_media_and_downloads(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            library = self.make_library(directory)
            _, post = self.serve(directory)
            inside = Path(directory) / "downloads" / "film.mkv"
            inside.write_bytes(b"x")
            result = post("/api/import", {"paths": [str(library / "notes.txt"), str(inside)]})
            self.assertEqual(result["linked"], 0)
            self.assertEqual(len(result["errors"]), 2)

    def test_cross_drive_needs_explicit_copy(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            library = self.make_library(directory)
            web, post = self.serve(directory)
            with patch.object(web.os, "link", side_effect=OSError(18, "Invalid cross-device link")):
                refused = post("/api/import", {"paths": [str(library / "E2.mkv")]})
                self.assertEqual((refused["linked"], refused["copied"], len(refused["errors"])), (0, 0, 1))
                copied = post("/api/import", {"paths": [str(library / "E2.mkv")], "copy": True})
                self.assertEqual(copied["copied"], 1)
            target = Path(web.IMPORT_DIR) / "Season 2" / "E2.mkv"
            self.assertEqual(target.read_bytes(), b"video E2.mkv")
            self.assertFalse(os.path.samefile(target, library / "E2.mkv"))

    def test_import_roots_limit_browsing(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            library = self.make_library(directory)
            _, post = self.serve(directory, {"BILI_IMPORT_ROOTS": str(library)})
            self.assertEqual(len(post("/api/import/list", {"path": str(library)})["files"]), 2)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                post("/api/import/list", {"path": str(library.parent)})
            self.assertEqual(caught.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
