"""Configuration, paths and logging setup."""

import json
import logging
import os
import shutil
import sys
from dataclasses import dataclass, fields
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CONFIG_FILE = ROOT / "config.json"
CONFIG_EXAMPLE = ROOT / "config.example.json"
STATE_FILE = DATA_DIR / "state.json"
TOKEN_FILE = DATA_DIR / "token.json"
LOG_FILE = DATA_DIR / "sync.log"


@dataclass
class Config:
    token_file: str
    remote_path: str
    local_path: str
    client_id: str = ""           # Yandex OAuth app used to sign in; not a secret
    layout: str = "flat"          # "flat" -> local_path/name, "year" -> local_path/YYYY/YYYY-MM/YYYY-MM-DD-[HH-MM-SS].ext
    video_time: str = "local"     # time in video names, layout "year": "local" (as photos) or "utc"
    interval_minutes: int = 15
    parallel_downloads: int = 10  # files downloaded at the same time, 1..10
    min_free_gb: float = 5.0
    dedupe_existing: bool = True  # skip remote files whose exact copy already exists locally


def load_config() -> Config:
    if not CONFIG_FILE.exists():
        shutil.copyfile(CONFIG_EXAMPLE, CONFIG_FILE)
    raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    known = {f.name for f in fields(Config)}
    cfg = Config(**{k: v for k, v in raw.items() if k in known})
    # a relative path is counted from the app folder
    cfg.token_file = str(ROOT / os.path.expandvars(os.path.expanduser(cfg.token_file)))
    if cfg.layout not in ("flat", "year"):
        raise ValueError(f'config.json: layout должен быть "flat" или "year", а не "{cfg.layout}"')
    if cfg.video_time not in ("local", "utc"):
        raise ValueError(f'config.json: video_time должен быть "local" или "utc", а не "{cfg.video_time}"')
    return cfg


def save_config(values: dict) -> None:
    """Update config.json, keeping the keys that are not in `values`."""
    raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({**raw, **values}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)


def missing_setup(cfg: Config) -> str | None:
    """What still has to be set up before the first sync, or None."""
    if not Path(cfg.token_file).exists():
        return "войдите в Яндекс в окне настроек"
    if not cfg.local_path:
        return "выберите папку на компьютере в окне настроек"
    return None


def load_token(token_file: str) -> str:
    path = Path(token_file)
    if not path.exists():
        raise FileNotFoundError(
            f"Вход в Яндекс не выполнен (нет файла {path}). Откройте настройки и войдите."
        )
    token = json.loads(path.read_text(encoding="utf-8-sig")).get("access_token", "")
    if len(token) < 30:
        raise ValueError(f"В {path} нет корректного access_token")
    return token


def setup_logging(console: bool = False) -> logging.Logger:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("camsync")
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if console and sys.stdout:
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(fmt)
        log.addHandler(ch)
    return log
