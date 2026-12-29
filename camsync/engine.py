"""Sync engine: Yandex.Disk folder -> local folder, one way, never deletes anything.

Rules
- A remote file is identified by its md5. Once it is synced (downloaded, or found
  locally as an exact copy) it is recorded in data/state.json and never downloaded
  again, even if the local copy is later deleted or moved.
- Before downloading, pending remote files are compared with files already in the
  local folder by size, then md5, so photos that are already there under another
  name are not duplicated.
- Up to `parallel_downloads` (at most 10) files are downloaded at the same time.
- With layout "year" files go to YYYY/YYYY-MM/YYYY-MM-DD-[HH-MM-SS].ext, and files
  downloaded earlier are moved there too.
- Name clashes with different content get a " (1)" suffix ("-1" in the year layout).
- File mtime is set to the shooting time (EXIF) or upload time.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import Callable

from .config import STATE_FILE, Config, load_token, missing_setup
from .history import History
from .yadisk import AuthError, Cancelled, YaDisk, YaDiskError

log = logging.getLogger("camsync")

ProgressFn = Callable[[str], None]

MAX_PARALLEL = 10
VIDEO_EXT = {".mp4", ".mov", ".avi", ".3gp", ".webm", ".mkv", ".m4v"}
NAME_TIME = re.compile(r"(\d{4})-(\d\d)-(\d\d) (\d\d)-(\d\d)-(\d\d)")


class SyncError(Exception):
    pass


@dataclass
class SyncResult:
    remote_total: int = 0
    already_synced: int = 0
    matched_local: int = 0
    downloaded: int = 0
    moved: int = 0  # already downloaded files moved into the year layout
    failed: int = 0
    bytes_downloaded: int = 0
    files: list = field(default_factory=list)    # downloaded: [state key, remote name, size]
    pending: list = field(default_factory=list)  # items still to download (dry run)

    @property
    def pending_bytes(self) -> int:
        return sum(it.get("size", 0) for it in self.pending)


class State:
    def __init__(self, path: Path = STATE_FILE):
        self.path = path
        data = {}
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
        self.done: dict = data.get("done", {})            # remote key -> {"local", "how", "at"}
        self.last: dict = data.get("last", {})            # last finished check: {"at", "remote_total"}
        self.md5_cache: dict = data.get("md5_cache", {})  # local abs path -> [size, mtime_ns, md5]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"last": self.last, "done": self.done, "md5_cache": self.md5_cache},
                                  ensure_ascii=False, indent=0), encoding="utf-8")
        for attempt in range(10):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:  # the history window is reading the file at this moment
                if attempt == 9:
                    raise
                time.sleep(0.05)


def remote_key(item: dict) -> str:
    return item.get("md5") or f'{item["path"]}|{item.get("size")}'


def shot_time(item: dict) -> datetime | None:
    for value in ((item.get("exif") or {}).get("date_time"), item.get("created")):
        if value:
            try:
                return datetime.fromisoformat(value).astimezone()
            except ValueError:
                pass
    return None


def year_layout(name: str, shot: datetime | None, video_utc: bool) -> tuple[str, str]:
    """(folder, file stem) in the year layout: "2026/2026-12", "2026-12-25-[12-56-06]".

    The time is the phone's local time, which Yandex.Disk puts in the file name.
    With `video_utc` videos use UTC instead, as some other photo organisers name them.
    """
    when = None
    if video_utc and PurePosixPath(name).suffix.lower() in VIDEO_EXT:
        when = shot and shot.astimezone(timezone.utc)
    elif m := NAME_TIME.match(name):
        try:
            when = datetime(*map(int, m.groups()))
        except ValueError:
            pass
    when = when or shot
    if when is None:
        return "unknown", PurePosixPath(name).stem
    return f"{when:%Y}/{when:%Y-%m}", f"{when:%Y-%m-%d-[%H-%M-%S]}"


class _StopFlag:
    """Set either by the user's cancel event or by the engine after a fatal error."""

    def __init__(self, cancel: threading.Event):
        self._cancel, self._own = cancel, threading.Event()

    def set(self) -> None:
        self._own.set()

    def is_set(self) -> bool:
        return self._own.is_set() or self._cancel.is_set()


def md5_file(path: str, cancel: threading.Event | None = None) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            h.update(chunk)
    return h.hexdigest()


