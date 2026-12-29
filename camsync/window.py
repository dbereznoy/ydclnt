"""History window: syncs on the left, files of the selected sync on the right.

Runs in its own process (app.pyw --history), so tkinter never shares a process with the tray icon.
"""

import ctypes
import json
import os
import queue
import subprocess
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path, PurePosixPath
from tkinter import ttk

from PIL import Image, ImageOps, ImageTk

from .config import STATE_FILE, load_config
from .engine import NAME_TIME, VIDEO_EXT
from .history import History
from .icons import make_icon

Image.MAX_IMAGE_PIXELS = None  # our own photos: 108 MP and larger shots are normal

TITLE = "Фотокамера → ПК: журнал"
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
GREY, RED, PHOTO_BG, VIDEO_BG = "#666666", "#b42318", "#dce6ef", "#dcebe4"


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        word = one
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = few
    else:
        word = many
    return f"{n} {word}"


def files_text(n: int) -> str:
    return plural(n, "файл", "файла", "файлов")


def size_text(size: int) -> str:
    if size >= 2**30:
        return f"{size / 2**30:.1f} ГБ".replace(".", ",")
    return f"{size / 2**20:.1f} МБ".replace(".", ",")


def duration_text(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} с"
    if seconds < 3600:
        return f"{seconds // 60} мин"
    return f"{seconds // 3600} ч {seconds % 3600 // 60} мин"


def merge_errors(records: list[dict]) -> list[dict]:
    """Newest first; the same error repeated on every check becomes one row with a count."""
    rows: list[dict] = []
    for rec in records:
        prev = rows[-1] if rows else None
        if prev and rec["error"] and rec["error"] == prev["error"] and not rec["files"] and not prev["files"]:
            prev.update(at=rec["at"], times=prev["times"] + 1)
        else:
            rows.append({**rec, "times": 1})
    return rows[::-1]


