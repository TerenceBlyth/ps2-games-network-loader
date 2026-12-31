"""Colours and widget styles for the PS2 Loader window: a light and a dark look.

apply(root, dark) can be called again at any time to switch between the two.
Other code reads the colours in use from `now`, e.g. ps2look.now["good"].
"""
import ctypes
import sys
import tkinter as tk
from tkinter import ttk

LIGHT = {
    "bg": "#f3f4f6", "surface": "#ffffff", "sunken": "#e6e8ec",
    "text": "#1f2328", "muted": "#626a73", "border": "#cfd5dc",
    "button": "#ffffff", "hover": "#e9edf2", "press": "#d9dfe6",
    "accent": "#2563eb", "accent_hover": "#1d4ed8", "on_accent": "#ffffff",
    "select": "#cfe0ff", "good": "#1a7f37", "warn": "#9a6700", "bad": "#c62828",
    "tab": "#dde1e7", "shine": "#ffffff", "shadow": "#8d96a1",      # raised tabs
}
DARK = {
    "bg": "#1f2023", "surface": "#2a2c30", "sunken": "#17181a",
    "text": "#e7e8ea", "muted": "#a0a5ad", "border": "#42454c",
    "button": "#33363b", "hover": "#3e4248", "press": "#4a4e55",
    "accent": "#5b93ff", "accent_hover": "#7aa8ff", "on_accent": "#0b1220",
    "select": "#2f4a7c", "good": "#4ade80", "warn": "#e3b341", "bad": "#ff7b72",
    "tab": "#303338", "shine": "#565b63", "shadow": "#08090a",
}
now = dict(LIGHT)
FONT = ("Segoe UI", 9)
BOLD = ("Segoe UI", 9, "bold")


def windows_wants_dark():
    """True when Windows itself is set to dark mode for apps."""
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        try:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
        finally:
            winreg.CloseKey(key)
    except (ImportError, OSError):
        return False


def flat(widget):
    """Mark a text box that should blend into the window instead of looking like a box."""
    widget._look_flat = True
    _paint_one(widget)
    return widget


def _titlebar(win, dark):
    if sys.platform != "win32":
        return
    try:
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        value = ctypes.c_int(1 if dark else 0)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:                                   # only cosmetic
        pass


def _paint_one(w):
    c = now
    kind = w.winfo_class()
    try:
        if kind in ("Tk", "Toplevel"):
            w.configure(background=c["bg"])
            _titlebar(w, now.get("_dark", False))
        elif kind == "Text":
            is_flat = getattr(w, "_look_flat", False)
            w.configure(background=c["bg"] if is_flat else c["surface"], foreground=c["text"],
                        insertbackground=c["text"], selectbackground=c["select"],
                        selectforeground=c["text"], relief="flat", borderwidth=0,
                        highlightthickness=0 if is_flat else 1,
                        highlightbackground=c["border"], highlightcolor=c["border"])
        elif kind == "Listbox":
            w.configure(background=c["surface"], foreground=c["text"], selectbackground=c["select"],
                        selectforeground=c["text"], relief="flat", borderwidth=0,
                        highlightthickness=1, highlightbackground=c["border"],
                        highlightcolor=c["border"])
        elif kind == "Menu":
            w.configure(background=c["surface"], foreground=c["text"],
                        activebackground=c["accent"], activeforeground=c["on_accent"],
                        disabledforeground=c["muted"], relief="flat", borderwidth=1,
                        activeborderwidth=0, font=FONT)
    except tk.TclError:
        pass


def _paint(w):
    _paint_one(w)
    for child in w.winfo_children():
        _paint(child)


