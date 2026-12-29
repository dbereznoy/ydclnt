"""Yandex sign-in: authorization code + PKCE, so the app needs no client secret.

The user signs in in the browser, Yandex shows a short code, the user pastes it into the
settings window, and the code is exchanged for a token that stays on this computer.
Docs: https://yandex.ru/dev/id/doc/ru/codes/screen-code
"""

import base64
import hashlib
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from .yadisk import USER_AGENT, YaDiskError

OAUTH = "https://oauth.yandex.ru"
REDIRECT_URI = f"{OAUTH}/verification_code"


class Login:
    """One sign-in attempt: open `url` in the browser, then call `finish` with the code."""

    def __init__(self, client_id: str):
        self.client_id = client_id.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{32}", self.client_id):
            raise YaDiskError("ID приложения — это 32 символа (цифры и буквы a–f) со страницы oauth.yandex.ru")
        self.verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=")
        self.url = f"{OAUTH}/authorize?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge.decode(), "code_challenge_method": "S256", "force_confirm": "yes"})

    def finish(self, code: str) -> dict:
        """Exchange the code; returns the content of the token file."""
        body = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code.strip(),
                                       "client_id": self.client_id, "code_verifier": self.verifier})
        req = urllib.request.Request(f"{OAUTH}/token", data=body.encode(), headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read())
                message = err.get("error_description") or err.get("error")
            except ValueError:
                message = f"HTTP {e.code}"
            raise YaDiskError(f"Яндекс не принял код: {message}. Нажмите «Войти» и получите новый") from None
        except OSError as e:
            raise YaDiskError(f"Нет связи с Яндексом: {e}") from None
        token = {"access_token": data["access_token"], "client_id": self.client_id,
                 "issued_at": datetime.now().isoformat(timespec="seconds")}
        if data.get("expires_in"):
            expires = datetime.now() + timedelta(seconds=int(data["expires_in"]))
            token["expires_at"] = expires.isoformat(timespec="seconds")
        return token


def save_token(path: Path, token: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(token, indent=2), encoding="utf-8")
    os.replace(tmp, path)
