import base64
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from camsync import auth, engine  # noqa: E402
from camsync.config import Config  # noqa: E402
from camsync.history import History, parse_log  # noqa: E402
from camsync.yadisk import AuthError, Cancelled, YaDisk, YaDiskError  # noqa: E402


def item(name, body=None, shot="2026-12-25T09:56:06+00:00"):
    body = body if body is not None else name.encode()
    return {"name": name, "path": f"disk:/Cam/{name}", "size": len(body), "body": body,
            "md5": hashlib.md5(body).hexdigest(), "exif": {"date_time": shot}}


class FakeDisk:
    def __init__(self, items, delay=0.0, fail=None):
        self.items, self.delay, self.fail = items, delay, fail or {}
        self.lock, self.active, self.peak, self.started = threading.Lock(), 0, 0, 0

    def list_files(self, _path):
        return self.items

    def download(self, path, dest, _md5, cancel):
        with self.lock:
            self.active += 1
            self.started += 1
            self.peak = max(self.peak, self.active)
        try:
            deadline = time.monotonic() + self.delay
            while time.monotonic() < deadline:
                if cancel.is_set():
                    raise Cancelled()
                time.sleep(0.005)
            if path in self.fail:
                raise self.fail[path]
            body = next(i["body"] for i in self.items if i["path"] == path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                raise AssertionError(f"overwrite {dest}")
            dest.write_bytes(body)
            return len(body)
        finally:
            with self.lock:
                self.active -= 1


class EngineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "photos"
        self.root.mkdir()
        self.state = engine.State(Path(tmp.name) / "state.json")

    def sync(self, disk, cancel=None, dry_run=False, **cfg):
        cfg = {"layout": "year", "min_free_gb": 0, **cfg}
        eng = engine.SyncEngine(Config(__file__, "disk:/Cam", str(self.root), **cfg), self.state)
        with mock.patch.object(engine, "YaDisk", lambda _t: disk), mock.patch.object(engine, "load_token"):
            return eng.run(cancel=cancel, dry_run=dry_run)

    def files(self):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file())

    def test_parallel_is_capped_at_ten(self):
        items = [item(f"2026-01-01 00-00-{i:02}.JPG") for i in range(40)]
        disk = FakeDisk(items, delay=0.05)
        res = self.sync(disk, parallel_downloads=50)
        self.assertEqual((res.downloaded, disk.peak), (40, 10))
        self.assertEqual(len(self.files()), 40)
        self.assertEqual(self.sync(FakeDisk(items)).already_synced, 40)

    def test_names_photo_local_video_utc_and_clashes(self):
        items = [item("2026-12-25 12-56-06.JPG"), item("2026-12-25 12-56-06_44900385.JPG"),
                 item("2027-01-01 02-00-00.MP4", shot="2026-12-31T21:00:00+00:00")]
        self.sync(FakeDisk(items, delay=0.02), video_time="utc")
        self.assertEqual(self.files(), ["2026/2026-12/2026-12-25-[12-56-06]-1.jpg",
                                        "2026/2026-12/2026-12-25-[12-56-06].jpg",
                                        "2026/2026-12/2026-12-31-[21-00-00].mp4"])
        mtime = (self.root / self.files()[0]).stat().st_mtime
        self.assertEqual(datetime.fromtimestamp(mtime, timezone.utc).hour, 9)

    def test_video_local_time(self):
        self.sync(FakeDisk([item("2027-01-01 02-00-00.MP4", shot="2026-12-31T21:00:00+00:00")]))
        self.assertEqual(self.files(), ["2027/2027-01/2027-01-01-[02-00-00].mp4"])

    def test_not_configured(self):
        with self.assertRaisesRegex(engine.SyncError, "выберите папку"):
            engine.SyncEngine(Config(__file__, "disk:/Cam", ""), self.state).run()

    def test_flat_files_are_moved_and_others_left_alone(self):
        items = [item("2026-12-25 12-56-06.JPG"), item("2026-12-25 13-00-00.JPG")]
        self.sync(FakeDisk(items), layout="flat")
        (self.root / "2026-12-25 13-00-00.JPG").unlink()  # deleted by the user: must stay deleted
        (self.root / "my own.jpg").write_bytes(b"mine")
        occupied = self.root / "2026/2026-12/2026-12-25-[12-56-06].jpg"
        occupied.parent.mkdir(parents=True)
        occupied.write_bytes(b"other photo")

        before = self.files()
        self.assertEqual(self.sync(FakeDisk(items), dry_run=True).moved, 1)
        self.assertEqual(self.files(), before)

        self.assertEqual(self.sync(FakeDisk(items)).moved, 1)
        self.assertEqual(occupied.read_bytes(), b"other photo")
        self.assertEqual(self.files(), ["2026/2026-12/2026-12-25-[12-56-06]-1.jpg",
                                        "2026/2026-12/2026-12-25-[12-56-06].jpg", "my own.jpg"])
        again = self.sync(FakeDisk(items))
        self.assertEqual((again.moved, again.downloaded), (0, 0))

    def test_single_failure_does_not_stop_the_rest(self):
        items = [item(f"2026-01-01 00-00-{i:02}.JPG") for i in range(20)]
        res = self.sync(FakeDisk(items, fail={items[3]["path"]: YaDiskError("x")}))
        self.assertEqual((res.downloaded, res.failed), (19, 1))

    def test_fatal_errors_stop_early(self):
        items = [item(f"2026-01-01 00-{i // 60:02}-{i % 60:02}.JPG") for i in range(100)]
        for exc, raised in ((AuthError("401"), AuthError), (YaDiskError("net"), engine.SyncError)):
            disk = FakeDisk(items, fail={i["path"]: exc for i in items})
            with self.assertRaises(raised):
                self.sync(disk)
            self.assertLess(disk.started, 40)
        with mock.patch.object(engine.shutil, "disk_usage", return_value=mock.Mock(free=0)), \
                self.assertRaisesRegex(engine.SyncError, "Мало места"):
            self.sync(FakeDisk(items))

    def test_cancel(self):
        items = [item(f"2026-01-01 00-00-{i:02}.JPG") for i in range(30)]
        cancel = threading.Event()
        threading.Timer(0.1, cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(Cancelled):
            self.sync(FakeDisk(items, delay=20), cancel=cancel)
        self.assertLess(time.monotonic() - started, 5)

    def test_history(self):
        items = [item("2026-01-01 00-00-01.JPG"), item("2026-01-01 00-00-02.JPG")]
        self.sync(FakeDisk(items, fail={items[1]["path"]: YaDiskError("x")}))
        self.sync(FakeDisk(items[:1]))  # nothing new: not recorded
        with self.assertRaises(AuthError):
            self.sync(FakeDisk(items, fail={items[1]["path"]: AuthError("401")}))
        first, second = History(self.state.path.with_name("history.jsonl")).load()
        self.assertEqual((first["files"], first["failed"], first["error"]),
                         ([[items[0]["md5"], items[0]["name"], items[0]["size"]]], 1, None))
        self.assertEqual((second["files"], second["error"]), ([], "401"))
        self.assertEqual(engine.State(self.state.path).last["remote_total"], 1)

    def test_log_import(self):
        lines = """2026-12-20 10:00:00 INFO    К загрузке: 2 файлов, 5.0 МБ
2026-12-20 10:00:03 INFO    Скачан a.JPG -> D:\\x\\a.JPG
2026-12-20 10:00:09 INFO    Синхронизация: на Диске 5, уже было 3, найдено локально 0, скачано 1 (2.5 МБ), ошибок 1
2026-12-20 10:15:00 INFO    Синхронизация: на Диске 5, уже было 5, найдено локально 0, скачано 0 (0.0 МБ), ошибок 0
2026-12-20 10:30:00 ERROR   Ошибка синхронизации
Traceback (most recent call last):
2026-12-20 10:30:00 ERROR   Нет связи
2026-12-20 10:45:00 INFO    К загрузке: 9 файлов, 5.0 МБ
2026-12-20 10:45:01 INFO    Скачан b.JPG -> D:\\x\\b.JPG
2026-12-20 10:45:02 INFO    Синхронизация прервана""".splitlines()
        a, err, b = parse_log(lines, {"a.JPG": "k"})
        self.assertEqual((a["files"], a["seconds"], a["bytes"], a["failed"]),
                         ([["k", "a.JPG", None]], 9, 2621440, 1))
        self.assertEqual((err["error"], err["files"]), ("Нет связи", []))
        self.assertEqual(b["files"], [[None, "b.JPG", None]])


class AuthTest(unittest.TestCase):
    def test_pkce_exchange(self):
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                seen.update(form)
                ok = form["code"] == "1234567"
                self.send_response(200 if ok else 400)
                self.end_headers()
                self.wfile.write(json.dumps({"access_token": "tok", "expires_in": 60} if ok else
                                            {"error": "bad_verification_code"}).encode())

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        with self.assertRaises(YaDiskError):
            auth.Login("not an id")
        login = auth.Login("0" * 32)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(login.url).query))
        with mock.patch.object(auth, "OAUTH", f"http://127.0.0.1:{server.server_port}"):
            with self.assertRaisesRegex(YaDiskError, "bad_verification_code"):
                login.finish("0000000")
            self.assertEqual(login.finish(" 1234567 ")["access_token"], "tok")
        digest = hashlib.sha256(seen["code_verifier"].encode()).digest()
        self.assertEqual(base64.urlsafe_b64encode(digest).rstrip(b"=").decode(), query["code_challenge"])
        self.assertNotIn("client_secret", seen)


if __name__ == "__main__":
    unittest.main()