def apply(root, dark):
    """Style every widget, now and from now on, in the light or the dark look."""
    now.clear()
    now.update(DARK if dark else LIGHT)
    now["_dark"] = bool(dark)
    c = now
    s = ttk.Style(root)
    s.theme_use("clam")
    s.configure(".", background=c["bg"], foreground=c["text"], bordercolor=c["border"],
                lightcolor=c["bg"], darkcolor=c["bg"], troughcolor=c["sunken"],
                focuscolor=c["border"], fieldbackground=c["surface"], insertcolor=c["text"],
                selectbackground=c["select"], selectforeground=c["text"], font=FONT)
    s.map(".", foreground=[("disabled", c["muted"])])

    for name, face, edge, hover, press, ink in (
            ("TButton", c["button"], c["border"], c["hover"], c["press"], c["text"]),
            ("TMenubutton", c["button"], c["border"], c["hover"], c["press"], c["text"]),
            ("Accent.TButton", c["accent"], c["accent"], c["accent_hover"], c["accent_hover"],
             c["on_accent"])):
        s.configure(name, background=face, foreground=ink, bordercolor=edge, lightcolor=face,
                    darkcolor=face, relief="flat", padding=(11, 4), focuscolor=face,
                    arrowcolor=ink, anchor="center")
        s.map(name,
              background=[("pressed", press), ("active", hover)],
              lightcolor=[("pressed", press), ("active", hover)],
              darkcolor=[("pressed", press), ("active", hover)],
              focuscolor=[("pressed", press), ("active", hover)],
              bordercolor=[("focus", c["accent"])],
              foreground=[("disabled", c["muted"])])
    s.configure("Accent.TButton", font=BOLD)

    s.configure("TEntry", fieldbackground=c["surface"], foreground=c["text"], bordercolor=c["border"],
                lightcolor=c["surface"], darkcolor=c["surface"], padding=4)
    s.map("TEntry", bordercolor=[("focus", c["accent"])],
          lightcolor=[("focus", c["surface"])], darkcolor=[("focus", c["surface"])])
    s.configure("TCombobox", fieldbackground=c["surface"], background=c["button"],
                foreground=c["text"], arrowcolor=c["text"], bordercolor=c["border"],
                lightcolor=c["surface"], darkcolor=c["surface"], padding=3)
    s.map("TCombobox",
          fieldbackground=[("readonly", c["surface"])], foreground=[("readonly", c["text"])],
          selectbackground=[("readonly", c["surface"])], selectforeground=[("readonly", c["text"])],
          background=[("active", c["hover"])], bordercolor=[("focus", c["accent"])])

    s.configure("TCheckbutton", background=c["bg"], foreground=c["text"], focuscolor=c["bg"],
                indicatorbackground=c["surface"], indicatorforeground=c["on_accent"],
                upperbordercolor=c["border"], lowerbordercolor=c["border"], padding=(2, 2))
    s.map("TCheckbutton", background=[("active", c["bg"])],
          indicatorbackground=[("selected", c["accent"]), ("active", c["hover"])],
          upperbordercolor=[("selected", c["accent"])], lowerbordercolor=[("selected", c["accent"])])

    s.configure("TLabelframe", background=c["bg"], bordercolor=c["border"],
                lightcolor=c["bg"], darkcolor=c["bg"], relief="solid", borderwidth=1)
    s.configure("TLabelframe.Label", background=c["bg"], foreground=c["muted"], font=BOLD)

    # tabs look raised: a bright top-left edge and a dark bottom-right one; the chosen tab
    # is taller, brighter and has the accent colour along its top
    s.configure("TNotebook", background=c["bg"], bordercolor=c["shadow"],
                lightcolor=c["shine"], darkcolor=c["bg"], tabmargins=(4, 6, 4, 0))
    s.configure("TNotebook.Tab", background=c["tab"], foreground=c["muted"], padding=(12, 6),
                bordercolor=c["shadow"], lightcolor=c["shine"], darkcolor=c["shadow"],
                focuscolor=c["tab"], font=FONT)
    s.map("TNotebook.Tab",
          background=[("selected", c["surface"]), ("active", c["hover"])],
          lightcolor=[("selected", c["accent"]), ("active", c["shine"])],
          bordercolor=[("selected", c["accent"])],
          focuscolor=[("selected", c["surface"])],
          foreground=[("selected", c["text"]), ("active", c["text"])],
          padding=[("selected", (14, 8))],
          expand=[("selected", (2, 4, 2, 0))],
          font=[("selected", BOLD)])

    s.configure("Treeview", background=c["surface"], fieldbackground=c["surface"],
                foreground=c["text"], bordercolor=c["border"], lightcolor=c["surface"],
                darkcolor=c["surface"], rowheight=26, font=FONT)
    s.map("Treeview", background=[("selected", c["select"])], foreground=[("selected", c["text"])])
    s.configure("Treeview.Heading", background=c["bg"], foreground=c["muted"], relief="flat",
                bordercolor=c["border"], lightcolor=c["bg"], darkcolor=c["bg"],
                padding=(6, 5), font=BOLD)
    s.map("Treeview.Heading", background=[("active", c["hover"])],
          foreground=[("active", c["text"])])

    for name in ("TScrollbar", "Vertical.TScrollbar", "Horizontal.TScrollbar"):
        s.configure(name, background=c["press"], troughcolor=c["bg"], bordercolor=c["bg"],
                    lightcolor=c["press"], darkcolor=c["press"], arrowcolor=c["muted"],
                    relief="flat", arrowsize=13)
        s.map(name, background=[("active", c["muted"])], lightcolor=[("active", c["muted"])],
              darkcolor=[("active", c["muted"])])

    s.configure("TProgressbar", background=c["accent"], troughcolor=c["sunken"],
                bordercolor=c["sunken"], lightcolor=c["accent"], darkcolor=c["accent"], thickness=8)

    for name, colour in (("Gauge", c["good"]), ("Full", c["bad"])):
        s.configure(name + ".Horizontal.TProgressbar", background=colour, lightcolor=colour,
                    darkcolor=colour, troughcolor=c["sunken"], bordercolor=c["sunken"], thickness=7)

    s.configure("Muted.TLabel", foreground=c["muted"])
    s.configure("Title.TLabel", font=("Segoe UI Semibold", 15))
    s.configure("State.TLabel", font=("Segoe UI", 10, "bold"))
    s.configure("Status.TLabel", background=c["sunken"], foreground=c["muted"], padding=(10, 4))

    # plain (non-themed) widgets created from now on
    for pattern, value in (
            ("*Toplevel.background", c["bg"]),
            ("*Text.background", c["surface"]), ("*Text.foreground", c["text"]),
            ("*Text.insertBackground", c["text"]), ("*Text.selectBackground", c["select"]),
            ("*Text.selectForeground", c["text"]), ("*Text.relief", "flat"),
            ("*Text.borderWidth", 0), ("*Text.highlightThickness", 1),
            ("*Text.highlightBackground", c["border"]), ("*Text.highlightColor", c["border"]),
            ("*Listbox.background", c["surface"]), ("*Listbox.foreground", c["text"]),
            ("*Listbox.selectBackground", c["select"]), ("*Listbox.selectForeground", c["text"]),
            ("*Listbox.relief", "flat"), ("*Listbox.borderWidth", 0),
            ("*Listbox.highlightThickness", 1), ("*Listbox.highlightBackground", c["border"]),
            ("*Listbox.highlightColor", c["border"]),
            ("*TCombobox*Listbox.font", "{Segoe UI} 9"),
            ("*Menu.background", c["surface"]), ("*Menu.foreground", c["text"]),
            ("*Menu.activeBackground", c["accent"]), ("*Menu.activeForeground", c["on_accent"]),
            ("*Menu.disabledForeground", c["muted"]), ("*Menu.relief", "flat"),
            ("*Menu.activeBorderWidth", 0), ("*Menu.font", "{Segoe UI} 9")):
        root.option_add(pattern, value)
    root.bind_class("Toplevel", "<Map>",
                    lambda e: _titlebar(e.widget, now["_dark"]) if e.widget.winfo_class() == "Toplevel" else None)
    _paint(root)                                        # and the ones already on screen