class SyncEngine:
    MAX_CONSECUTIVE_FAILURES = 3

    def __init__(self, cfg: Config, state: State | None = None):
        self.cfg = cfg
        self.state = state or State()
        self.history = History(self.state.path.with_name("history.jsonl"))
        self.local_root = Path(cfg.local_path)
        self.remote_root = PurePosixPath("/" + cfg.remote_path.removeprefix("disk:").strip("/"))

    # ── public ──────────────────────────────────────────────────────────
    def run(self, progress: ProgressFn = lambda s: None, cancel: threading.Event | None = None,
            dry_run: bool = False) -> SyncResult:
        cancel = cancel or threading.Event()
        res = SyncResult()
        if dry_run:
            return self._run(res, progress, cancel, dry_run)
        self.history.import_log(self.state.path.with_name("sync.log"), self.state.done)
        started, error = datetime.now(), None
        try:
            return self._run(res, progress, cancel, dry_run)
        except Cancelled:
            raise
        except Exception as e:
            error = str(e)
            raise
        finally:
            if res.files or res.failed or error:
                self.history.append(started, res.files, res.bytes_downloaded, res.failed, error)

    def _run(self, res, progress, cancel, dry_run) -> SyncResult:
        if todo := missing_setup(self.cfg):
            raise SyncError(f"Настройка не завершена: {todo}")
        if not self.local_root.is_dir():
            raise SyncError(f"Локальная папка не найдена: {self.local_root}")

        disk = YaDisk(load_token(self.cfg.token_file))
        progress("Получаю список файлов на Яндекс.Диске…")
        remote = disk.list_files(str(self.remote_root))
        res.remote_total = len(remote)

        pending = [it for it in remote if remote_key(it) not in self.state.done]
        res.already_synced = len(remote) - len(pending)

        try:
            if self.cfg.layout == "year":
                self._organize(remote, res, progress, cancel, dry_run)
            if pending and self.cfg.dedupe_existing:
                pending = self._skip_existing(pending, res, progress, cancel, dry_run)
            if dry_run:
                res.pending = pending
                return res
            self._download_all(disk, pending, res, progress, cancel)
            self.state.last = {"at": datetime.now().isoformat(timespec="seconds"), "remote_total": res.remote_total}
        finally:
            self.state.save()  # in a dry run only the local md5 cache changes
        log.info("Синхронизация: на Диске %d, уже было %d, найдено локально %d, скачано %d (%.1f МБ), перенесено %d, ошибок %d",
                 res.remote_total, res.already_synced, res.matched_local, res.downloaded,
                 res.bytes_downloaded / 2**20, res.moved, res.failed)
        return res

    # ── steps ───────────────────────────────────────────────────────────
    def _skip_existing(self, pending, res, progress, cancel, dry_run):
        sizes = {it.get("size") for it in pending}
        candidates: dict[int, list[str]] = {}
        progress("Сверяю с файлами на ПК…")
        for dirpath, _dirs, files in os.walk(self.local_root):
            for fn in files:
                if fn.endswith(".part"):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    size = os.path.getsize(p)
                except OSError:
                    continue
                if size in sizes:
                    candidates.setdefault(size, []).append(p)

        remaining = []
        for i, it in enumerate(pending, 1):
            if cancel.is_set():
                raise Cancelled()
            hit = None
            for p in candidates.get(it.get("size"), []):
                progress(f"Сверяю с файлами на ПК: {i}/{len(pending)}")
                if self._local_md5(p, cancel) == it.get("md5"):
                    hit = p
                    break
            if hit:
                res.matched_local += 1
                if not dry_run:
                    self._mark_done(it, hit, "existing")
            else:
                remaining.append(it)
        if res.matched_local:
            log.info("Уже есть на ПК под другим именем: %d файлов", res.matched_local)
        return remaining

    def _organize(self, remote, res, progress, cancel, dry_run):
        """Move files this app downloaded earlier into the year layout.

        Only files recorded as downloaded and still at their recorded path are touched;
        everything else in the local folder is left alone.
        """
        by_key = {remote_key(it): it for it in remote}
        for key, rec in self.state.done.items():
            if cancel.is_set():
                raise Cancelled()
            src = Path(rec["local"])
            if rec["how"] != "downloaded" or not src.is_relative_to(self.local_root) or not src.is_file():
                continue
            item = by_key.get(key)
            shot = shot_time(item) if item else datetime.fromtimestamp(src.stat().st_mtime).astimezone()
            folder, stem = year_layout(PurePosixPath(rec["remote"]).name, shot, self.cfg.video_time == "utc")
            if src.parent == self.local_root / folder:
                continue
            res.moved += 1
            if dry_run:
                continue
            progress(f"Раскладываю по годам: {src.name}")
            target = self._free_name(self.local_root / folder, stem, src.suffix.lower(), "-{}")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                src.rename(target)  # on Windows fails instead of overwriting
            except OSError as e:
                res.moved -= 1
                log.warning("Не перенесён %s: %s", src, e)  # retried on the next sync
                continue
            rec["local"] = str(target)
            if cached := self.state.md5_cache.pop(str(src), None):
                self.state.md5_cache[str(target)] = cached
            log.info("Перенесён %s -> %s", src.name, target)

    def _download_all(self, disk, pending, res, progress, cancel):
        """Download in parallel. Workers only transfer files; names, state and counters
        are handled in this thread, so they need no locking."""
        if not pending:
            return
        workers = max(1, min(MAX_PARALLEL, int(self.cfg.parallel_downloads)))
        max_fails = max(self.MAX_CONSECUTIVE_FAILURES, workers)
        total_mb = sum(it.get("size", 0) for it in pending) / 2**20
        log.info("К загрузке: %d файлов, %.1f МБ, потоков: %d", len(pending), total_mb, workers)
        min_free = self.cfg.min_free_gb * 2**30
        queue = iter(pending)
        active: dict[Future, tuple[dict, Path]] = {}
        stop = _StopFlag(cancel)
        error: Exception | None = None  # first fatal error; running transfers are then stopped
        fails_in_row = finished = 0

        with ThreadPoolExecutor(workers, thread_name_prefix="download") as pool:
            try:
                while True:
                    while error is None and not cancel.is_set() and len(active) < workers:
                        it = next(queue, None)
                        if it is None:
                            break
                        # running transfers may not have used their space yet: count them in full
                        reserved = sum(x.get("size", 0) for x, _ in active.values())
                        free = shutil.disk_usage(self.local_root).free
                        if free - reserved - it.get("size", 0) < min_free:
                            if active:
                                queue = chain([it], queue)  # re-check once a transfer finishes
                                break
                            error = SyncError(f"Мало места на диске: свободно {free / 2**30:.1f} ГБ "
                                              f"(минимум {self.cfg.min_free_gb} ГБ)")
                            break
                        target = self._target_path(it, {t for _, t in active.values()})
                        active[pool.submit(disk.download, it["path"], target, it.get("md5"), stop)] = (it, target)
                    if not active:
                        break
                    progress(f"Скачиваю {finished + 1}/{len(pending)}: {next(iter(active.values()))[0]['name']}")
                    for fut in wait(active, return_when=FIRST_COMPLETED).done:
                        it, target = active.pop(fut)
                        finished += 1
                        try:
                            size = fut.result()
                            when = shot_time(it)
                            if when:
                                os.utime(target, (when.timestamp(),) * 2)
                        except Cancelled:
                            continue
                        except AuthError as e:
                            error = error or e
                            stop.set()
                            continue
                        except (YaDiskError, OSError) as e:
                            res.failed += 1
                            fails_in_row += 1
                            log.error("Не скачан %s: %s", it["path"], e)
                            if fails_in_row >= max_fails and error is None:
                                error = SyncError(f"Несколько ошибок подряд, последняя: {e}")
                                stop.set()
                            continue
                        fails_in_row = 0
                        self._mark_done(it, str(target), "downloaded")
                        res.downloaded += 1
                        res.bytes_downloaded += size
                        res.files.append([remote_key(it), it["name"], size])
                        log.info("Скачан %s -> %s", it["name"], target)
                        if res.downloaded % 10 == 0:
                            self.state.save()
            finally:
                stop.set()  # an unexpected error must not leave transfers running
        if error is not None:
            raise error
        if cancel.is_set():
            raise Cancelled()

    # ── helpers ─────────────────────────────────────────────────────────
    def _target_path(self, item: dict, taken: set[Path]) -> Path:
        name = PurePosixPath(item["name"])
        if self.cfg.layout == "year":
            folder, stem = year_layout(item["name"], shot_time(item), self.cfg.video_time == "utc")
            return self._free_name(self.local_root / folder, stem, name.suffix.lower(), "-{}", taken)
        rel_dir = PurePosixPath(item["path"].removeprefix("disk:")).parent.relative_to(self.remote_root)
        return self._free_name(self.local_root.joinpath(*rel_dir.parts), name.stem, name.suffix, " ({})", taken)

    @staticmethod
    def _free_name(folder: Path, stem: str, suffix: str, numbering: str, taken: set[Path] = frozenset()) -> Path:
        target = folder / f"{stem}{suffix}"
        n = 1
        while target in taken or target.exists() or target.with_name(target.name + ".part").exists():
            target = folder / f"{stem}{numbering.format(n)}{suffix}"
            n += 1
        return target

    def _local_md5(self, path: str, cancel) -> str | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        cached = self.state.md5_cache.get(path)
        if cached and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
            return cached[2]
        md5 = md5_file(path, cancel)
        self.state.md5_cache[path] = [st.st_size, st.st_mtime_ns, md5]
        return md5

    def _mark_done(self, item: dict, local: str, how: str) -> None:
        self.state.done[remote_key(item)] = {
            "remote": item["path"], "local": local, "how": how,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
