"""System tray app: runs the sync on a timer and shows its status."""

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
import winreg
from datetime import datetime
from pathlib import Path

import pystray
from pystray import Menu
from pystray import MenuItem as Item

from .config import CONFIG_FILE, LOG_FILE, ROOT, TOKEN_FILE, load_config, missing_setup, setup_logging
from .engine import SyncEngine
from .icons import make_icon
from .yadisk import AuthError, Cancelled

APP_NAME = "YaDiskCameraSync"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STATUS_TEXT = {"idle": "Готово", "syncing": "Синхронизация", "error": "Ошибка", "paused": "Пауза", "setup": "Нужна настройка"}

log = logging.getLogger("camsync")


# ── autostart (HKCU\...\Run) ───────────────────────────────────────────
def autostart_command() -> str:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pythonw}" "{ROOT / "app.pyw"}"'


def autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
        return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass


# ── app ─────────────────────────────────────────────────────────────────
class TrayApp:
    def __init__(self):
        self.status = "idle"
        self.detail = "Запуск…"
        self.last_ok: datetime | None = None
        self.last_new = 0
        self.settings_shown = False
        self.paused = False
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.quit = threading.Event()
        self.cancel = threading.Event()
        self.icon = pystray.Icon(APP_NAME, make_icon("idle"), "Фотокамера → ПК", menu=self._menu())

    def _menu(self) -> Menu:
        return Menu(
            Item(lambda _: f"{STATUS_TEXT[self.status]}: {self.detail}"[:80], lambda: None, enabled=False),
            Item(lambda _: self._last_line(), lambda: None, enabled=False),
            Menu.SEPARATOR,
            Item("Синхронизировать сейчас", self.on_sync_now, default=True,
                 enabled=lambda _: self.status != "syncing"),
            Item(lambda _: "Продолжить" if self.paused else "Пауза", self.on_pause),
            Menu.SEPARATOR,
            Item("История синхронизаций", self.on_history),
            Item("Открыть папку с фото", self.on_open_folder),
            Item("Открыть журнал", lambda: os.startfile(LOG_FILE)),
            Item("Настройки", self.on_settings),
            Item("Запускать вместе с Windows", self.on_autostart, checked=lambda _: autostart_enabled()),
            Menu.SEPARATOR,
            Item("Выход", self.on_quit),
        )

    def _last_line(self) -> str:
        if not self.last_ok:
            return "Ещё не синхронизировалось"
        return f"Последняя: {self.last_ok:%d.%m %H:%M}, новых файлов: {self.last_new}"

    def _set(self, status: str, detail: str) -> None:
        with self.lock:
            changed = status != self.status
            self.status, self.detail = status, detail
        if changed:
            self.icon.icon = make_icon(status)
        self.icon.title = f"Фотокамера → ПК\n{STATUS_TEXT[status]}: {detail}"[:127]
        self.icon.update_menu()

    def _notify(self, text: str) -> None:
        try:
            self.icon.notify(text, "Фотокамера → ПК")
        except Exception:  # notifications are best-effort
            pass

    # ── worker ──────────────────────────────────────────────────────────
    def _worker(self) -> None:
        while not self.quit.is_set():
            if not self.paused:
                self._sync_once()
            interval = 15
            try:
                interval = max(1, int(load_config().interval_minutes))
            except Exception:
                pass
            self._wait(interval * 60)

    def _wait(self, seconds: float) -> None:
        """Until the next check, a menu command or a change made in the settings window."""
        def stamp():
            return [p.stat().st_mtime_ns if p.exists() else 0 for p in (CONFIG_FILE, TOKEN_FILE)]
        before, deadline = stamp(), time.monotonic() + seconds
        while time.monotonic() < deadline and not self.wake.wait(2) and stamp() == before:
            pass
        self.wake.clear()

    def _sync_once(self) -> None:
        self.cancel.clear()
        was_error = self.status == "error"
        self._set("syncing", "подключаюсь к Яндекс.Диску…")
        try:
            cfg = load_config()
            if todo := missing_setup(cfg):
                self._set("setup", todo)
                if not self.settings_shown:  # open the window once per start, not on every check
                    self.settings_shown = True
                    self.on_settings()
                return
            engine = SyncEngine(cfg)
            res = engine.run(progress=lambda s: self._set("syncing", s), cancel=self.cancel)
        except Cancelled:
            log.info("Синхронизация прервана")
            self._set("paused" if self.paused else "idle", "остановлено")
            return
        except AuthError as e:
            self._fail(f"{e}. Откройте настройки и войдите заново.", was_error)
            return
        except Exception as e:
            log.exception("Ошибка синхронизации")
            self._fail(str(e), was_error)
            return

        self.last_ok = datetime.now()
        self.last_new = res.downloaded
        if res.failed:
            self._fail(f"не скачано файлов: {res.failed}, подробности в журнале", was_error)
        else:
            self._set("idle", f"всё синхронизировано ({res.remote_total} файлов на Диске)")
        if res.downloaded:
            self._notify(f"Скачано новых файлов: {res.downloaded} "
                         f"({res.bytes_downloaded / 2**20:.0f} МБ)")

    def _fail(self, message: str, was_error: bool) -> None:
        log.error(message)
        self._set("error", message)
        if not was_error:
            self._notify(f"Ошибка синхронизации: {message}")

    # ── menu actions ────────────────────────────────────────────────────
    def on_sync_now(self) -> None:
        self.paused = False
        self.wake.set()

    def on_pause(self) -> None:
        self.paused = not self.paused
        if self.paused:
            self.cancel.set()
            if self.status != "syncing":
                self._set("paused", "синхронизация приостановлена")
            log.info("Пауза")
        else:
            log.info("Продолжить")
            self.wake.set()
        self.icon.update_menu()

    def on_history(self) -> None:
        subprocess.Popen([sys.executable, str(ROOT / "app.pyw"), "--history"])

    def on_settings(self) -> None:
        subprocess.Popen([sys.executable, str(ROOT / "app.pyw"), "--settings"])

    def on_open_folder(self) -> None:
        try:
            os.startfile(load_config().local_path)
        except Exception as e:
            self._notify(str(e))

    def on_autostart(self) -> None:
        set_autostart(not autostart_enabled())
        self.icon.update_menu()

    def on_quit(self) -> None:
        log.info("Выход")
        self.quit.set()
        self.cancel.set()
        self.wake.set()
        self.icon.stop()

    def run(self) -> None:
        def setup(icon):
            icon.visible = True
            threading.Thread(target=self._worker, name="sync", daemon=True).start()
        self.icon.run(setup=setup)


def main() -> None:
    setup_logging()
    # single instance
    ctypes.windll.kernel32.CreateMutexW(None, False, f"Local\\{APP_NAME}")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(None, "Синхронизация «Фотокамера → ПК» уже запущена (см. трей).",
                                         "Фотокамера → ПК", 0x40)
        return
    log.info("Запуск")
    try:
        TrayApp().run()
    except Exception:
        log.exception("Аварийное завершение")
        raise
