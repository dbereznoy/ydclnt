"""Tray icons drawn at runtime: one colour + glyph per status."""

from PIL import Image, ImageDraw

COLORS = {
    "idle": (46, 160, 67),      # green, check mark: all synced
    "syncing": (33, 118, 214),  # blue, down arrow: sync in progress
    "error": (207, 34, 46),     # red, "!": last sync failed
    "paused": (128, 128, 128),  # grey, pause bars
    "setup": (191, 135, 0),     # amber, "!": not configured yet
}


def make_icon(status: str, size: int = 64) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((1, 1, size - 2, size - 2), fill=COLORS[status] + (255,))
    w = (255, 255, 255, 255)
    if status == "idle":
        d.line([(17, 33), (28, 44), (47, 21)], fill=w, width=8, joint="curve")
    elif status == "syncing":
        d.rectangle((27, 12, 37, 32), fill=w)
        d.polygon([(15, 30), (49, 30), (32, 50)], fill=w)
    elif status in ("error", "setup"):
        d.rectangle((27, 11, 37, 38), fill=w)
        d.rectangle((27, 43, 37, 53), fill=w)
    else:
        d.rectangle((19, 16, 28, 48), fill=w)
        d.rectangle((36, 16, 45, 48), fill=w)
    return img
