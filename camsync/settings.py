"""Settings window: Yandex sign-in and everything in config.json. Own process: app.pyw --settings."""

import queue
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, ttk

from .auth import Login, save_token
from .config import TOKEN_FILE, load_config, load_token, save_config
from .window import GREY, RED, single_instance, start_ui
from .yadisk import YaDisk

TITLE = "Фотокамера → ПК: настройки"
GREEN = "#23803a"
REGISTER_URL = "https://oauth.yandex.ru/client/new/"
LAYOUTS = {"flat": "всё в одну папку, имена как на Диске",
           "year": "по годам и месяцам: 2026/2026-12/2026-12-25-[12-56-06].jpg"}
VIDEO_TIMES = {"local": "местное, как у фото", "utc": "UTC"}


class SettingsWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_config()
        self.login: Login | None = None
        self.results: queue.Queue = queue.Queue()
        self._build()
        self._take_results()
        self._check_account()

    def _build(self) -> None:
        root, cfg = self.root, self.cfg
        root.title(TITLE)
        root.resizable(False, False)
        px = lambda n: round(n * root.winfo_fpixels("1i") / 96)  # noqa: E731
        body = ttk.Frame(root, padding=px(16))
        body.pack(fill="both", expand=True)

        def section(title: str) -> ttk.Frame:
            frame = ttk.LabelFrame(body, text=title, padding=px(10))
            frame.pack(fill="x", pady=(0, px(12)))
            frame.columnconfigure(1, weight=1)
            return frame

        def row(frame, n, text, widget, extra=None):
            ttk.Label(frame, text=text).grid(row=n, column=0, sticky="w", padx=(0, px(12)), pady=px(4))
            widget.grid(row=n, column=1, sticky="we" if extra or isinstance(widget, ttk.Combobox) else "w", pady=px(4))
            if extra:
                extra.grid(row=n, column=2, padx=(px(8), 0), pady=px(4))

        f = section("Яндекс.Диск")
        self.client_id = tk.StringVar(value=cfg.client_id)
        self.code = tk.StringVar()
        row(f, 0, "ID приложения", ttk.Entry(f, textvariable=self.client_id, width=44),
            ttk.Button(f, text="Получить ID…", command=lambda: webbrowser.open(REGISTER_URL)))
        ttk.Label(f, foreground=GREY, text="ID уже вписан, менять его не нужно." if cfg.client_id else
                  "Как получить ID, описано в README, раздел «Доступ к Яндекс.Диску».").grid(
            row=1, column=1, columnspan=2, sticky="w")
        ttk.Button(f, text="Войти", command=self._start_login).grid(row=2, column=1, sticky="w", pady=px(4))
        self.code_entry = ttk.Entry(f, textvariable=self.code, width=20)
        row(f, 3, "Код со страницы Яндекса", self.code_entry,
            ttk.Button(f, text="Подтвердить", command=self._finish_login))
        self.code_entry.bind("<Return>", lambda _e: self._finish_login())
        self.account = ttk.Label(f, wraplength=px(560))
        self.account.grid(row=4, column=0, columnspan=3, sticky="w", pady=(px(4), 0))

        f = section("Папки")
        self.remote = tk.StringVar(value=cfg.remote_path.removeprefix("disk:"))
        self.local = tk.StringVar(value=cfg.local_path)
        row(f, 0, "Папка на Диске", ttk.Entry(f, textvariable=self.remote, width=44),
            ttk.Button(f, text="Проверить", command=self._check_account))
        row(f, 1, "Папка на компьютере", ttk.Entry(f, textvariable=self.local, width=44),
            ttk.Button(f, text="Выбрать…", command=self._browse))
        self.layout = tk.StringVar(value=LAYOUTS[cfg.layout])
        row(f, 2, "Раскладка", ttk.Combobox(f, textvariable=self.layout, state="readonly",
                                            values=list(LAYOUTS.values())))
        self.video_time = tk.StringVar(value=VIDEO_TIMES[cfg.video_time])
        row(f, 3, "Время в именах видео", ttk.Combobox(f, textvariable=self.video_time, state="readonly",
                                                       values=list(VIDEO_TIMES.values())))
        ttk.Label(f, foreground=GREY, text="Время видео важно только для раскладки по годам.").grid(
            row=4, column=1, columnspan=2, sticky="w")

        f = section("Синхронизация")
        self.numbers = {}
        for n, (key, text, low, high) in enumerate((
                ("interval_minutes", "Проверять каждые, минут", 1, 1440),
                ("parallel_downloads", "Файлов одновременно", 1, 10),
                ("min_free_gb", "Оставлять свободным, ГБ", 0, 10000))):
            var = tk.StringVar(value=f"{getattr(cfg, key):g}")
            self.numbers[key] = (var, text, low, high)
            row(f, n, text, ttk.Spinbox(f, textvariable=var, from_=low, to=high, width=8))
        self.dedupe = tk.BooleanVar(value=cfg.dedupe_existing)
        ttk.Checkbutton(f, variable=self.dedupe, text="Не скачивать то, что уже есть в папке под другим именем").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=px(4))

        foot = ttk.Frame(body)
        foot.pack(fill="x")
        ttk.Button(foot, text="Закрыть", command=root.destroy).pack(side="right")
        ttk.Button(foot, text="Сохранить", command=self._save).pack(side="right", padx=px(8))
        self.status = ttk.Label(foot, wraplength=px(420))
        self.status.pack(side="left")

    # ── network calls run in a thread, results come back through a queue ─
    def _in_thread(self, work, done) -> None:
        def run():
            try:
                result, error = work(), None
            except Exception as e:
                result, error = None, str(e)
            self.results.put((done, result, error))
        threading.Thread(target=run, daemon=True).start()

    def _take_results(self) -> None:
        while not self.results.empty():
            done, result, error = self.results.get()
            done(result, error)
        self.root.after(100, self._take_results)

    # ── account ─────────────────────────────────────────────────────────
    def _remote_path(self) -> str:
        return "disk:/" + self.remote.get().strip().removeprefix("disk:").strip("/")

    def _check_account(self) -> None:
        path, token_file = self._remote_path(), self.cfg.token_file
        if not Path(token_file).exists():
            self.account.configure(text="Вход не выполнен.", foreground=GREY)
            return
        self.account.configure(text="Проверяю доступ к Диску…", foreground=GREY)

        def done(total, error):
            if error:
                self.account.configure(text=error, foreground=RED)
            else:
                self.account.configure(text=f"Вход выполнен. В папке «{path[5:]}» объектов: {total}.", foreground=GREEN)
        self._in_thread(lambda: YaDisk(load_token(token_file)).count(path), done)

    def _start_login(self) -> None:
        try:
            self.login = Login(self.client_id.get())
        except Exception as e:
            self.account.configure(text=str(e), foreground=RED)
            return
        webbrowser.open(self.login.url)
        self.code.set("")
        self.code_entry.focus_set()
        self.account.configure(foreground=GREY, text="Войдите в Яндекс в браузере, разрешите доступ, "
                                                     "скопируйте код сюда и нажмите «Подтвердить».")

    def _finish_login(self) -> None:
        login, code = self.login, self.code.get()
        if login is None or not code.strip():
            self.account.configure(text="Сначала нажмите «Войти» и скопируйте код из браузера.", foreground=RED)
            return
        self.account.configure(text="Проверяю код…", foreground=GREY)

        def done(token, error):
            if error:
                self.account.configure(text=error, foreground=RED)
                return
            save_token(TOKEN_FILE, token)
            save_config({"client_id": login.client_id, "token_file": "data/token.json"})
            self.cfg = load_config()
            self.login = None
            self.code.set("")
            self.status.configure(text="")
            self._check_account()
        self._in_thread(lambda: login.finish(code), done)

    # ── form ────────────────────────────────────────────────────────────
    def _browse(self) -> None:
        if path := filedialog.askdirectory(parent=self.root, initialdir=self.local.get() or None):
            self.local.set(path)

    def _values(self) -> dict:
        """Checked form values; raises ValueError with a message for the user."""
        local = self.local.get().strip()
        if not local or not Path(local).is_absolute():
            raise ValueError("Выберите папку на компьютере.")
        values = {"client_id": self.client_id.get().strip(), "remote_path": self._remote_path(), "local_path": local,
                  "layout": next(k for k, v in LAYOUTS.items() if v == self.layout.get()),
                  "video_time": next(k for k, v in VIDEO_TIMES.items() if v == self.video_time.get()),
                  "dedupe_existing": self.dedupe.get()}
        for key, (var, text, low, high) in self.numbers.items():
            try:
                number = float(var.get().replace(",", "."))
                if key != "min_free_gb" and number != int(number):
                    raise ValueError
            except (ValueError, OverflowError):
                raise ValueError(f"«{text}»: введите число.") from None
            if not low <= number <= high:
                raise ValueError(f"«{text}»: от {low} до {high}.")
            values[key] = int(number) if number == int(number) else number
        return values

    def _save(self) -> None:
        try:
            values = self._values()
            Path(values["local_path"]).mkdir(parents=True, exist_ok=True)
            save_config(values)
        except (ValueError, OSError) as e:
            self.status.configure(text=str(e), foreground=RED)
            return
        self.cfg = load_config()
        signed_in = Path(self.cfg.token_file).exists()
        self.status.configure(text="Сохранено." if signed_in else "Сохранено. Осталось войти в Яндекс.",
                              foreground=GREEN if signed_in else RED)


def main() -> None:
    if single_instance("Local\\YaDiskCameraSyncSettings", TITLE):
        start_ui(SettingsWindow)
