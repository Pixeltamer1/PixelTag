"""PixelTag by Pixel Tamer: lossless copyright and anti-AI metadata tagging."""

from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog
from tkinter import font as tkfont

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageOps, ImageTk

import metadata_engine as engine
import provenance_engine as provenance

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _DropSupport = TkinterDnD.DnDWrapper
except ImportError:  # the app still works through its file pickers
    TkinterDnD = None

    class _DropSupport:
        pass


# --------------------------------------------------------------------------
# Look
# --------------------------------------------------------------------------

BG, CARD, FIELD, LINE = "#09090B", "#121215", "#0D0D10", "#26262A"
HOVER, LINE_STRONG = "#1B1B1F", "#3A3A41"
ACCENT, ACCENT_HOVER, ON_ACCENT = "#DFFF03", "#C9E600", "#0B0B0B"
TEXT, MUTED, DISABLED = "#F5F5F5", "#9CA3AF", "#5B5B63"
GREEN, AMBER, RED = "#22C55E", "#F59E0B", "#F87171"
# Badge colours: (text, background)
TONES = {"good": (GREEN, "#0E2417"), "warn": (AMBER, "#2A1E08"), "bad": (RED, "#2C1417"),
         "idle": (MUTED, "#1E1E23")}
FONT, MONO = "Segoe UI", "Consolas"

TAB_TAG, TAB_INSPECT = "Tag Images", "Inspect Metadata"
IMAGE_TYPES = [("Images", " ".join("*" + e for e in engine.SUPPORTED_EXTENSIONS)), ("All files", "*.*")]


def label(parent, text="", size=13, color=TEXT, weight="normal", **kw):
    return ctk.CTkLabel(parent, text=text, text_color=color, font=(FONT, size, weight), **kw)


def card(parent, **kw):
    return ctk.CTkFrame(parent, fg_color=CARD, corner_radius=12, border_width=1, border_color=LINE, **kw)


def clear_frame(parent):
    return ctk.CTkFrame(parent, fg_color="transparent")


def primary_button(parent, text, command, **kw):
    return ctk.CTkButton(parent, text=text, command=command, fg_color=ACCENT, hover_color=ACCENT_HOVER,
                         text_color=ON_ACCENT, corner_radius=8, height=40, font=(FONT, 14, "bold"), **kw)


def secondary_button(parent, text, command, height=34, **kw):
    return ctk.CTkButton(parent, text=text, command=command, fg_color=HOVER, hover_color=LINE,
                         text_color=TEXT, text_color_disabled=DISABLED, border_width=1, border_color=LINE,
                         corner_radius=8, height=height, font=(FONT, 13), **kw)


def quiet_button(parent, text, command, **kw):
    return ctk.CTkButton(parent, text=text, command=command, fg_color="transparent", hover_color=HOVER,
                         text_color=MUTED, text_color_disabled=DISABLED, corner_radius=6, height=26,
                         font=(FONT, 12), **kw)


def badge(parent, text="", tone="idle"):
    color, background = TONES[tone]
    return ctk.CTkLabel(parent, text=text, text_color=color, fg_color=background, corner_radius=6,
                        height=22, font=(FONT, 11, "bold"), padx=8)


def set_badge(widget, text, tone):
    color, background = TONES[tone]
    widget.configure(text=text, text_color=color, fg_color=background)


def switch(parent, variable, command=None):
    return ctk.CTkSwitch(parent, text="", variable=variable, onvalue=True, offvalue=False, command=command,
                         width=40, switch_width=38, switch_height=20, fg_color=LINE_STRONG,
                         progress_color=ACCENT, button_color=TEXT, button_hover_color="#FFFFFF")


def place(widget, **grid):
    """Grid a widget that will later be hidden and shown again with set_visible()."""
    widget.grid_options = grid
    widget.grid(**grid)


def set_visible(widget, visible):
    # Not grid_remove(): CustomTkinter brings those widgets back when display scaling changes.
    if visible and not widget.winfo_manager():
        widget.grid(**widget.grid_options)
    elif not visible and widget.winfo_manager():
        widget.grid_forget()


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit // 2 - 1] + "…" + text[-(limit // 2):]


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 ** 2:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024 ** 2:.1f} MB"


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def error_text(exc: Exception) -> str:
    if isinstance(exc, (engine.MetadataError, provenance.ProvenanceError)):
        return str(exc)
    if isinstance(exc, FileNotFoundError):
        return "The file or folder no longer exists."
    if isinstance(exc, PermissionError):
        return "Access denied. The file may be open elsewhere or the folder read-only."
    if isinstance(exc, OSError):
        return exc.strerror or str(exc)
    return f"Unexpected error: {exc}"


def rounded_box(width, height, radius, color) -> Image.Image:
    """An antialiased rounded rectangle, which a Tk canvas cannot draw itself."""
    image = Image.new("RGBA", (width * 4, height * 4))
    ImageDraw.Draw(image).rounded_rectangle((0, 0, width * 4 - 1, height * 4 - 1), radius * 4, fill=color)
    return image.resize((width, height), Image.LANCZOS)


def dashed_box(width, height, radius, color, stroke, dash, gap) -> Image.Image:
    """An antialiased dashed rounded outline."""
    s = 2
    image = Image.new("RGBA", (width * s, height * s))
    draw = ImageDraw.Draw(image)
    inset = stroke * s / 2 + 1
    left, top, right, bottom = inset, inset, width * s - inset, height * s - inset
    r, line = radius * s, max(1, round(stroke * s))
    pitch = (dash + gap) * s

    for start, end, fixed, horizontal in (
            (left + r, right - r, top, True), (left + r, right - r, bottom, True),
            (top + r, bottom - r, left, False), (top + r, bottom - r, right, False)):
        count = max(1, round((end - start) / pitch))
        step = (end - start) / count
        for i in range(count):
            a = start + step * i + gap * s / 2
            b = start + step * (i + 1) - gap * s / 2
            draw.line((a, fixed, b, fixed) if horizontal else (fixed, a, fixed, b), fill=color, width=line)
    for x, y, angle in ((left, top, 180), (right - 2 * r, top, 270),
                        (right - 2 * r, bottom - 2 * r, 0), (left, bottom - 2 * r, 90)):
        draw.arc((x - line / 2, y - line / 2, x + 2 * r + line / 2, y + 2 * r + line / 2),
                 angle + 12, angle + 78, fill=color, width=line)
    return image.resize((width, height), Image.LANCZOS)


