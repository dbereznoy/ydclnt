"""Minimal Yandex.Disk REST client (stdlib only)."""

import hashlib
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__

API = "https://cloud-api.yandex.net/v1/disk"
USER_AGENT = f"ydclnt/{__version__}"
CHUNK = 1 << 20


class YaDiskError(Exception):
    pass


class AuthError(YaDiskError):
    pass


class Cancelled(Exception):
    pass


_NET_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError)


class YaDisk:
    def __init__(self, token: str):
        self.token = token

    def _get(self, path: str, params: dict) -> dict:
        url = f"{API}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"OAuth {self.token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                if e.code == 401:
                    raise AuthError("Токен Яндекса недействителен или отозван (401)") from None
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(2 * 2 ** attempt)
                    continue
                try:
                    msg = json.loads(body).get("message") or body
                except ValueError:
                    msg = body
                raise YaDiskError(f"Яндекс.Диск ответил HTTP {e.code}: {msg[:200]}") from None
            except _NET_ERRORS as e:
                if attempt < 3:
                    time.sleep(2 * 2 ** attempt)
                    continue
                raise YaDiskError(f"Нет связи с Яндекс.Диском: {e}") from None
        raise YaDiskError("unreachable")

    def count(self, path: str) -> int:
        """Number of items directly in the folder; fails if it is missing or not accessible."""
        data = self._get("/resources", {"path": path, "limit": 1, "fields": "type,_embedded.total"})
        if data.get("type") != "dir":
            raise YaDiskError(f"Это не папка: {path}")
        return data["_embedded"]["total"]

    def list_files(self, path: str) -> list[dict]:
        """All files under `path`, recursively. Each item has name, path, size, md5, created, exif."""
        fields = ",".join(
            ["_embedded.total"]
            + [f"_embedded.items.{f}" for f in ("name", "path", "type", "size", "md5", "created", "exif")]
        )
        files, offset, limit = [], 0, 1000
        while True:
            data = self._get("/resources", {"path": path, "limit": limit, "offset": offset, "fields": fields})
            emb = data.get("_embedded") or {}
            batch = emb.get("items") or []
            for it in batch:
                if it.get("type") == "dir":
                    files.extend(self.list_files(it["path"]))
                else:
                    files.append(it)
            offset += len(batch)
            if not batch or offset >= emb.get("total", 0):
                return files

    def download(self, remote_path: str, dest: Path, expected_md5: str | None = None,
                 cancel=None) -> int:
        """Download to dest via a .part file; verifies md5. Returns bytes written."""
        href = self._get("/resources/download", {"path": remote_path})["href"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        h = hashlib.md5()
        written = 0
        try:
            req = urllib.request.Request(href, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    chunk = r.read(CHUNK)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    written += len(chunk)
            if expected_md5 and h.hexdigest() != expected_md5:
                raise YaDiskError(f"Контрольная сумма не совпала: {remote_path}")
            os.replace(tmp, dest)
            return written
        except _NET_ERRORS as e:
            raise YaDiskError(f"Ошибка загрузки {remote_path}: {e}") from None
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