class HistoryWindow:
    def __init__(self, root: tk.Tk, state_file: Path = STATE_FILE):
        self.root, self.state_file = root, state_file
        self.history = History(state_file.with_name("history.jsonl"))
        self.scale = root.winfo_fpixels("1i") / 96
        self.rows: list[dict] = []
        self.done: dict = {}
        self.cells: list[dict] = []
        self.jobs: queue.LifoQueue = queue.LifoQueue()
        self.ready: queue.Queue = queue.Queue()
        self.generation = 0  # grows with each selected sync, so late thumbnails are dropped
        self.stamp = None
        self._build()
        threading.Thread(target=self._load_thumbs, daemon=True).start()
        self._watch()
        self._take_thumbs()

    def px(self, n: float) -> int:
        return round(n * self.scale)

    def _build(self) -> None:
        root, px = self.root, self.px
        root.title(TITLE)
        root.configure(bg="white")
        root.geometry(f"{px(940)}x{px(560)}")
        root.minsize(px(640), px(360))
        style = ttk.Style(root)
        style.configure("Treeview", font=("Segoe UI", 10), rowheight=px(30), borderwidth=0)
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])

        def label(parent, size=10, bold=False, fg="#1b1b1b", **kw):
            return tk.Label(parent, bg="white", fg=fg, anchor="w", justify="left",
                            font=("Segoe UI Semibold" if bold else "Segoe UI", size), **kw)

        foot = tk.Frame(root, bg="white")
        foot.pack(side="bottom", fill="x", padx=px(16), pady=px(10))
        self.foot_left, self.foot_right = label(foot, fg=GREY), label(foot)
        self.foot_left.pack(side="left")
        self.foot_right.pack(side="right")
        ttk.Separator(root).pack(side="bottom", fill="x", padx=px(16))

        left = tk.Frame(root, bg="white")
        left.pack(side="left", fill="y", padx=(px(16), px(8)), pady=px(14))
        label(left, 11, True, text="Синхронизации").pack(fill="x", pady=(0, px(6)))
        bar = ttk.Scrollbar(left)
        self.tree = ttk.Treeview(left, columns=("at", "what"), show="", selectmode="browse",
                                 yscrollcommand=bar.set)
        bar.configure(command=self.tree.yview)
        self.tree.column("at", width=px(110), stretch=False)
        self.tree.column("what", width=px(110), anchor="e", stretch=False)
        self.tree.tag_configure("error", foreground=RED)
        self.tree.pack(side="left", fill="y", expand=True)
        bar.pack(side="left", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._show())

        right = tk.Frame(root, bg="white")
        right.pack(side="left", fill="both", expand=True, padx=(px(8), px(16)), pady=px(14))
        head = tk.Frame(right, bg="white")
        head.pack(fill="x", pady=(0, px(12)))
        ttk.Button(head, text="Открыть папку", command=self._open_folder).pack(side="right")
        self.title = label(head, 12, True)
        self.title.pack(fill="x")
        self.sub = label(head, fg=GREY)
        self.sub.pack(fill="x")
        bar = ttk.Scrollbar(right)
        bar.pack(side="right", fill="y")

        def scrolled(first, last):
            bar.set(first, last)
            self._request_visible()

        self.canvas = tk.Canvas(right, bg="white", highlightthickness=0, yscrollcommand=scrolled)
        self.canvas.pack(side="left", fill="both", expand=True)
        bar.configure(command=self.canvas.yview)
        self.canvas.bind("<Configure>", lambda _e: self._draw())
        self.canvas.bind("<MouseWheel>", self._wheel)

    def _wheel(self, event) -> None:
        if self.canvas.yview() != (0.0, 1.0):
            self.canvas.yview_scroll(-event.delta // 40, "units")

    # ── data ────────────────────────────────────────────────────────────
    def _watch(self) -> None:
        """Reload when a sync changes the history or the state."""
        stamp = tuple(p.stat().st_mtime_ns if p.exists() else 0 for p in (self.history.path, self.state_file))
        if stamp != self.stamp:
            try:
                self._reload()
                self.stamp = stamp
            except (OSError, ValueError):
                pass  # the file is being replaced right now: retry on the next tick
        self.root.after(2000, self._watch)

    def _reload(self) -> None:
        data = json.loads(self.state_file.read_text(encoding="utf-8")) if self.state_file.exists() else {}
        self.done = data.get("done", {})
        records = self.history.load()
        last = data.get("last") or {}
        if last:
            when = datetime.fromisoformat(last["at"])
            self.foot_left["text"] = (f"На Диске {files_text(last['remote_total'])}, "
                                      f"проверено {when:%d.%m в %H:%M}")
        total, size = sum(len(r["files"]) for r in records), sum(r["bytes"] for r in records)
        self.foot_right["text"] = f"Всего скачано: {files_text(total)}, {size_text(size)}"

        rows = merge_errors(records)
        if rows == self.rows and self.tree.get_children():
            return
        chosen = self._selected()
        at_top = chosen is None or chosen is self.rows[0]
        self.rows = rows
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(rows):
            what = files_text(len(r["files"])) if r["files"] else "ошибка"
            if r["times"] > 1:
                what += f" ×{r['times']}"
            bad = r["error"] or r["failed"]
            self.tree.insert("", "end", str(i), tags=("error",) if bad else (),
                             values=(f"{datetime.fromisoformat(r['at']):%d.%m.%y %H:%M}", what))
        if not rows:
            self.title["text"] = "Синхронизаций с новыми файлами пока не было"
            return
        keep = 0 if at_top else next((i for i, r in enumerate(rows) if r["at"] == chosen["at"]), 0)
        self.tree.selection_set(str(keep))
        self.tree.see(str(keep))

    def _selected(self) -> dict | None:
        picked = self.tree.selection()
        return self.rows[int(picked[0])] if picked else None

    # ── files of one sync ───────────────────────────────────────────────
    def _show(self) -> None:
        rec = self._selected()
        if rec is None:
            return
        self.generation += 1
        when = datetime.fromisoformat(rec["at"])
        self.title["text"] = f"{when.day} {MONTHS[when.month - 1]} {when.year}, {when:%H:%M}"
        parts = []
        if rec["files"]:
            parts = [files_text(len(rec["files"])), size_text(rec["bytes"]), f"за {duration_text(rec['seconds'])}"]
        if rec["failed"]:
            parts.append(f"не скачано: {rec['failed']}")
        self.sub["text"] = ", ".join(parts) or "Файлы не скачаны"
        self.cells = []
        for key, name, size in rec["files"]:
            local = Path(self.done[key]["local"]) if key in self.done else None
            exists = local is not None and local.is_file()
            if size is None and exists:
                size = local.stat().st_size
            self.cells.append({"name": name, "size": size, "local": local if exists else None,
                               "video": PurePosixPath(name).suffix.lower() in VIDEO_EXT,
                               "image": None, "asked": False})
        self._draw()
        self.canvas.yview_moveto(0)

    def _draw(self) -> None:
        c, px = self.canvas, self.px
        c.delete("all")
        rec = self._selected()
        if rec is None:
            return
        width, y0 = max(c.winfo_width(), px(200)), 0
        if rec["error"]:
            item = c.create_text(0, 0, anchor="nw", width=width - px(10), fill=RED,
                                 font=("Segoe UI", 10), text=rec["error"])
            y0 = c.bbox(item)[3] + px(14)
        gap, self.th = px(12), px(112)
        cols = max(1, (width + gap) // (px(150) + gap))
        self.tw = (width - gap * (cols - 1)) // cols
        for i, cell in enumerate(self.cells):
            x, y = (i % cols) * (self.tw + gap), y0 + (i // cols) * (self.th + px(56))
            cell["pos"], tag = (x, y), f"cell{i}"
            c.create_rectangle(x, y, x + self.tw, y + self.th, width=0, tags=tag,
                               fill=VIDEO_BG if cell["video"] else PHOTO_BG)
            if cell["image"]:
                c.create_image(x + self.tw // 2, y + self.th // 2, image=cell["image"], tags=tag)
            else:
                note = ("▶" if cell["video"] else "") if cell["local"] else "нет на ПК"
                c.create_text(x + self.tw // 2, y + self.th // 2, text=note, tags=(tag, f"note{i}"), fill="#54708a",
                              font=("Segoe UI", 20 if note == "▶" else 9))
            m = NAME_TIME.match(cell["name"])
            c.create_text(x, y + self.th + px(4), anchor="nw", tags=tag, font=("Segoe UI", 10), fill="#1b1b1b",
                          text=f"{m[3]}.{m[2]} {m[4]}:{m[5]}:{m[6]}" if m else cell["name"])
            info = "видео" if cell["video"] else "фото"
            c.create_text(x, y + self.th + px(23), anchor="nw", tags=tag, font=("Segoe UI", 9), fill=GREY,
                          text=f"{info}, {size_text(cell['size'])}" if cell["size"] else info)
            if cell["local"]:
                c.tag_bind(tag, "<Double-Button-1>", lambda _e, p=cell["local"]: self._open(p))
                c.tag_bind(tag, "<Enter>", lambda _e: c.configure(cursor="hand2"))
                c.tag_bind(tag, "<Leave>", lambda _e: c.configure(cursor=""))
        rows = -(-len(self.cells) // cols)
        c.configure(scrollregion=(0, 0, width, max(y0 + rows * (self.th + px(56)), 1)))
        self._request_visible()

    # ── thumbnails: loaded in a thread, only for cells on screen ────────
    def _request_visible(self) -> None:
        top, bottom = self.canvas.canvasy(0), self.canvas.canvasy(self.canvas.winfo_height())
        for i, cell in enumerate(self.cells):
            if cell["asked"] or cell["video"] or not cell["local"] or "pos" not in cell:
                continue
            if cell["pos"][1] < bottom and cell["pos"][1] + self.th > top:
                cell["asked"] = True
                self.jobs.put((self.generation, i, cell["local"], (self.tw, self.th)))

    def _load_thumbs(self) -> None:
        while True:
            generation, i, path, box = self.jobs.get()
            if generation != self.generation:
                continue
            try:
                with Image.open(path) as im:
                    im.draft("RGB", (box[0] * 2, box[1] * 2))  # fast JPEG downscale
                    im = ImageOps.exif_transpose(im).convert("RGB")
                    im.thumbnail(box)
                self.ready.put((generation, i, im))
            except Exception:  # unreadable picture: the plain tile stays
                pass

    def _take_thumbs(self) -> None:
        while not self.ready.empty():
            generation, i, im = self.ready.get()
            if generation == self.generation:
                cell = self.cells[i]
                cell["image"] = ImageTk.PhotoImage(im)
                x, y = cell["pos"]
                self.canvas.create_image(x + self.tw // 2, y + self.th // 2, image=cell["image"], tags=f"cell{i}")
        self.root.after(60, self._take_thumbs)

    # ── actions ─────────────────────────────────────────────────────────
    def _open(self, path: Path) -> None:
        try:
            os.startfile(path)
        except OSError as e:
            self.sub["text"] = str(e)

    def _open_folder(self) -> None:
        """Explorer with the first file of this sync selected, or the photo folder."""
        path = next((c["local"] for c in self.cells if c["local"] and c["local"].exists()), None)
        if path:
            subprocess.Popen(f'explorer /select,"{path}"')
        else:
            self._open(Path(load_config().local_path))


def single_instance(mutex: str, title: str) -> bool:
    """False if this window is already open in another process; that one is brought to the front."""
    ctypes.windll.kernel32.CreateMutexW(None, False, mutex)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        user32 = ctypes.windll.user32
        user32.FindWindowW.restype = ctypes.c_void_p
        if hwnd := user32.FindWindowW(None, title):
            user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
            user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
        return False
    return True


def start_ui(window) -> None:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    root = tk.Tk()
    icon = ImageTk.PhotoImage(make_icon("idle"))
    root.iconphoto(True, icon)
    window(root)
    root.mainloop()


def main() -> None:
    if single_instance("Local\\YaDiskCameraSyncHistory", TITLE):
        start_ui(HistoryWindow)