def make_thumbnail(path: Path, size: int) -> Image.Image:
    """A square, centre-cropped, rounded thumbnail."""
    with Image.open(path) as image:
        image.draft("RGB", (size * 2, size * 2))
        image = ImageOps.exif_transpose(image)
        image.thumbnail((size * 4, size * 4))
        image = ImageOps.fit(image.convert("RGBA"), (size, size), Image.LANCZOS)
    canvas = Image.new("RGBA", (size, size), HOVER)
    canvas.alpha_composite(image)
    canvas.putalpha(rounded_box(size, size, max(4, size // 7), "white").getchannel("A"))
    return canvas


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def config_folder() -> Path:
    """Where settings and the signing key live: %APPDATA%\\PixelTag on Windows.

    The same folder serves the source version and the .exe, so both sign with one
    identity, and the private key is never inside the project folder.
    """
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home()) / "PixelTag"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "PixelTag"


CONFIG_FOLDER = config_folder()
SETTINGS_FILE = CONFIG_FOLDER / "settings.json"
DEFAULTS = {
    "creator": "",
    "copyright": "",
    "website": "",
    "ai_opt_out": True,
    "strip_camera": True,
    "sign": True,
    "include_subfolders": False,
    "output_folder": "",
}


def load_settings() -> dict:
    """Read settings.json; anything missing or malformed falls back to its default."""
    settings = dict(DEFAULTS)
    try:
        saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return settings
    if isinstance(saved, dict):
        for key, default in DEFAULTS.items():
            if type(saved.get(key)) is type(default):
                settings[key] = saved[key]
    return settings


def save_settings(settings: dict) -> bool:
    temp = SETTINGS_FILE.with_suffix(".tmp")
    try:
        CONFIG_FOLDER.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, SETTINGS_FILE)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# Image queue
# --------------------------------------------------------------------------

@dataclass(eq=False)
class Item:
    path: Path
    root: Path | None      # the folder it was found through; None if added directly
    size: int
    status: str = "queued"  # queued, working, saved, warning, error
    note: str = ""

    @property
    def key(self) -> str:
        return os.path.normcase(str(self.path))

    @property
    def format(self) -> str:
        return {".png": "PNG", ".webp": "WEBP"}.get(self.path.suffix.lower(), "JPG")


def scan(paths, recursive, exclude) -> tuple:
    """Turn dropped files and folders into queue items. Returns (items, skipped_paths)."""
    items, skipped = [], []

    def add(path, root):
        try:
            items.append(Item(path, root, path.stat().st_size))
        except OSError:
            skipped.append(path)

    for path in paths:
        if path.is_dir():
            for image in engine.collect_images(path, recursive, exclude=exclude):
                add(image, path)
        elif path.suffix.lower() in engine.SUPPORTED_EXTENSIONS and path.is_file():
            add(path, None)
        else:
            skipped.append(path)
    return items, skipped


class ThumbnailLoader:
    """Decodes thumbnails on one background thread, only for rows currently on screen."""

    def __init__(self, deliver):
        self._deliver = deliver
        self._wanted = []
        self._ready = threading.Condition()
        threading.Thread(target=self._run, daemon=True).start()

    def request(self, jobs):
        with self._ready:
            self._wanted = list(jobs)  # replaces older requests: scrolled-past rows are dropped
            self._ready.notify()

    def _run(self):
        while True:
            with self._ready:
                while not self._wanted:
                    self._ready.wait()
                path, size = self._wanted.pop(0)
            try:
                image = make_thumbnail(path, size)
            except Exception:  # unreadable image: the row keeps its placeholder
                image = None
            self._deliver(path, size, image)


class QueueView(tk.Canvas):
    """Drop zone and image list in one canvas.

    Only visible rows are drawn, so a queue of ten thousand images scrolls as
    smoothly as a queue of ten.
    """

    ROW, THUMB = 54, 38
    ICONS = {"saved": ("✓", GREEN), "warning": ("⚠", AMBER), "error": ("✕", RED), "working": ("●", ACCENT)}

    def __init__(self, master, scrollbar, on_browse, on_remove, post):
        super().__init__(master, bg=CARD, highlightthickness=0, borderwidth=0, width=100, height=100)
        self.items = []
        self.locked = False        # no removing while a batch runs
        self.can_drop = True
        self.busy_text = ""
        self._scrollbar, self._on_browse, self._on_remove = scrollbar, on_browse, on_remove
        self._offset = 0
        self._pointer = None       # (x, y) while the mouse is over the canvas
        self._dragging = False
        self._pending = None
        self._scale = 0
        self._images = {}          # drawn shapes, by description
        self._thumbs = OrderedDict()
        self._loader = ThumbnailLoader(lambda *result: post(self._thumb_ready, *result))
        scrollbar.configure(command=self._on_scrollbar)

        self.bind("<Configure>", lambda e: self.refresh())
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self.bind("<MouseWheel>", lambda e: self._scroll_by(-e.delta / 120))
        self.bind("<Button-4>", lambda e: self._scroll_by(-1))
        self.bind("<Button-5>", lambda e: self._scroll_by(1))

    # -- public ------------------------------------------------------------

    def set_items(self, items):
        self.items = items
        self.refresh()

    def set_dragging(self, dragging):
        if dragging != self._dragging:
            self._dragging = dragging
            self.refresh()

    def refresh(self):
        """Redraw soon; many calls in a row cost one redraw."""
        if self._pending is None:
            self._pending = self.after(10, self._draw)

    def reveal(self, index):
        row = self._px(self.ROW)
        if index * row < self._offset:
            self._offset = index * row
        elif (index + 1) * row > self._offset + self.winfo_height():
            self._offset = (index + 1) * row - self.winfo_height()
        self.refresh()

    # -- drawing -----------------------------------------------------------

    def _px(self, value) -> int:
        return max(1, round(value * (self._scale or 1)))

    def _shape(self, make, *args):
        key = (make.__name__,) + args
        if key not in self._images:
            if len(self._images) > 40:  # sizes from an earlier window layout
                self._images.clear()
            self._images[key] = ImageTk.PhotoImage(make(*args), master=self)
        return self._images[key]

    def _draw(self):
        self._pending = None
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        if scale != self._scale:
            self._scale = scale
            self._images.clear()
            self._thumbs.clear()
            self._fonts = {name: tkfont.Font(self, family=FONT, size=-self._px(size), weight=weight)
                           for name, size, weight in (("title", 16, "bold"), ("name", 13, "bold"),
                                                      ("small", 12, "normal"), ("tag", 10, "bold"),
                                                      ("icon", 15, "bold"))}
        width, height = self.winfo_width(), self.winfo_height()
        if width < 40 or height < 40:
            return
        self.delete("all")
        content = len(self.items) * self._px(self.ROW)
        self._offset = max(0, min(self._offset, content - height))
        set_visible(self._scrollbar, content > height)
        if content > height:
            self._scrollbar.set(self._offset / content, (self._offset + height) / content)

        if self.items:
            self._draw_rows(width, height)
        else:
            self._draw_empty(width, height)
        if self._dragging and self.items:
            self.create_image(0, 0, anchor="nw", image=self._shape(
                dashed_box, width, height, self._px(10), ACCENT, self._px(2), self._px(7), self._px(5)))
        self._update_cursor()

    def _draw_empty(self, width, height):
        active = self._dragging or self._pointer is not None
        color = ACCENT if active else LINE_STRONG
        self.create_image(0, 0, anchor="nw", image=self._shape(
            dashed_box, width, height, self._px(10), color, self._px(1.5), self._px(7), self._px(5)))
        x, y = width // 2, height // 2
        tile = self._px(52)
        self.create_image(x, y - self._px(48), image=self._shape(
            rounded_box, tile, tile, self._px(12), "#22260A" if active else HOVER))
        arm, top = self._px(9), y - self._px(48)
        for line in ((x - arm, top, x + arm + 1, top), (x, top - arm, x, top + arm + 1)):
            self.create_line(*line, fill=ACCENT, width=self._px(2))
        if self.busy_text:
            title, detail = self.busy_text, "This only takes a moment"
        elif self._dragging:
            title, detail = "Release to add", "PNG, JPG, JPEG, WEBP"
        elif self.can_drop:
            title, detail = "Drop images or a folder", "or click to browse. PNG, JPG, JPEG, WEBP"
        else:
            title, detail = "Click to choose images", "PNG, JPG, JPEG, WEBP"
        self.create_text(x, y + self._px(4), text=title, fill=TEXT, font=self._fonts["title"])
        self.create_text(x, y + self._px(28), text=detail, fill=MUTED, font=self._fonts["small"])

    def _draw_rows(self, width, height):
        px, row_height, thumb = self._px, self._px(self.ROW), self._px(self.THUMB)
        hovered = self._row_at(self._pointer)
        first = self._offset // row_height
        last = min(len(self.items), (self._offset + height) // row_height + 1)
        missing = []
        for index in range(first, last):
            item = self.items[index]
            top = index * row_height - self._offset
            middle = top + row_height // 2
            if index == hovered:
                self.create_image(0, top + px(2), anchor="nw", image=self._shape(
                    rounded_box, width, row_height - px(4), px(8), HOVER))

            picture = self._thumbs.get((item.path, thumb))
            if picture is None:
                if (item.path, thumb) not in self._thumbs:
                    missing.append((item.path, thumb))
                picture = self._shape(rounded_box, thumb, thumb, max(4, thumb // 7), LINE)
            else:
                self._thumbs.move_to_end((item.path, thumb))
            self.create_image(px(8), middle, anchor="w", image=picture)

            # Right side: format badge, then remove button (hover) or status icon.
            icon_x = width - px(20)
            if index == hovered and not self.locked:
                over = self._pointer[0] > width - px(38)
                self.create_text(icon_x, middle, text="✕", fill=TEXT if over else MUTED,
                                 font=self._fonts["small"])
            elif item.status in self.ICONS:
                icon, color = self.ICONS[item.status]
                self.create_text(icon_x, middle, text=icon, fill=color, font=self._fonts["icon"])
            tag_width, tag_height = px(44), px(20)
            tag_x = width - px(40) - tag_width
            self.create_image(tag_x, middle, anchor="w", image=self._shape(
                rounded_box, tag_width, tag_height, px(5), TONES["idle"][1]))
            self.create_text(tag_x + tag_width // 2, middle, text=item.format, fill=MUTED,
                             font=self._fonts["tag"])

            text_x = px(8) + thumb + px(12)
            room = tag_x - text_x - px(10)
            self.create_text(text_x, middle - px(9), anchor="w", fill=TEXT, font=self._fonts["name"],
                             text=self._fit(item.path.name, "name", room))
            note_color = {"error": RED, "warning": AMBER}.get(item.status, MUTED)
            self.create_text(text_x, middle + px(10), anchor="w", fill=note_color, font=self._fonts["small"],
                             text=self._fit(item.note or format_size(item.size), "small", room))
        self._loader.request(missing)

    def _fit(self, text, font, room) -> str:
        measure = self._fonts[font].measure
        if measure(text) <= room:
            return text
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if measure(text[:middle] + "…") <= room:
                low = middle
            else:
                high = middle - 1
        return text[:low].rstrip() + "…"

    def _thumb_ready(self, path, size, image):
        self._thumbs[(path, size)] = ImageTk.PhotoImage(image, master=self) if image else None
        while len(self._thumbs) > 300:
            self._thumbs.popitem(last=False)
        self.refresh()

    # -- mouse -------------------------------------------------------------

    def _row_at(self, pointer):
        if pointer is None:
            return None
        index = (pointer[1] + self._offset) // self._px(self.ROW)
        return index if 0 <= index < len(self.items) else None

    def _over_remove(self) -> bool:
        return (not self.locked and self._row_at(self._pointer) is not None
                and self._pointer[0] > self.winfo_width() - self._px(38))

    def _update_cursor(self):
        clickable = not self.items or self._over_remove()
        self.configure(cursor="hand2" if clickable and not self.locked else "")

    def _on_motion(self, event):
        self._pointer = (event.x, event.y)
        self.refresh()

    def _on_leave(self, _event):
        self._pointer = None
        self.refresh()

    def _on_click(self, event):
        self._pointer = (event.x, event.y)
        if not self.items:
            self._on_browse()
        elif self._over_remove():
            self._on_remove(self.items[self._row_at(self._pointer)])

    def _scroll_by(self, notches):
        self._offset += round(notches * self._px(self.ROW))
        self.refresh()

    def _on_scrollbar(self, action, value, *_):
        if action == "moveto":
            self._offset = round(float(value) * len(self.items) * self._px(self.ROW))
            self.refresh()
        else:
            self._scroll_by(float(value))


# --------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------

class App(ctk.CTk, _DropSupport):
    def __init__(self):
        super().__init__(fg_color=BG)
        self.title("PixelTag by Pixel Tamer")
        scale = ctk.ScalingTracker.get_window_scaling(self)
        height = max(640, min(820, int(self.winfo_screenheight() / scale) - 90))
        self.geometry(f"1100x{height}")
        self.minsize(940, min(740, height))

        self._events = queue.Queue()  # (callback, args) from worker threads
        self._cancel = threading.Event()
        self._worker = None
        self._batch_progress = None   # (done, total) waiting to be drawn
        self._folders = []            # folders added to the queue, rescanned when options change
        self._scans = 0
        self._last_output = None
        self._inspect_id = 0
        self._save_timer = None

        saved = load_settings()
        self._creator = ctk.StringVar(value=saved["creator"])
        self._website = ctk.StringVar(value=saved["website"])
        self._ai = ctk.BooleanVar(value=saved["ai_opt_out"])
        self._strip = ctk.BooleanVar(value=saved["strip_camera"])
        self._sign_preference = saved["sign"]  # kept even while cryptography is missing
        self._sign = ctk.BooleanVar(value=saved["sign"] and provenance.AVAILABLE)
        self._recursive = ctk.BooleanVar(value=saved["include_subfolders"])
        self._output_folder = Path(saved["output_folder"]) if saved["output_folder"] else None

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self._build_header()
        self._tag_page = self._build_tag_page(saved["copyright"])
        self._inspect_page = self._build_inspect_page()
        if height < 760:
            self._toggle_log()  # small screen: start with the log folded away
        self._show_output()
        self._show_tab(TAB_TAG)

        for variable in (self._creator, self._website, self._ai, self._strip, self._sign, self._recursive):
            variable.trace_add("write", self._settings_changed)
        self._copyright.edit_modified(False)
        self._copyright.bind("<<Modified>>", self._copyright_changed)

        self._queue.can_drop = self._enable_drop()
        if not self._queue.can_drop:
            self._inspect_name.configure(text="Choose an image to inspect")
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(300, self._style_window)  # after CustomTkinter has applied its own icon
        self.after(40, self._drain_events)

    # -- header ------------------------------------------------------------

    def _build_header(self):
        bar = clear_frame(self)
        bar.grid(row=0, column=0, sticky="ew", padx=20, pady=(14, 12))
        bar.grid_columnconfigure(3, weight=1)
        label(bar, "PixelTag", 22, ACCENT, "bold").grid(row=0, column=0)
        label(bar, "by Pixel Tamer", 13, MUTED).grid(row=0, column=1, padx=(8, 14), pady=(5, 0))
        ctk.CTkLabel(bar, text="Lossless  •  Local  •  CPU", text_color=MUTED, fg_color=CARD, corner_radius=12,
                     height=24, font=(FONT, 11), padx=12).grid(row=0, column=2, pady=(4, 0))
        tabs = ctk.CTkFrame(bar, fg_color=CARD, corner_radius=10, border_width=1, border_color=LINE)
        tabs.grid(row=0, column=4, sticky="e")
        self._tab_buttons = {}
        for column, name in enumerate((TAB_TAG, TAB_INSPECT)):
            button = ctk.CTkButton(tabs, text=name, width=136, height=30, corner_radius=7,
                                   font=(FONT, 13, "bold"), command=lambda n=name: self._show_tab(n))
            button.grid(row=0, column=column, padx=(4, 0) if column == 0 else 4, pady=4)
            self._tab_buttons[name] = button

    def _show_tab(self, name):
        self._tab = name
        for tab, page in ((TAB_TAG, self._tag_page), (TAB_INSPECT, self._inspect_page)):
            if tab == name:
                page.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 12))
                self._tab_buttons[tab].configure(fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color=ON_ACCENT)
            else:
                page.grid_forget()
                self._tab_buttons[tab].configure(fg_color="transparent", hover_color=HOVER, text_color=MUTED)

    # -- tag page ----------------------------------------------------------

    def _build_tag_page(self, copyright_text):
        page = clear_frame(self)
        page.grid_columnconfigure((0, 1), weight=1, uniform="half")
        page.grid_rowconfigure(0, weight=4, minsize=482)
        page.grid_rowconfigure(2, weight=1)
        self._build_queue_panel(page).grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self._build_controls(page, copyright_text).grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        self._build_action_bar(page).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self._build_log(page).grid(row=2, column=0, columnspan=2, sticky="nsew", pady=(12, 0))
        self._page_rows = page
        return page

    def _build_queue_panel(self, page):
        panel = card(page)
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(1, weight=1)

        head = clear_frame(panel)
        head.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 8))
        head.grid_columnconfigure(2, weight=1)
        label(head, "Image queue", 14, TEXT, "bold").grid(row=0, column=0)
        self._queue_count = badge(head, "0 images")
        self._queue_count.grid(row=0, column=1, padx=10)
        self._clear = quiet_button(head, "Clear", self._clear_queue, width=56, state="disabled")
        self._clear.grid(row=0, column=3)

        body = clear_frame(panel)
        body.grid(row=1, column=0, sticky="nsew", padx=16)
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)
        scrollbar = ctk.CTkScrollbar(body, width=12, fg_color="transparent", button_color=LINE_STRONG,
                                     button_hover_color=DISABLED)
        place(scrollbar, row=0, column=1, sticky="ns", padx=(4, 0))
        set_visible(scrollbar, False)
        self._queue = QueueView(body, scrollbar, self._pick_images, self._remove_item, self._post)
        self._queue.grid(row=0, column=0, sticky="nsew")

        foot = clear_frame(panel)
        foot.grid(row=2, column=0, sticky="ew", padx=16, pady=(10, 14))
        foot.grid_columnconfigure(2, weight=1)
        self._add_images = secondary_button(foot, "Add images", self._pick_images, width=104)
        self._add_images.grid(row=0, column=0)
        self._add_folder = secondary_button(foot, "Add folder", self._pick_folder, width=104)
        self._add_folder.grid(row=0, column=1, padx=8)
        text = label(foot, "Include subfolders", 13, MUTED)
        text.grid(row=0, column=3, padx=(0, 10))
        self._recursive_switch = switch(foot, self._recursive, self._rescan_folders)
        self._recursive_switch.grid(row=0, column=4)
        text.bind("<Button-1>", lambda e: self._recursive_switch.toggle())
        return panel

    def _build_controls(self, page, copyright_text):
        column = clear_frame(page)
        column.grid_columnconfigure(0, weight=1)
        column.grid_rowconfigure(0, weight=1)

        # Creator & Copyright
        box = card(column)
        box.grid(row=0, column=0, sticky="nsew")
        box.grid_columnconfigure((0, 1), weight=1, uniform="field")
        box.grid_rowconfigure(4, weight=1)
        label(box, "Creator & Copyright", 14, TEXT, "bold").grid(
            row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(10, 0))
        style = dict(fg_color=FIELD, border_color=LINE, border_width=1, text_color=TEXT, corner_radius=8,
                     font=(FONT, 13))
        for index, (title, variable) in enumerate((("Creator name", self._creator),
                                                   ("Website / handle", self._website))):
            padx = (16, 5) if index == 0 else (5, 16)
            label(box, title, 12, MUTED).grid(row=1, column=index, sticky="w", padx=padx)
            field = ctk.CTkEntry(box, height=36, textvariable=variable, **style)
            field.grid(row=2, column=index, sticky="ew", padx=padx)
            self._highlight_focus(field)
        label(box, "Copyright notice", 12, MUTED).grid(row=3, column=0, columnspan=2, sticky="w",
                                                       padx=16, pady=(2, 0))
        self._copyright = ctk.CTkTextbox(box, height=60, wrap="word", activate_scrollbars=False, **style)
        self._copyright.grid(row=4, column=0, columnspan=2, sticky="nsew", padx=16, pady=(0, 12))
        self._copyright.insert("1.0", copyright_text)
        self._highlight_focus(self._copyright)

        # Protection Rules
        box = card(column)
        box.grid(row=1, column=0, sticky="ew", pady=12)
        box.grid_columnconfigure(0, weight=1)
        label(box, "Protection Rules", 14, TEXT, "bold").grid(row=0, column=0, sticky="w", padx=16, pady=(12, 0))
        rules = (("Anti-AI Opt-Out Flags", "noai, noimageai and DataMining prohibited", self._ai),
                 ("Strip GPS / Camera EXIF", "Removes location, camera and lens details", self._strip),
                 ("Cryptographic Signature (Ed25519)",
                  "Signs with your key, reveals later edits" if provenance.AVAILABLE
                  else "Needs the cryptography package", self._sign))
        for index, (title, detail, variable) in enumerate(rules):
            pady = (6, 12 if index == len(rules) - 1 else 0)
            text = clear_frame(box)
            text.grid(row=index + 1, column=0, sticky="w", padx=16, pady=pady)
            control = switch(box, variable)
            control.grid(row=index + 1, column=2, padx=16, pady=pady)
            for line in (label(text, title, 13, height=20), label(text, detail, 12, MUTED, height=18)):
                line.pack(anchor="w")
                line.bind("<Button-1>", lambda e, c=control: c.toggle())
        state = "normal" if provenance.AVAILABLE else "disabled"
        control.configure(state=state)
        quiet_button(box, "Export Public Key", self._export_key, width=112, state=state).grid(
            row=len(rules), column=1, pady=pady)

        # Output Destination
        box = card(column)
        box.grid(row=2, column=0, sticky="ew")
        box.grid_columnconfigure(0, weight=1)
        label(box, "Output Destination", 14, TEXT, "bold").grid(row=0, column=0, sticky="w", padx=16, pady=(12, 0))
        self._output_label = label(box, "", 12, MUTED, height=18, anchor="w")
        self._output_label.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 14))
        buttons = clear_frame(box)
        buttons.grid(row=0, column=1, rowspan=2, padx=16)
        self._output_reset = quiet_button(buttons, "Reset", lambda: self._set_output(None), width=52)
        place(self._output_reset, row=0, column=0, padx=(0, 6))
        self._output_change = secondary_button(buttons, "Change", self._pick_output, width=80)
        self._output_change.grid(row=0, column=1)
        return column

    @staticmethod
    def _highlight_focus(widget):
        widget.bind("<FocusIn>", lambda e: widget.configure(border_color=ACCENT), add="+")
        widget.bind("<FocusOut>", lambda e: widget.configure(border_color=LINE), add="+")

    def _build_action_bar(self, page):
        bar = card(page)
        bar.grid_columnconfigure(0, weight=1)
        self._status = label(bar, "Add images or a folder to start.", 13, MUTED, anchor="w", height=20)
        self._status.grid(row=0, column=0, sticky="ew", padx=(16, 8), pady=(12, 0))
        self._counter = label(bar, "0 / 0", 13, MUTED, "bold", height=20)
        self._counter.grid(row=0, column=1, sticky="e", pady=(12, 0))
        self._progress = ctk.CTkProgressBar(bar, height=5, corner_radius=3, fg_color=LINE)
        self._progress.grid(row=1, column=0, columnspan=2, sticky="ew", padx=(16, 0), pady=(6, 14))
        self._set_progress(0, 0)
        self._open = secondary_button(bar, "Open Output Folder", self._open_output, height=40, width=150)
        self._open.grid(row=0, column=2, rowspan=2, padx=(16, 8))
        self._protect = primary_button(bar, "Protect & Save", self._start_or_cancel, width=160)
        self._protect.grid(row=0, column=3, rowspan=2, padx=(0, 14))
        return bar

    def _build_log(self, page):
        box = card(page)
        box.grid_columnconfigure(3, weight=1)
        box.grid_rowconfigure(1, weight=1)
        self._log_toggle = ctk.CTkButton(box, text="▾  Activity log", command=self._toggle_log, width=110, height=26,
                                         fg_color="transparent", hover_color=HOVER, text_color=TEXT,
                                         corner_radius=6, font=(FONT, 13, "bold"), anchor="w")
        self._log_toggle.grid(row=0, column=0, padx=(10, 6), pady=7)
        self._log_badges = {}
        for column, tone in ((1, "good"), (2, "warn"), (3, "bad")):
            mark = badge(box, "", tone)
            place(mark, row=0, column=column, padx=(0, 6), sticky="w")
            set_visible(mark, False)
            self._log_badges[tone] = mark
        self._log = ctk.CTkTextbox(box, height=84, fg_color="transparent", text_color=TEXT, font=(FONT, 12),
                                   wrap="word", state="disabled", scrollbar_button_color=LINE_STRONG,
                                   scrollbar_button_hover_color=DISABLED)
        place(self._log, row=1, column=0, columnspan=4, sticky="nsew", padx=10, pady=(0, 8))
        for tag, color in (("good", GREEN), ("warn", AMBER), ("bad", RED), ("muted", MUTED)):
            self._log.tag_config(tag, foreground=color)
        self._log_open = True
        self._log_line("muted", "", "Results for each image appear here.")
        return box

    def _toggle_log(self):
        self._log_open = not self._log_open
        self._log_toggle.configure(text=("▾" if self._log_open else "▸") + "  Activity log")
        self._page_rows.grid_rowconfigure(2, weight=1 if self._log_open else 0)
        set_visible(self._log, self._log_open)

    def _log_line(self, tone, name, detail=""):
        icon = {"good": "✓", "warn": "⚠", "bad": "✕"}.get(tone)
        self._log.configure(state="normal")
        if self._log.index("end-1c") != "1.0":
            self._log.insert("end", "\n")
        if icon:
            self._log.insert("end", f"{icon}  ", tone)
        if name:
            self._log.insert("end", name)
        if detail:
            self._log.insert("end", ("   " if name else "") + detail, "muted")
        self._log.configure(state="disabled")
        if not self._worker:
            self._log.see("end")

    def _clear_log(self):
        self._log.configure(state="normal")
        self._log.delete("1.0", "end")
        self._log.configure(state="disabled")
        self._tally = {"good": 0, "warn": 0, "bad": 0}
        for mark in self._log_badges.values():
            set_visible(mark, False)

    # -- inspect page ------------------------------------------------------

    def _build_inspect_page(self):
        page = clear_frame(self)
        page.grid_columnconfigure((0, 1), weight=1, uniform="half")
        page.grid_rowconfigure(5, weight=1)

        # File
        top = self._inspect_top = card(page)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        top.grid_columnconfigure(1, weight=1)
        blank = rounded_box(112, 112, 16, HOVER)
        ImageDraw.Draw(blank).line((38, 56, 74, 56), fill=ACCENT, width=4)
        ImageDraw.Draw(blank).line((56, 38, 56, 74), fill=ACCENT, width=4)
        self._inspect_blank = ctk.CTkImage(blank, size=(56, 56))
        self._inspect_thumb = ctk.CTkLabel(top, text="", image=self._inspect_blank)
        self._inspect_thumb.grid(row=0, column=0, rowspan=2, padx=14, pady=14)
        self._inspect_name = label(top, "Drop an image to inspect", 16, TEXT, "bold", anchor="w")
        self._inspect_name.grid(row=0, column=1, sticky="sew", pady=(12, 0))
        self._inspect_detail = label(top, "See what an automated reader finds inside the file.", 12, MUTED, anchor="w")
        self._inspect_detail.grid(row=1, column=1, sticky="new", pady=(0, 12))
        self._verdict = badge(top)
        place(self._verdict, row=0, column=2, rowspan=2, padx=12)
        set_visible(self._verdict, False)
        primary_button(top, "Choose image", self._pick_inspect, width=130).grid(
            row=0, column=3, rowspan=2, padx=(0, 14))

        # Identity & Rights
        box = card(page)
        box.grid(row=1, column=0, sticky="nsew", padx=(0, 6), pady=12)
        box.grid_columnconfigure(0, weight=1)
        label(box, "Identity & Rights", 14, TEXT, "bold").grid(row=0, column=0, sticky="w", padx=16, pady=(12, 0))
        self._identity = {}
        for index, name in enumerate(("Author", "Copyright", "Website")):
            label(box, name, 12, MUTED, height=18).grid(row=index * 2 + 1, column=0, sticky="w", padx=16, pady=(8, 0))
            value = label(box, "—", 13, MUTED, anchor="w", justify="left", height=20)
            value.grid(row=index * 2 + 2, column=0, sticky="ew", padx=16, pady=(0, 14 if index == 2 else 0))
            self._identity[name] = value
        box.bind("<Configure>", self._wrap_identity)

        # AI Protection Status
        box = card(page)
        box.grid(row=1, column=1, sticky="nsew", padx=(6, 0), pady=12)
        box.grid_columnconfigure(0, weight=1)
        label(box, "AI Protection Status", 14, TEXT, "bold").grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        self._signals = {}
        for index, name in enumerate(("noai", "noimageai", "plus:DataMining", "AI-Training")):
            text = clear_frame(box)
            text.grid(row=index + 1, column=0, sticky="w", padx=16, pady=(5, 12 if index == 3 else 0))
            label(text, name, 13, height=20).pack(anchor="w")
            detail = label(text, "—", 12, MUTED, height=16)
            detail.pack(anchor="w")
            mark = badge(box, "—")
            mark.grid(row=index + 1, column=1, sticky="e", padx=16, pady=(5, 12 if index == 3 else 0))
            self._signals[name] = (detail, mark)

        # Provenance & Integrity
        box = card(page)
        box.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        box.grid_columnconfigure(0, weight=1)
        label(box, "Provenance & Integrity", 14, TEXT, "bold", height=20).grid(
            row=0, column=0, sticky="w", padx=16, pady=(11, 0))
        self._proof_detail = label(box, "—", 12, MUTED, height=18, anchor="w")
        self._proof_detail.grid(row=1, column=0, sticky="ew", padx=16, pady=(2, 11))
        self._proof = {}
        for column, name in enumerate(("Signed (UTC)", "Key fingerprint", "Pixel SHA-256"), 1):
            title = label(box, name, 12, MUTED, height=18)
            title.grid(row=0, column=column, sticky="w", padx=(0, 22), pady=(11, 0))
            if name == "Key fingerprint":
                self._proof_key_title = title
            value = label(box, "—", 12, MUTED, height=18, anchor="w")
            value.grid(row=1, column=column, sticky="w", padx=(0, 22), pady=(2, 11))
            self._proof[name] = value
        self._proof_badge = badge(box, "—")
        self._proof_badge.grid(row=0, column=4, rowspan=2, padx=(0, 16))

        # Technical Summary
        box = card(page)
        box.grid(row=3, column=0, columnspan=2, sticky="ew")
        label(box, "Technical Summary", 14, TEXT, "bold").grid(
            row=0, column=0, columnspan=5, sticky="w", padx=16, pady=(12, 0))
        box.grid_columnconfigure(4, weight=1)
        self._technical = {}
        for column, name in enumerate(("Format", "Resolution", "File size", "GPS location", "Headers found")):
            padx = (16, 28)
            label(box, name, 12, MUTED, height=18).grid(row=1, column=column, sticky="w", padx=padx, pady=(6, 0))
            value = label(box, "—", 13, MUTED, height=20, anchor="w")
            value.grid(row=2, column=column, sticky="w", padx=padx, pady=(0, 14))
            self._technical[name] = value

        # Raw metadata
        bar = clear_frame(page)
        bar.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(12, 8))
        bar.grid_columnconfigure(2, weight=1)
        self._show_raw = ctk.BooleanVar(value=False)
        control = switch(bar, self._show_raw, self._toggle_raw)
        control.grid(row=0, column=0, padx=(4, 8))
        text = label(bar, "Raw metadata", 13)
        text.grid(row=0, column=1)
        text.bind("<Button-1>", lambda e: control.toggle())
        self._copy = secondary_button(bar, "Copy Report", self._copy_report, width=116, state="disabled")
        self._copy.grid(row=0, column=3)
        self._raw = ctk.CTkTextbox(page, height=60, fg_color=CARD, border_color=LINE, border_width=1,
                                   corner_radius=12, text_color=TEXT, font=(MONO, 12), wrap="word",
                                   state="disabled", scrollbar_button_color=LINE_STRONG,
                                   scrollbar_button_hover_color=DISABLED)
        self._report_text = ""
        return page

    def _wrap_identity(self, event):
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        for value in self._identity.values():
            value.configure(wraplength=max(120, int(event.width / scale) - 36))

    def _toggle_raw(self):
        if self._show_raw.get():
            self._raw.grid(row=5, column=0, columnspan=2, sticky="nsew")
        else:
            self._raw.grid_forget()

    # -- window and background plumbing ------------------------------------

    def _style_window(self):
        icon = Image.new("RGBA", (64, 64))
        draw = ImageDraw.Draw(icon)
        draw.rounded_rectangle((4, 4, 59, 59), 14, fill=ACCENT)
        draw.rectangle((18, 18, 31, 31), fill=ON_ACCENT)
        draw.rectangle((32, 32, 45, 45), fill=ON_ACCENT)
        if sys.platform != "win32":
            self._icon = ImageTk.PhotoImage(icon, master=self)
            self.iconphoto(True, self._icon)
        else:
            # Only a real .ico file replaces the icon CustomTkinter sets on Windows.
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                path = os.path.join(folder, "icon.ico")
                icon.save(path, sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
                try:
                    self.iconbitmap(path)
                except tk.TclError:
                    pass
            try:  # Windows 11: match the title bar to the app (COLORREF is 0x00BBGGRR)
                color = ctypes.c_int(0x0B0909)
                window = ctypes.windll.user32.GetParent(self.winfo_id())
                ctypes.windll.dwmapi.DwmSetWindowAttribute(window, 35, ctypes.byref(color), 4)
            except (AttributeError, OSError):
                pass

    def _post(self, callback, *args):
        """Queue a call for the UI thread. The only way worker threads reach the UI."""
        self._events.put((callback, args))

    def _in_background(self, work, done):
        """Run work() in a thread, then done(result, error) on the UI thread."""
        def run():
            try:
                result, error = work(), None
            except Exception as exc:
                result, error = None, exc
            self._post(done, result, error)
        threading.Thread(target=run, daemon=True).start()

    def _drain_events(self):
        """Run queued calls for at most a few milliseconds, then let the window breathe."""
        deadline = time.perf_counter() + 0.015
        try:
            while time.perf_counter() < deadline:
                callback, args = self._events.get_nowait()
                callback(*args)
        except queue.Empty:
            pass
        finally:
            self._show_batch_progress()
            self.after(15, self._drain_events)

    def _close(self):
        self._cancel.set()
        if self._worker:
            self._worker.join(timeout=5)  # let the file being written finish
        self._save_now()
        self.destroy()

    # -- settings ----------------------------------------------------------

    def _copyright_changed(self, _event):
        if self._copyright.edit_modified():
            self._copyright.edit_modified(False)
            self._settings_changed()

    def _settings_changed(self, *_):
        if self._save_timer:
            self.after_cancel(self._save_timer)
        self._save_timer = self.after(600, self._save_now)

    def _save_now(self):
        self._save_timer = None
        saved = save_settings({
            "creator": self._creator.get(),
            "copyright": self._copyright.get("1.0", "end").strip(),
            "website": self._website.get(),
            "ai_opt_out": self._ai.get(),
            "strip_camera": self._strip.get(),
            "sign": self._sign.get() if provenance.AVAILABLE else self._sign_preference,
            "include_subfolders": self._recursive.get(),
            "output_folder": str(self._output_folder or ""),
        })
        if not saved and not self._worker:
            self._say(f"Settings could not be saved to {shorten(str(CONFIG_FOLDER), 50)}", AMBER)

    # -- drag and drop -----------------------------------------------------

    def _enable_drop(self) -> bool:
        if TkinterDnD is None:
            return False
        try:
            self.TkdndVersion = TkinterDnD._require(self)
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<DropEnter>>", self._on_drag_enter)
            self.dnd_bind("<<DropLeave>>", self._on_drag_leave)
            self.dnd_bind("<<Drop>>", self._on_drop)
            return True
        except Exception:  # native drop library missing for this system
            return False

    def _set_dragging(self, dragging):
        self._queue.set_dragging(dragging and self._tab == TAB_TAG and not self._worker)
        self._inspect_top.configure(border_color=ACCENT if dragging else LINE)

    def _on_drag_enter(self, event):
        self._set_dragging(True)
        return event.action

    def _on_drag_leave(self, event):
        self._set_dragging(False)
        return event.action

    def _on_drop(self, event):
        self._set_dragging(False)
        paths = [Path(p) for p in self.tk.splitlist(event.data)]
        if paths and self._tab == TAB_INSPECT:
            self._inspect(paths[0])
        elif paths:
            self._add(paths)
        return event.action

    # -- queue -------------------------------------------------------------

    def _pick_images(self):
        if self._worker:
            return
        chosen = filedialog.askopenfilenames(parent=self, title="Add images", filetypes=IMAGE_TYPES)
        if chosen:
            self._add([Path(p) for p in chosen])

    def _pick_folder(self):
        chosen = filedialog.askdirectory(parent=self, title="Add a folder of images")
        if chosen:
            self._add([Path(chosen)])

    def _add(self, paths):
        if self._worker:
            self._say("Wait for the current batch to finish before adding images.", AMBER)
            return
        self._folders += [p for p in paths if p not in self._folders and p.is_dir()]
        self._scan(paths, keep=lambda item: True)

    def _rescan_folders(self):
        """Re-read added folders after the subfolder switch or output folder changed."""
        if self._folders and not self._worker:
            self._scan(list(self._folders), keep=lambda item: item.root is None)

    def _scan(self, paths, keep):
        recursive, exclude = self._recursive.get(), self._output_folder
        self._scans += 1
        self._queue.busy_text = "Reading images…"
        self._queue.refresh()
        self._sync_queue()

        def done(result, error):
            self._scans -= 1
            if not self._scans:
                self._queue.busy_text = ""
            if error:
                self._say(error_text(error), RED)
                self._sync_queue()
                return
            found, skipped = result
            found = [i for i in found if i.root is None or i.root in self._folders]  # cleared meanwhile
            items = [i for i in self._queue.items if keep(i)]
            known = {i.key for i in items}
            for item in found:
                if item.key not in known:
                    known.add(item.key)
                    items.append(item)
            self._queue.set_items(items)
            self._set_progress(0, len(items))
            for path in skipped:
                self._log_line("warn", path.name, "Skipped: not a PNG, JPG, JPEG or WEBP image")
            self._sync_queue()
            if skipped:
                self._say(f"{plural(len(skipped), 'file')} skipped.", AMBER)
            elif items:
                self._say("Ready to protect.")
            else:
                self._say("No supported images in that folder.", AMBER)
            if recursive != self._recursive.get():
                self._rescan_folders()
        self._in_background(lambda: scan(paths, recursive, exclude), done)

    def _remove_item(self, item):
        self._queue.set_items([i for i in self._queue.items if i is not item])
        self._set_progress(0, len(self._queue.items))
        self._say("Ready to protect." if self._queue.items else "Add images or a folder to start.")
        self._sync_queue()

    def _clear_queue(self):
        self._folders = []
        self._queue.set_items([])
        self._set_progress(0, 0)
        self._say("Add images or a folder to start.")
        self._sync_queue()

    def _sync_queue(self):
        """Match the count badge and every control to the queue and batch state."""
        count, busy = len(self._queue.items), self._worker is not None
        self._queue_count.configure(text=plural(count, "image"))
        self._queue.locked = busy
        self._queue.refresh()
        state = "disabled" if busy else "normal"
        for control in (self._add_images, self._add_folder, self._recursive_switch,
                        self._output_change, self._output_reset):
            control.configure(state=state)
        self._clear.configure(state="normal" if count and not busy else "disabled")
        ready = busy or (count and not self._scans)
        self._protect.configure(
            state="normal" if ready else "disabled", text="Cancel" if busy else "Protect & Save",
            fg_color=ACCENT if ready else HOVER, text_color_disabled=DISABLED)
        self._open.configure(state="normal" if self._last_output or self._output_folder else "disabled")

    # -- output folder -----------------------------------------------------

    def _pick_output(self):
        chosen = filedialog.askdirectory(parent=self, title="Save protected copies to")
        if chosen:
            self._set_output(Path(chosen))

    def _set_output(self, folder):
        self._output_folder = folder
        self._last_output = None
        self._show_output()
        self._settings_changed()
        if self._recursive.get():
            self._rescan_folders()

    def _show_output(self):
        folder = self._output_folder
        set_visible(self._output_reset, folder is not None)
        if folder is None:
            self._output_label.configure(text="Next to each original, as name_protected", text_color=MUTED)
        else:
            found = folder.is_dir()
            self._output_label.configure(text=shorten(str(folder), 40) + ("" if found else "  (will be created)"),
                                         text_color=MUTED if found else AMBER)
        self._sync_queue()

    def _open_output(self):
        folder = self._output_folder or self._last_output.parent
        try:
            if sys.platform == "win32":
                os.startfile(folder)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])
        except OSError as exc:
            self._say(error_text(exc), RED)

    # -- protecting --------------------------------------------------------

    def _say(self, text, color=MUTED):
        self._status.configure(text=text, text_color=color)

    def _set_progress(self, done, total):
        self._counter.configure(text=f"{done} / {total}", text_color=TEXT if done else MUTED)
        self._progress.configure(progress_color=ACCENT if done else LINE)  # no stub at zero
        self._progress.set(done / total if total else 0)

    def _start_or_cancel(self):
        if self._worker:
            self._cancel.set()
            self._say("Stopping after the current file…")
            return
        own = engine.Ownership(self._creator.get(), self._copyright.get("1.0", "end"),
                               self._website.get(), self._ai.get(), self._strip.get())
        if own.is_empty():
            self._say("Fill in at least one field or turn on the anti-AI flags.", RED)
            return
        items = list(self._queue.items)
        for item in items:
            item.status, item.note = "queued", ""
        self._cancel.clear()
        self._clear_log()
        self._set_progress(0, len(items))
        self._say("Protecting…")
        self._worker = threading.Thread(target=self._protect_all, daemon=True,
                                        args=(items, self._output_folder, own, self._sign.get()))
        self._sync_queue()
        self._worker.start()

    def _protect_all(self, items, output, own, signing):
        """Worker thread. Reaches the UI only through _post."""
        sign = None
        if signing:
            try:
                sign = provenance.Signer.load_or_create(CONFIG_FOLDER).sign
            except Exception as exc:  # never fall back to unsigned copies silently
                self._post(self._batch_done, False, f"Nothing was saved. {error_text(exc)}")
                return
        for index, item in enumerate(items):
            if self._cancel.is_set():
                break
            self._post(self._item_started, index, item)
            result = error = None
            try:
                target = output / item.path.parent.relative_to(item.root) if output and item.root else output
                result = engine.protect_file(item.path, own, target, sign)
            except Exception as exc:  # one bad file must not stop the batch
                error = error_text(exc)
            self._post(self._item_done, index + 1, len(items), item, result, error, signing)
        self._post(self._batch_done, self._cancel.is_set())

    def _item_started(self, index, item):
        item.status = "working"
        self._queue.reveal(index)

    def _item_done(self, done, total, item, result, error, signed):
        if error:
            tone, item.status, item.note = "bad", "error", error
            self._log_line("bad", item.path.name, error)
        else:
            self._last_output = result.output
            tone, item.status, item.note = "good", "saved", "Signed and verified" if signed else "Saved and verified"
            detail = f"→ {result.output.name}   {'signed' if signed else 'saved'} & verified"
            if result.warnings:
                tone, item.status, item.note = "warn", "warning", "Saved with a note, see the log"
            self._log_line(tone, item.path.name, detail)
            for warning in result.warnings:
                self._log_line("muted", "", "      " + warning)
        self._tally[tone] += 1
        self._batch_progress = (done, total)

    def _show_batch_progress(self):
        """Redraw counters once per tick, however many files finished in between."""
        if self._batch_progress is None:
            return
        self._set_progress(*self._batch_progress)
        self._batch_progress = None
        self._log.see("end")
        self._queue.refresh()
        for tone, word in (("good", "saved"), ("warn", "with notes"), ("bad", "failed")):
            if self._tally[tone]:
                self._log_badges[tone].configure(text=f"{self._tally[tone]} {word}")
                set_visible(self._log_badges[tone], True)

    def _batch_done(self, cancelled, error=None):
        self._show_batch_progress()
        self._worker = None
        saved, failed = self._tally["good"] + self._tally["warn"], self._tally["bad"]
        text = f"{plural(saved, 'image')} protected"
        if error:
            self._say(error, RED)
        elif cancelled:
            self._say(text + " before you cancelled.", AMBER)
        elif failed:
            self._say(f"{text}, {failed} failed. See the activity log.", RED)
        else:
            self._say(text + ". Image data verified identical.", GREEN)
        self._show_output()

    def _export_key(self):
        chosen = filedialog.asksaveasfilename(
            parent=self, title="Export public key", initialfile="PixelTag_public_key.pem",
            defaultextension=".pem", filetypes=[("Public key", "*.pem")])
        if not chosen:
            return
        try:
            signer = provenance.Signer.load_or_create(CONFIG_FOLDER)
            signer.export_public_key(chosen)
        except (OSError, provenance.ProvenanceError) as exc:
            self._say(error_text(exc), RED)
        else:
            self._say(f"Public key exported. Fingerprint {signer.fingerprint}", GREEN)

    # -- inspecting --------------------------------------------------------

    def _pick_inspect(self):
        chosen = filedialog.askopenfilename(parent=self, title="Choose an image", filetypes=IMAGE_TYPES)
        if chosen:
            self._inspect(Path(chosen))

    def _inspect(self, path):
        self._inspect_id += 1
        current = self._inspect_id
        self._inspect_name.configure(text=shorten(path.name, 52))
        self._inspect_detail.configure(text="Reading…", text_color=MUTED)

        def work():
            report, size, thumb = engine.inspect_file(path), path.stat().st_size, None
            try:
                with Image.open(path) as image:
                    resolution = f"{image.width} × {image.height}"
                thumb = make_thumbnail(path, 112)
            except Exception:  # tags can be readable even when the picture is not
                resolution = "Unreadable"
            try:
                signer = provenance.Signer.load(CONFIG_FOLDER) if provenance.AVAILABLE else None
            except (OSError, provenance.ProvenanceError):
                signer = None  # a damaged key of ours does not stop checking other people's
            proof = provenance.verify_file(path, signer.public_key if signer else None, report)
            return report, size, resolution, thumb, proof

        def done(result, error):
            if current != self._inspect_id:
                return
            if error:
                self._show_report(None, 0, "—", None, None)
                self._inspect_detail.configure(text=error_text(error), text_color=RED)
                return
            self._inspect_detail.configure(text=shorten(str(path.parent), 70), text_color=MUTED)
            self._show_report(*result)
        self._in_background(work, done)

    def _show_report(self, report, size, resolution, thumb, proof):
        """Fill every inspect card; report=None empties them."""
        self._inspect_thumb.configure(
            image=ctk.CTkImage(thumb, size=(56, 56)) if thumb else self._inspect_blank)
        self._report_text = report.to_text() + "\n" + proof.to_text() if report else ""
        self._raw.configure(state="normal")
        self._raw.delete("1.0", "end")
        self._raw.insert("1.0", self._report_text)
        self._raw.configure(state="disabled")
        self._copy.configure(state="normal" if report else "disabled", text="Copy Report")

        def fill(widget, value, color=TEXT):
            widget.configure(text=value or "—", text_color=color if value else MUTED)

        if report is None:
            set_visible(self._verdict, False)
            for value in list(self._identity.values()) + list(self._technical.values()):
                fill(value, "")
            for detail, mark in self._signals.values():
                detail.configure(text="—")
                set_badge(mark, "—", "idle")
            self._show_proof(None)
            return

        for name, value in (("Author", report.creator), ("Copyright", report.copyright),
                            ("Website", report.website)):
            fill(self._identity[name], shorten(value, 260) or "Not set", TEXT if value else MUTED if name == "Website" else RED)

        signals = read_ai_signals(report)
        for name, (detail_text, badge_text, tone) in signals.items():
            detail, mark = self._signals[name]
            detail.configure(text=detail_text)
            set_badge(mark, badge_text, tone)

        headers = [f"{title} ({len(rows)})" for title, rows in report.sections if rows]
        headers += ["C2PA"] if report.has_c2pa else []
        fill(self._technical["Format"], report.format)
        fill(self._technical["Resolution"], resolution)
        fill(self._technical["File size"], format_size(size))
        fill(self._technical["GPS location"], "Present" if report.has_gps else "None",
             RED if report.has_gps else GREEN)
        fill(self._technical["Headers found"], ", ".join(headers) or "None", TEXT if headers else RED)

        owner = bool(report.creator or report.copyright)
        opted_out = any(tone == "good" for _, _, tone in signals.values())
        text, tone = (("PROTECTED", "good") if owner and opted_out else
                      ("PARTLY PROTECTED", "warn") if owner or opted_out else ("NOT PROTECTED", "bad"))
        if proof.status == provenance.TAMPERED:
            text, tone = "TAMPERED", "bad"
        set_badge(self._verdict, text, tone)
        set_visible(self._verdict, True)
        self._show_proof(proof)

    def _show_proof(self, proof):
        """Fill the Provenance & Integrity row; None empties it."""
        manifest = proof.manifest if proof else None
        when, key, digest = (self._proof[n] for n in ("Signed (UTC)", "Key fingerprint", "Pixel SHA-256"))
        tone = {provenance.INTACT: "good", provenance.TAMPERED: "bad"}.get(proof.status if proof else "", "idle")
        set_badge(self._proof_badge, proof.status if proof else "—", tone)
        self._proof_detail.configure(text=proof.detail if proof else "—",
                                     text_color=AMBER if proof and proof.tags_differ else MUTED)
        digest.configure(text=shorten(proof.pixel_sha256, 17) if proof else "—",
                         text_color=TEXT if proof else MUTED)
        when.configure(text=manifest["timestamp_utc"][:19].replace("T", " ") if manifest else "—",
                       text_color=TEXT if manifest else MUTED)
        key.configure(text=shorten(manifest["public_key_fp"], 24) if manifest else "—",
                      text_color=TEXT if manifest else MUTED)
        # Anyone can sign under any name, so always say whether the key is the user's own.
        owner = "" if not manifest else " (yours)" if proof.trusted else " (not yours)"
        self._proof_key_title.configure(text="Key fingerprint" + owner,
                                           text_color=AMBER if owner == " (not yours)" else MUTED)

    def _copy_report(self):
        self.clipboard_clear()
        self.clipboard_append(self._report_text.strip())
        self._copy.configure(text="Copied ✓")
        self.after(1500, lambda: self._copy.configure(text="Copy Report"))


