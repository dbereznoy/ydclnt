"""Sync history: data/history.jsonl, one JSON object per sync that did something or failed.

{"at": start time, "seconds": duration, "files": [[state key, remote name, size], ...],
 "bytes": total, "failed": count, "error": text or null}

Checks that found nothing new are not recorded. On first use the history is imported
from sync.log, which older versions of the app wrote.
"""

import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path, PurePosixPath

log = logging.getLogger("camsync")

_LINE = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\w+) +(.*)")
_SAVED = re.compile(r"Скачан (.+?) -> ")
_DONE = re.compile(r"Синхронизация: .*?\(([\d.]+) МБ\).*ошибок (\d+)")


class History:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> list[dict]:
        """Records, oldest first. A damaged line is skipped."""
        records = []
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                try:
                    records.append(json.loads(line))
                except ValueError:
                    pass
        return records

    def append(self, started: datetime, files: list, size: int, failed: int, error: str | None) -> None:
        self._write([make_record(started, datetime.now(), files, size, failed, error)], "a")

    def import_log(self, log_file: Path, done: dict) -> None:
        """Create the history from sync.log unless it already exists."""
        if self.path.exists():
            return
        keys = {PurePosixPath(rec["remote"]).name: key for key, rec in done.items()}
        lines = []
        for n in (3, 2, 1, 0):  # rotated logs first
            p = log_file.with_name(f"{log_file.name}.{n}") if n else log_file
            if p.exists():
                lines += p.read_text(encoding="utf-8", errors="replace").splitlines()
        records = parse_log(lines, keys)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(_dump(r) for r in records), encoding="utf-8")
        os.replace(tmp, self.path)
        log.info("История: импортировано из журнала записей: %d", len(records))

    def _write(self, records: list[dict], mode: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, mode, encoding="utf-8") as f:
            f.writelines(_dump(r) for r in records)


def _dump(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False) + "\n"


def make_record(started, ended, files, size, failed, error) -> dict:
    return {"at": started.isoformat(timespec="seconds"),
            "seconds": round((ended - started).total_seconds()),
            "files": files, "bytes": size, "failed": failed, "error": error}


def parse_log(lines: list[str], keys: dict[str, str]) -> list[dict]:
    records, files, started, last = [], [], None, None
    error_next = False

    def close(when, size=0, failed=0, error=None):
        nonlocal files, started
        if files or failed or error:
            records.append(make_record(started or when, when, files, size, failed, error))
        files, started = [], None

    for line in lines:
        m = _LINE.match(line)
        if not m:
            continue
        when, level, text = datetime.fromisoformat(m[1]), m[2], m[3]
        if error_next and level == "ERROR":  # the message follows the "Ошибка синхронизации" traceback
            close(when, error=text)
            error_next = False
        elif text == "Ошибка синхронизации":
            error_next = True
        elif text.startswith("К загрузке"):
            close(last or when)  # the previous run was killed before it could finish
            started = when
        elif saved := _SAVED.match(text):
            started = started or when
            files.append([keys.get(saved[1]), saved[1], None])
        elif total := _DONE.match(text):
            close(when, int(float(total[1]) * 2**20), int(total[2]))
        elif text == "Синхронизация прервана":
            close(when)
        last = when
    close(last)
    return records