def read_ai_signals(report) -> dict:
    """Map a report to {signal: (explanation, badge text, tone)} for the status card."""
    rows = {(title, name.lower()): value for title, items in report.sections for name, value in items}
    sources = (("PNG Robots", rows.get(("PNG text chunks", "robots"), "")),
               ("XMP usage terms", rows.get(("XMP", "xmprights:usageterms"), "")),
               ("IPTC instructions", rows.get(("IPTC", "special instructions"), "")))
    signals = {}
    for word in ("noai", "noimageai"):
        places = [place for place, text in sources if re.search(rf"\b{word}\b", text, re.I)]
        signals[word] = ((", ".join(places), "✓ FOUND", "good") if places
                         else ("Not in this file", "✕ MISSING", "bad"))

    term = rows.get(("XMP", "plus:datamining"), "").rstrip("/").rsplit("/", 1)[-1]
    meaning = engine.DATA_MINING_TERMS.get(term)
    if not term:
        signals["plus:DataMining"] = ("Not in this file", "✕ MISSING", "bad")
    elif meaning and term.startswith("DMI-PROHIBITED"):
        signals["plus:DataMining"] = (meaning, "✓ PROHIBITED", "good")
    elif meaning:
        signals["plus:DataMining"] = (meaning, "✕ " + meaning.upper(), "bad")
    else:
        signals["plus:DataMining"] = (shorten(term, 40), "⚠ NON-STANDARD", "warn")

    training = rows.get(("PNG text chunks", "ai-training"), "")
    if training.lower() == "prohibited":
        signals["AI-Training"] = ("PNG text chunk", "✓ PROHIBITED", "good")
    elif training:
        signals["AI-Training"] = (shorten(training, 40), "⚠ OTHER VALUE", "warn")
    elif report.format == "PNG":
        signals["AI-Training"] = ("Not in this file", "✕ MISSING", "bad")
    else:
        signals["AI-Training"] = (f"PNG-only tag, not used in {report.format}", "N/A", "idle")
    return signals


if __name__ == "__main__":
    if sys.platform == "win32":
        try:  # give PixelTag its own taskbar icon instead of Python's
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PixelTamer.PixelTag")
        except (AttributeError, OSError):
            pass
    ctk.set_appearance_mode("dark")
    App().mainloop()
