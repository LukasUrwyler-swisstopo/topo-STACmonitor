"""
GUI_STACmonitor.py  –  STAC Monitoring-Tool (read-only)

Zeigt Items und Assets der Collection "ch.swisstopo.spezialbefliegungen"
in einer Baumansicht. Funktionen:
  - Asset-Status-Prüfung via HEAD (HTTP-Code, Dateigrösse, Last-Modified)
  - Statistik: OK / Fehler / Gesamtgrösse
  - Item-JSON Detailansicht (Doppelklick oder Rechtsklick)
  - URL in Zwischenablage kopieren, im Browser öffnen
  - Export der Auswahl als STAC-1.0.0-ItemCollection (Button "STAC-JSON")
  - Angedockter Viewer: COPC-Punktwolken im eigenen 3D-Viewer, GeoTIFFs im
    eigenen Raster-Viewer mit Landeskarte (viewer/, lokaler Server), KML der
    EBO/EBN-Tagesübersichten in map.geo.admin.ch
  - Räumlicher Filter: Rechteck (Extent) auf der Landeskarte erfassen

Kein Login nötig (STAC-API für Lesezugriffe öffentlich).
Proxy:       proxys/proxy_config.json (optional, sonst proxy-bvcol.admin.ch:8080)
"""

import base64
import ctypes
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import concurrent.futures
import webbrowser
from datetime import datetime
from email.utils import parsedate
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog

from api.stac_api import (
    COLLECTION_ID, ENVIRONMENTS, AUFTRAGSTYPEN, EXT_PRESETS,
    LARGE_ASSET_THRESHOLD_BYTES,
    get_item_direct, get_collection_items, filter_items,
    check_asset_info, download_asset, browser_url, asset_area,
    stac_item_year, stac_item_area, stac_item_acq_date,
    build_stac_item, is_cog_asset, is_copc_asset, is_ebo_ebn_asset, ebo_ebn_kml_item_id,
    is_thumbnail_asset, map_viewer_url, embed_viewer_url, union_bbox,
    open_asset_stream, probe_geotiff, raster_viewer_supports,
    SWISS_EXTENT_LV95, fetch_basemap_png, item_intersects_extent,
)
from viewer.server import ViewerServer

# Win32-API (user32.dll) für das angedockte Viewer-Fenster direkt über ctypes
# aus der Standardbibliothek statt über pywin32: keine Paketinstallation zur
# Laufzeit nötig. Im Bundesnetz scheitert pip ohnehin (Firewall/TLS-Inspection
# des Proxys), und auf den VDIs sind Installationen nicht erlaubt.
# Konstanten aus WinUser.h.
_GWL_STYLE        = -16
_WS_CAPTION       = 0x00C00000
_WS_THICKFRAME    = 0x00040000
_SWP_NOZORDER     = 0x0004
_SWP_NOACTIVATE   = 0x0010
_SWP_FRAMECHANGED = 0x0020

try:
    from ctypes import wintypes
except (ImportError, ValueError):   # Nicht-Windows (ältere Python-Versionen)
    wintypes = None


def _load_user32():
    """Lädt user32.dll mit expliziten Funktionssignaturen. Ohne argtypes/
    restype würde ctypes Fensterhandles als 32-bit-int übergeben und auf
    64-bit-Systemen abschneiden. Eigene WinDLL-Instanz, damit die Signaturen
    nicht die ctypes.windll.user32-Aufrufe an anderer Stelle beeinflussen.
    Gibt (None, None) zurück, wenn kein Windows vorliegt."""
    if wintypes is None:
        return None, None
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        hwnd, c_int = wintypes.HWND, ctypes.c_int
        signatures = {
            "EnumWindows":              (wintypes.BOOL,  [enum_proc, wintypes.LPARAM]),
            "IsWindow":                 (wintypes.BOOL,  [hwnd]),
            "IsWindowVisible":          (wintypes.BOOL,  [hwnd]),
            "GetWindowThreadProcessId": (wintypes.DWORD, [hwnd, ctypes.POINTER(wintypes.DWORD)]),
            "GetClassNameW":            (c_int,          [hwnd, wintypes.LPWSTR, c_int]),
            "GetWindowRect":            (wintypes.BOOL,  [hwnd, ctypes.POINTER(wintypes.RECT)]),
            "GetWindowLongW":           (wintypes.LONG,  [hwnd, c_int]),
            "SetWindowLongW":           (wintypes.LONG,  [hwnd, c_int, wintypes.LONG]),
            "SetWindowPos":             (wintypes.BOOL,  [hwnd, hwnd, c_int, c_int,
                                                          c_int, c_int, wintypes.UINT]),
        }
        for name, (restype, argtypes) in signatures.items():
            fn = getattr(u32, name)
            fn.restype, fn.argtypes = restype, argtypes
        return u32, enum_proc
    except (AttributeError, OSError):
        return None, None


_user32, _WNDENUMPROC = _load_user32()
_WIN32_AVAILABLE = _user32 is not None


def _win_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _win_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


def _win_size(hwnd: int) -> Tuple[int, int]:
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return 0, 0
    return rect.right - rect.left, rect.bottom - rect.top


def _find_top_window(predicate) -> Optional[int]:
    """Erstes sichtbares Top-Level-Fenster (EnumWindows), für das
    predicate(hwnd) True liefert, sonst None. Ausnahmen im Callback würden
    von ctypes nur auf stderr ausgegeben und die Aufzählung abbrechen,
    daher werden sie hier abgefangen und das Fenster übersprungen."""
    found: List[int] = []

    def _cb(hwnd, _lparam):
        try:
            if _user32.IsWindowVisible(hwnd) and predicate(hwnd):
                found.append(hwnd)
                return False   # Treffer → Aufzählung beenden
        except Exception:
            pass
        return True

    _user32.EnumWindows(_WNDENUMPROC(_cb), 0)
    return found[0] if found else None

# App-Modus-fähige Chromium-Browser fürs Viewer-Fenster: Chrome bevorzugt,
# Edge als Fallback (Firmenumgebung hat oft nur Edge, kein separates Chrome).
# Beide unterstützen dieselben --app/--window-size/--window-position-Flags
# und (Chromium-Basis) dieselbe Fensterklasse "Chrome_WidgetWin_1".
_BROWSER_CANDIDATES = (
    ("chrome.exe", "Google\\Chrome", (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    )),
    ("msedge.exe", "Microsoft\\Edge", (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    )),
)


def _find_browser_exe() -> Optional[str]:
    """Sucht eine app-modus-fähige Browser.exe (Chrome vor Edge). Prüft
    Standardpfade, das lokale AppData-Verzeichnis (Pro-User-Installation)
    sowie die Windows "App Paths"-Registry."""
    for exe_name, vendor_subdir, candidates in _BROWSER_CANDIDATES:
        for p in candidates:
            if Path(p).is_file():
                return p
        local = os.environ.get("LOCALAPPDATA")
        if local:
            p = str(Path(local) / vendor_subdir / "Application" / exe_name)
            if Path(p).is_file():
                return p
        try:
            import winreg
            key = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                p = winreg.QueryValueEx(k, "")[0]
                if p and Path(p).is_file():
                    return p
        except OSError:
            pass
    return None


# ─── Farbpaletten ─────────────────────────────────────────────────────────────

LIGHT = {
    "root":       "#f0f0f0",
    "panel":      "#f5f5f5",
    "input":      "#ffffff",
    "fg":         "#1a1a1a",
    "fg_dim":     "#666666",
    "accent":     "#0063b1",
    "hdr_bg":     "#1a3a5c",
    "hdr_fg":     "#ffffff",
    "btn":        "#e1e1e1",
    "btn_hover":  "#c8c8c8",
    "list":       "#ffffff",
    "log_bg":     "#1e1e1e",
    "log_fg":     "#d4d4d4",
    "sep":        "#c0c0c0",
    "sel_bg":     "#0078d4",
    "sel_fg":     "#ffffff",
    "ok":         "#2e7d32",
    "err":        "#c62828",
    "warn":       "#8a6f2e",
    "tree_item":  "#0063b1",
    "tree_ok":    "#2e7d32",
    "tree_err":   "#c62828",
    "tree_warn":  "#8a6f2e",
    "tree_dim":   "#888888",
}

DARK = {
    "root":       "#1e1e1e",
    "panel":      "#252526",
    "input":      "#3c3c3c",
    "fg":         "#cccccc",
    "fg_dim":     "#7a7a7a",
    "accent":     "#4fc3f7",
    "hdr_bg":     "#1a1a1a",
    "hdr_fg":     "#cccccc",
    "btn":        "#3c3c3c",
    "btn_hover":  "#505050",
    "list":       "#2d2d30",
    "log_bg":     "#1e1e1e",
    "log_fg":     "#d4d4d4",
    "sep":        "#3c3c3c",
    "sel_bg":     "#094771",
    "sel_fg":     "#cccccc",
    "ok":         "#66bb6a",
    "err":        "#ef5350",
    "warn":       "#c9a84c",
    "tree_item":  "#4fc3f7",
    "tree_ok":    "#66bb6a",
    "tree_err":   "#ef5350",
    "tree_warn":  "#c9a84c",
    "tree_dim":   "#7a7a7a",
}


# ─── Hilfsfunktionen ──────────────────────────────────────────────────────────

def _fmt_size(size_bytes: Optional[int]) -> str:
    if size_bytes is None:
        return "–"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 ** 2:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 ** 3:
        return f"{size_bytes / 1024 ** 2:.1f} MB"
    return f"{size_bytes / 1024 ** 3:.2f} GB"


def _fmt_date(lm_str: Optional[str]) -> str:
    """Parst HTTP Last-Modified-Header auf YYYY-MM-DD."""
    if not lm_str:
        return "–"
    try:
        t = parsedate(lm_str)
        if t:
            return f"{t[0]}-{t[1]:02d}-{t[2]:02d}"
    except Exception:
        pass
    return lm_str[:10] if len(lm_str) >= 10 else lm_str


def _status_label(sc: Optional[int]) -> Tuple[str, str]:
    """Gibt (Anzeigetext, Tag-Name) für einen HTTP-Statuscode zurück."""
    if sc is None:
        return "–", "asset_dim"
    if sc == 200:
        return "✓  200", "asset_ok"
    if sc == -4:
        return "✓  >50GB", "asset_ok"
    if sc > 0:
        return f"✗  {sc}", "asset_err"
    if sc == -2:
        return "✗  timeout", "asset_warn"
    return "✗  err", "asset_warn"


def _status_sort_key(sc: Optional[int]) -> Optional[Tuple[int, int]]:
    """Sortierschlüssel für den Prüfstatus: OK < Timeout/Fehler < HTTP-Fehler,
    damit 'absteigend' die problematischen Assets zuoberst zeigt. None
    (ungeprüft) bleibt None und landet beim Sortieren am Ende."""
    if sc is None:
        return None
    if sc in (200, -4):
        return (0, sc)
    return (2, sc) if sc > 0 else (1, sc)


def _lm_sort_key(lm_str: Optional[str]) -> Optional[Tuple[int, ...]]:
    """Last-Modified-Header (HTTP-Datum, immer GMT) als vergleichbares Tupel
    (J, M, T, h, m, s) – genauer als die angezeigte Spalte (nur Datum)."""
    if not lm_str:
        return None
    try:
        t = parsedate(lm_str)
    except Exception:
        t = None
    return tuple(t[:6]) if t else None


_YEAR_FILTER_RE = re.compile(r"^\s*(\d{4})\s*(?:[-–]\s*(\d{4})\s*)?$")


def _parse_year_filter(text: str) -> Optional[Tuple[int, int]]:
    """Jahr-Filter als (von, bis), beide Grenzen inklusive. Erlaubt ist ein
    Jahr ('2025') oder ein Zeitraum in beliebiger Reihenfolge ('2021-2025',
    '2025-2021', auch mit Leerzeichen oder Gedankenstrich). None = ungültig,
    z.B. noch unvollständig getippt ('202', '2025-')."""
    m = _YEAR_FILTER_RE.match(text)
    if not m:
        return None
    a = int(m.group(1))
    b = int(m.group(2)) if m.group(2) else a
    return (min(a, b), max(a, b))


# ─── Item-JSON Popup ──────────────────────────────────────────────────────────

class ItemJsonDialog(tk.Toplevel):
    def __init__(self, parent, item: Dict, dark: bool):
        super().__init__(parent)
        T = DARK if dark else LIGHT
        self.title(f"STAC Item  —  {item.get('id', '')}")
        self.configure(bg=T["root"])
        self.minsize(720, 520)

        txt = scrolledtext.ScrolledText(
            self, font=("Cascadia Mono", 9),
            bg=T["log_bg"], fg=T["log_fg"],
            insertbackground=T["log_fg"],
        )
        txt.pack(fill="both", expand=True, padx=8, pady=8)
        txt.insert("1.0", json.dumps(item, indent=2, ensure_ascii=False))
        txt.config(state="disabled")

        btn_row = tk.Frame(self, bg=T["root"])
        btn_row.pack(fill="x", padx=8, pady=(0, 8))

        def _copy_id():
            self.clipboard_clear()
            self.clipboard_append(item.get("id", ""))

        tk.Button(btn_row, text="Item-ID kopieren",
                  bg=T["btn"], fg=T["fg"], relief="flat", padx=10, pady=4,
                  command=_copy_id).pack(side="left")
        tk.Button(btn_row, text="Schliessen",
                  bg=T["btn"], fg=T["fg"], relief="flat", padx=10, pady=4,
                  command=self.destroy).pack(side="right")

        self.transient(parent)
        self.grab_set()


# ─── Export-Vorschau (Anzeigen statt sofort speichern) ───────────────────────

class ExportPreviewDialog(tk.Toplevel):
    """Zeigt generierten Export-Inhalt an; Speichern erfolgt erst auf Wunsch."""

    def __init__(self, parent, dark: bool, title: str, content: str,
                 initialfile: str, filetypes: List[Tuple[str, str]],
                 defaultextension: str, encoding: str = "utf-8",
                 write_newline: str = None, on_saved=None):
        super().__init__(parent)
        T = DARK if dark else LIGHT
        self.title(title)
        self.configure(bg=T["root"])
        self.minsize(720, 520)

        txt = scrolledtext.ScrolledText(
            self, font=("Cascadia Mono", 9),
            bg=T["log_bg"], fg=T["log_fg"],
            insertbackground=T["log_fg"],
        )
        txt.pack(fill="both", expand=True, padx=8, pady=8)
        txt.insert("1.0", content)
        txt.config(state="disabled")

        btn_row = tk.Frame(self, bg=T["root"])
        btn_row.pack(fill="x", padx=8, pady=(0, 8))

        def _save():
            path = filedialog.asksaveasfilename(
                defaultextension=defaultextension,
                filetypes=filetypes,
                title=title,
                initialfile=initialfile,
            )
            if not path:
                return
            try:
                with open(path, "w", newline=write_newline, encoding=encoding) as f:
                    f.write(content)
                if on_saved:
                    on_saved(path)
            except Exception as exc:
                messagebox.showerror("Export-Fehler", str(exc))

        tk.Button(btn_row, text="Speichern unter...",
                  bg=T["btn"], fg=T["fg"], relief="flat", padx=10, pady=4,
                  command=_save).pack(side="left")
        tk.Button(btn_row, text="Schliessen",
                  bg=T["btn"], fg=T["fg"], relief="flat", padx=10, pady=4,
                  command=self.destroy).pack(side="right")

        self.transient(parent)
        self.grab_set()


# ─── Extent-Auswahl auf der Landeskarte ──────────────────────────────────────

def _fmt_lv95(v: float) -> str:
    """LV95-Koordinate mit Schweizer Tausendertrennzeichen, z.B. 2'645'000."""
    return "{:,.0f}".format(v).replace(",", "'")


def _fmt_extent(extent: Tuple[float, float, float, float]) -> str:
    e0, n0, e1, n1 = extent
    return (f"E {_fmt_lv95(e0)} – {_fmt_lv95(e1)}   N {_fmt_lv95(n0)} – {_fmt_lv95(n1)}"
            f"   ({(e1 - e0) / 1000:.1f} × {(n1 - n0) / 1000:.1f} km)")


class ExtentDialog(tk.Toplevel):
    """Popup mit der Landeskarte (WMS, LV95) zum Erfassen eines Rechtecks als
    räumlicher Filter. Navigation: Mausrad = Zoom zum Mauszeiger, linke
    Maustaste ziehen = verschieben. Im Modus 'Extent erfassen' zieht die
    linke Maustaste stattdessen das Rechteck auf, 'Extent aufheben' löscht
    es wieder. 'Suche ITEMs via Extent' übergibt (E_min, N_min, E_max, N_max)
    an on_search und schliesst."""

    _NO_EXTENT_TEXT = "Noch kein Extent – «Extent erfassen» wählen und auf der Karte aufziehen"

    _ZOOM_STEP = 2.0                  # Faktor 2: ganzzahlige Vorschau möglich
    _RES_MIN, _RES_MAX = 0.5, 2000.0  # Auflösung in m/Pixel
    _FETCH_DELAY_MS = 300             # Karte erst nach kurzer Ruhe nachladen
    _MIN_RECT_PX = 5                  # kleiner = versehentlicher Klick
    _RECT_COLOR = "#e53935"

    def __init__(self, parent, dark: bool, on_search):
        super().__init__(parent)
        T = DARK if dark else LIGHT
        self._T = T
        self._on_search = on_search
        self.title("Area Extent wählen  —  Landeskarte swisstopo (LV95)")
        self.configure(bg=T["panel"])
        self.geometry("960x700")
        self.minsize(640, 480)

        # Kartenansicht: Mittelpunkt (E, N) in LV95 und Auflösung in m/Pixel.
        # Die Auflösung wird beim ersten <Configure> auf "ganze Schweiz" gesetzt.
        sw = SWISS_EXTENT_LV95
        self._center = ((sw[0] + sw[2]) / 2, (sw[1] + sw[3]) / 2)
        self._res: Optional[float] = None
        self._extent: Optional[Tuple[float, float, float, float]] = None
        self._draw_mode = False
        self._press: Optional[Tuple[int, int]] = None
        self._press_center = self._center
        self._press_lv95: Optional[Tuple[float, float]] = None
        # Zuletzt geladenes Kartenbild + Ansicht (Mitte, Auflösung), für die es
        # gilt. Referenz halten, sonst räumt Python die PhotoImage weg.
        self._img: Optional[tk.PhotoImage] = None
        self._img_view: Optional[Tuple[Tuple[float, float], float]] = None
        self._preview: Optional[tk.PhotoImage] = None
        self._preview_ratio: Optional[float] = None
        self._fetch_job: Optional[str] = None
        self._fetch_gen = 0

        bar = ttk.Frame(self, padding=(8, 8, 8, 4))
        bar.pack(fill="x")
        self._draw_btn = ttk.Button(bar, text="Extent erfassen", command=self._toggle_draw)
        self._draw_btn.pack(side="left", padx=(0, 4))
        self._clear_btn = ttk.Button(bar, text="Extent aufheben",
                                     command=self._clear_extent, state="disabled")
        self._clear_btn.pack(side="left")
        ttk.Button(bar, text="Abbrechen", command=self.destroy).pack(side="right")
        self._search_btn = ttk.Button(bar, text="Suche ITEMs via Extent",
                                      command=self._search, state="disabled")
        self._search_btn.pack(side="right", padx=(0, 4))

        self._canvas = tk.Canvas(self, bg=T["list"], highlightthickness=0, cursor="fleur")
        self._canvas.pack(fill="both", expand=True, padx=8)

        status = ttk.Frame(self, padding=(8, 4, 8, 8))
        status.pack(fill="x")
        self._extent_lbl = ttk.Label(status, text=self._NO_EXTENT_TEXT)
        self._extent_lbl.pack(side="left")
        ttk.Label(status, text="© swisstopo", style="Dim.TLabel",
                  font=("Segoe UI", 8)).pack(side="right")
        self._coord_lbl = ttk.Label(status, text="", style="Dim.TLabel", font=("Segoe UI", 8))
        self._coord_lbl.pack(side="right", padx=(0, 16))

        c = self._canvas
        c.bind("<Configure>", self._on_resize)
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_drag)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<Motion>", self._on_motion)
        # Mausrad am Fenster binden: Windows liefert es je nach Tk-Version an
        # das Widget mit Fokus statt an jenes unter dem Mauszeiger.
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Escape>", lambda _e: self._on_escape())

        self.transient(parent)
        self.grab_set()
        self.focus_set()

    # ── Koordinaten Canvas <-> LV95 ──

    def _size(self) -> Tuple[int, int]:
        return self._canvas.winfo_width(), self._canvas.winfo_height()

    def _to_px(self, e: float, n: float) -> Tuple[float, float]:
        w, h = self._size()
        return (w / 2 + (e - self._center[0]) / self._res,
                h / 2 - (n - self._center[1]) / self._res)

    def _to_lv95(self, x: float, y: float) -> Tuple[float, float]:
        w, h = self._size()
        return (self._center[0] + (x - w / 2) * self._res,
                self._center[1] - (y - h / 2) * self._res)

    def _view_extent(self) -> Tuple[float, float, float, float]:
        w, h = self._size()
        e0, n1 = self._to_lv95(0, 0)
        e1, n0 = self._to_lv95(w, h)
        return (e0, n0, e1, n1)

    # ── Navigation ──

    def _fit_swiss(self):
        w, h = self._size()
        sw = SWISS_EXTENT_LV95
        self._center = ((sw[0] + sw[2]) / 2, (sw[1] + sw[3]) / 2)
        self._res = max((sw[2] - sw[0]) / max(w, 1), (sw[3] - sw[1]) / max(h, 1))

    def _on_resize(self, _event):
        if self._res is None:
            self._fit_swiss()
        self._redraw()
        self._schedule_fetch()

    def _on_wheel(self, event):
        if self._res is None:
            return
        # Mausposition relativ zur Karte (Ereignis kommt vom Fenster)
        x = event.x_root - self._canvas.winfo_rootx()
        y = event.y_root - self._canvas.winfo_rooty()
        w, h = self._size()
        if not (0 <= x < w and 0 <= y < h):
            return
        factor = 1 / self._ZOOM_STEP if event.delta > 0 else self._ZOOM_STEP
        new_res = min(max(self._res * factor, self._RES_MIN), self._RES_MAX)
        if new_res == self._res:
            return
        # Punkt unter dem Mauszeiger bleibt an Ort
        e, n = self._to_lv95(x, y)
        self._res = new_res
        self._center = (e - (x - w / 2) * new_res, n + (y - h / 2) * new_res)
        self._redraw()
        self._schedule_fetch()

    def _on_press(self, event):
        self._press = (event.x, event.y)
        self._press_center = self._center
        self._press_lv95 = self._to_lv95(event.x, event.y) if self._res else None

    def _on_drag(self, event):
        if self._press is None or self._res is None:
            return
        if self._draw_mode:
            e0, n0 = self._press_lv95
            e1, n1 = self._to_lv95(event.x, event.y)
            self._extent = (min(e0, e1), min(n0, n1), max(e0, e1), max(n0, n1))
        else:
            dx, dy = event.x - self._press[0], event.y - self._press[1]
            self._center = (self._press_center[0] - dx * self._res,
                            self._press_center[1] + dy * self._res)
        self._redraw()

    def _on_release(self, event):
        if self._press is None:
            return
        dx, dy = abs(event.x - self._press[0]), abs(event.y - self._press[1])
        self._press = None
        if self._draw_mode:
            if dx < self._MIN_RECT_PX or dy < self._MIN_RECT_PX:
                self._extent = None   # nur geklickt, nicht aufgezogen
            else:
                self._set_draw_mode(False)
            self._refresh_extent_info()
            self._redraw()
        elif dx or dy:
            self._schedule_fetch()

    def _on_motion(self, event):
        if self._res is not None:
            e, n = self._to_lv95(event.x, event.y)
            self._coord_lbl.config(text=f"E {_fmt_lv95(e)}   N {_fmt_lv95(n)}")

    def _on_escape(self):
        if self._draw_mode:
            self._set_draw_mode(False)
        else:
            self.destroy()

    # ── Rechteck ──

    def _toggle_draw(self):
        self._set_draw_mode(not self._draw_mode)

    def _set_draw_mode(self, on: bool):
        self._draw_mode = on
        self._draw_btn.config(style="Amber.TButton" if on else "TButton")
        self._canvas.config(cursor="crosshair" if on else "fleur")
        if on:
            self._extent_lbl.config(
                text="Extent mit gedrückter linker Maustaste als Rechteck aufziehen (Esc = abbrechen)")
        else:
            self._refresh_extent_info()

    def _clear_extent(self):
        """Löscht das erfasste Rechteck (die Kartenansicht bleibt)."""
        self._extent = None
        self._set_draw_mode(False)
        self._redraw()

    def _refresh_extent_info(self):
        if self._extent:
            self._extent_lbl.config(text="Extent: " + _fmt_extent(self._extent))
            self._search_btn.config(state="normal", style="Green.TButton")
            self._clear_btn.config(state="normal", style="Amber.TButton")
        else:
            self._extent_lbl.config(text=self._NO_EXTENT_TEXT)
            self._search_btn.config(state="disabled", style="TButton")
            self._clear_btn.config(state="disabled", style="TButton")

    def _search(self):
        if not self._extent:
            return
        extent = self._extent
        self.destroy()
        self._on_search(extent)

    # ── Darstellung ──

    def _current_image(self) -> Optional[tk.PhotoImage]:
        """Kartenbild passend zur aktuellen Auflösung. Bis die neue Karte
        geladen ist, dient nach dem Zoomen das alte Bild als ganzzahlig
        vergrösserte/verkleinerte Vorschau (PhotoImage skaliert nur ganzzahlig)."""
        if self._img is None or self._img_view is None:
            return None
        ratio = self._img_view[1] / self._res
        if abs(ratio - 1) < 1e-6:
            return self._img
        if self._preview_ratio is None or abs(self._preview_ratio - ratio) > 1e-6:
            self._preview, self._preview_ratio = None, ratio
            if abs(ratio - 2) < 1e-6:
                self._preview = self._img.zoom(2)
            elif ratio < 1 and abs(1 / ratio - round(1 / ratio)) < 1e-6 and 1 / ratio <= 8:
                self._preview = self._img.subsample(int(round(1 / ratio)))
        return self._preview

    def _redraw(self):
        c = self._canvas
        c.delete("all")
        if self._res is None:
            return
        img = self._current_image()
        if img is not None:
            x, y = self._to_px(*self._img_view[0])
            c.create_image(x, y, image=img, anchor="center")
        else:
            w, h = self._size()
            c.create_text(w / 2, h / 2, text="Landeskarte lädt …",
                          fill=self._T["fg_dim"], font=("Segoe UI", 10))
        if self._extent:
            e0, n0, e1, n1 = self._extent
            x0, y0 = self._to_px(e0, n1)
            x1, y1 = self._to_px(e1, n0)
            c.create_rectangle(x0, y0, x1, y1, outline=self._RECT_COLOR, width=2)

    def _schedule_fetch(self):
        if self._fetch_job is not None:
            self.after_cancel(self._fetch_job)
        self._fetch_job = self.after(self._FETCH_DELAY_MS, self._fetch)

    def _fetch(self):
        self._fetch_job = None
        w, h = self._size()
        if self._res is None or w < 10 or h < 10:
            return
        self._fetch_gen += 1
        args = (self._fetch_gen, self._view_extent(), w, h, self._center, self._res)
        threading.Thread(target=self._worker_fetch, args=args, daemon=True).start()

    def _worker_fetch(self, gen, extent, w, h, center, res):
        # Nur HTTP im Thread; das PhotoImage entsteht im GUI-Thread (Tk ist
        # nicht thread-safe).
        try:
            data, err = fetch_basemap_png(extent, w, h), None
        except Exception as exc:
            data, err = None, exc
        try:
            self.after(0, lambda: self._show_map(gen, data, err, center, res))
        except (RuntimeError, tk.TclError):
            pass  # Fenster bzw. GUI inzwischen geschlossen

    def _show_map(self, gen, data, err, center, res):
        try:
            if not self.winfo_exists() or gen != self._fetch_gen:
                return  # Fenster zu oder inzwischen weiter navigiert
        except tk.TclError:
            return
        if err is not None:
            self._coord_lbl.config(text=f"Landeskarte nicht geladen: {err}")
            return
        try:
            img = tk.PhotoImage(master=self, data=base64.b64encode(data).decode("ascii"))
        except tk.TclError as exc:
            self._coord_lbl.config(text=f"Landeskarte nicht lesbar: {exc}")
            return
        self._img, self._img_view = img, (center, res)
        self._preview, self._preview_ratio = None, None
        self._redraw()


# ─── Haupt-Applikation ────────────────────────────────────────────────────────

class StacMonitorApp(tk.Tk):

    _COLS      = ("sel", "area", "status", "typ", "groesse", "geaendert")
    _COL_HEADS = {"#0": "Item / Asset",
                  "sel": "Auswahl", "area": "Area", "status": "Status", "typ": "Typ / Ext.",
                  "groesse": "Grösse", "geaendert": "Geändert"}
    # Pfeil im Spaltenkopf der aktiven Sortierspalte (Key: absteigend?)
    _SORT_ARROW = {True: "  ▼", False: "  ▲"}
    _COL_W     = {"sel": 90, "area": 180, "status": 100, "typ": 90,
                  "groesse": 90, "geaendert": 105}


    _CHK_ON      = "⬤"
    _CHK_OFF     = "◯"
    _CHK_PARTIAL = "◐"

    _LOAD_BTN_LABEL    = "ITEM-Liste laden"
    _RELOAD_BTN_LABEL  = "ITEM-Liste aktualisieren"
    _SPINNER_FRAMES    = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    _SHOW_FAULTY_BTN_LABEL   = "Fehlerhafte anzeigen"
    _SHOW_NO_THUMB_BTN_LABEL = "ITEMs ohne Thumbnail"
    _SHOW_ONLY_THUMB_BTN_LABEL = "ITEMs only with Thumbnail"
    _SHOW_NO_DESC_BTN_LABEL    = "Assets ohne Description"
    _SHOW_ALL_BTN_LABEL      = "Alle Assets wieder anzeigen"
    _ASSET_DOWNLOAD_BTN_LABEL = "Asset-Download"
    _HREF_LINKS_BTN_LABEL     = "Asset-href-Links"

    _SELECT_ALL_BTN_LABEL   = "Alles auswählen"
    _DESELECT_ALL_BTN_LABEL = "Alles abwählen"
    _COLLAPSE_ALL_BTN_LABEL = "Alle einklappen"
    _EXPAND_ALL_BTN_LABEL   = "Alle aufklappen"
    _EXTENT_BTN_LABEL       = "Area Extent wählen"
    _EXTENT_CLEAR_BTN_LABEL = "Aktuellen Extent aufheben"
    _VIEWER_WIN_BTN_LABEL      = "GUI Viewer öffnen"
    _VIEWER_DESELECT_BTN_LABEL = "Viewer: nur 1 Asset – abwählen"
    # Items mit dieser Zeichenfolge im Namen (Tagesübersicht-Items mit
    # KML-Platzhalter, feste Zeit 23:59:59 – siehe stac_api._KML_DAILY_SUFFIX)
    # haben planmässig nie ein Thumbnail und sind im "ITEMs ohne Thumbnail"-
    # Filter deshalb keine echten Kandidaten.
    _NO_THUMB_EXCLUDE_SUBSTR = "23595900"

    def __init__(self):
        super().__init__()
        self.title("STAC Monitor  —  ch.swisstopo.spezialbefliegungen")
        self.minsize(1040, 720)
        # Standardgrösse bewusst höher als minsize: die Item/Asset-Liste (Kernstück
        # der App) soll ohne manuelles Vergrössern schon genug Zeilen zeigen. Breite
        # bleibt knapp, damit rechts weiterhin Platz für das angedockte Viewer-Fenster
        # bleibt (siehe _reposition_viewer_window).
        try:
            screen_h = self.winfo_screenheight()
            win_h = max(760, min(screen_h - 80, 1000))
            self.geometry(f"1040x{win_h}")
        except tk.TclError:
            pass

        self._dark: bool = True
        # API-Basis der zuletzt geladenen Item-Liste (wird in _load gesetzt,
        # damit Worker-Threads nicht auf die Tk-Variable zugreifen müssen)
        self._base_url: str = ""

        self._all_items: List[Dict] = []
        self._visible_items: List[Dict] = []
        self._items_loaded_once: bool = False
        # Items werden beim (Neu-)Aufbau des Baums immer aufgeklappt eingefügt
        # (siehe _populate_tree) – der Toggle-Button startet daher synchron
        # dazu im Zustand "expanded".
        self._all_expanded: bool = True

        # Sortierung per Klick auf einen Spaltenkopf. None = Standardreihenfolge
        # (Aufnahmedatum absteigend, Assets alphabetisch, siehe _populate_tree).
        # Bleibt über Filterwechsel und Neuladen hinweg erhalten.
        self._sort_col: Optional[str] = None
        self._sort_desc: bool = True
        # Item-Knoten in Standardreihenfolge – Ausgangsbasis jeder Sortierung,
        # damit gleichwertige Einträge stets in derselben Folge erscheinen.
        self._item_order: List[str] = []

        # Baum-Metadaten: tree_iid → dict mit kind/item_id/asset_key/href/item
        self._nodes: Dict[str, Dict] = {}
        # Prüfergebnisse: {item_id: {asset_key: {status, size_bytes, last_modified}}}
        self._asset_info: Dict[str, Dict[str, Dict]] = {}
        # Export-Auswahl je Asset-Knoten (tree_iid → bool). Fehlender Eintrag = nicht gewählt.
        self._checked: Dict[str, bool] = {}
        # Wird nach dem ersten "Assets prüfen (HEAD)"-Lauf True -> schaltet den
        # "Nur Fehler-Assets anzeigen"-Filter frei.
        self._assets_checked_once: bool = False
        # Toggle für "ITEMs ohne Thumbnail" (nur bei Auftragstyp RAM sichtbar,
        # analog zum STAC/GDWH Deleting-Tool)
        self._show_no_thumb_only: bool = False
        # Toggle für "ITEMs only with Thumbnail" (Items mit genau 1 Asset,
        # das ein Thumbnail ist – analog zum STAC/GDWH Deleting-Tool)
        self._show_only_thumb: bool = False
        # Toggle für "Assets ohne Description" – Zulieferung für
        # topo-STACassetEditor (reine href-Liste via "Asset-Download")
        self._show_no_desc: bool = False
        # Räumlicher Filter: Rechteck (E_min, N_min, E_max, N_max) in LV95 aus
        # dem ExtentDialog, None = kein Extent-Filter. Bleibt beim Neuladen
        # erhalten (wie Jahr/Area). _extent_cache hält die Treffer bis sich
        # Item-Liste oder Extent ändern (siehe _extent_item_ids).
        self._extent: Optional[Tuple[float, float, float, float]] = None
        self._extent_cache: Optional[Tuple] = None

        # Lade-Spinner im "ITEM-Liste laden"-Button
        self._spinner_job: Optional[str] = None
        self._spinner_idx: int = 0

        # Generische Spinner für weitere Buttons (Key: Button-Widget, Value:
        # dict mit idx/after_id/label) – unabhängig vom Lade-Spinner oben,
        # da mehrere Buttons gleichzeitig "busy" sein können.
        self._btn_spinners: Dict[ttk.Button, Dict] = {}

        # Angedocktes Viewer-Fenster (Chrome im App-Modus, rechts neben dem
        # Hauptfenster) – Prozess/Fensterhandle des aktuell offenen Viewers.
        self._viewer_proc: Optional[subprocess.Popen] = None
        self._viewer_hwnd: Optional[int] = None
        self._viewer_shown_key: Optional[Tuple[str, str]] = None
        self._viewer_profile_dir: Optional[str] = None
        self._reposition_job: Optional[str] = None
        # Lokaler HTTP-Server für den Punktwolken-Viewer (COPC); startet erst
        # beim ersten Öffnen einer Punktwolke.
        self._viewer_server: Optional[ViewerServer] = None

        self._build_ui()
        self._apply_theme(True)

        self.bind("<Configure>", self._on_main_window_configure)
        self.protocol("WM_DELETE_WINDOW", self._on_app_close)

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        # Header
        self._hdr = tk.Frame(self, height=52)
        self._hdr.pack(fill="x")
        self._hdr.pack_propagate(False)
        self._hdr_lbl = tk.Label(
            self._hdr,
            text="  STAC Monitor  —  ch.swisstopo.spezialbefliegungen  [read-only]",
            font=("Segoe UI", 13, "bold"),
        )
        self._hdr_lbl.pack(side="left", padx=16, pady=10)
        self._theme_btn = tk.Button(
            self._hdr, text="Hell", relief="flat", borderwidth=0,
            font=("Segoe UI", 9), cursor="hand2", padx=10, pady=4,
            command=self._toggle_theme,
        )
        self._theme_btn.pack(side="right", padx=12)

        # Log-Frame VOR dem Notebook packen (side="bottom"): so reserviert das
        # Pack-Layout dessen feste Höhe zuerst, statt dass das Notebook
        # (expand=True) bei fixer Fensterhöhe den gesamten Rest beansprucht
        # und den Log-Bereich verdrängt.
        log_parent = ttk.Frame(self)
        log_parent.pack(side="bottom", fill="x", padx=12, pady=(0, 8))
        self._build_log(log_parent)

        self._nb = ttk.Notebook(self)
        self._nb.pack(fill="both", expand=True, padx=12, pady=(8, 4))

        stac_tab = ttk.Frame(self._nb)
        self._nb.add(stac_tab, text="STAC")
        self._build_environment(stac_tab)
        self._build_filters(stac_tab)
        # STAC-Funktionen + Stats-Zeile unterhalb der Liste, aber (wie der
        # Log-Frame oben) VOR der expandierenden Liste gepackt (side="bottom"):
        # so reservieren sie zuerst ihre feste Höhe von unten, statt dass die
        # Liste (expand=True) bei fixer Fensterhöhe den gesamten Rest
        # beansprucht und sie verdrängt. Pack-Reihenfolge unter mehreren
        # side="bottom"-Widgets bestimmt die visuelle Reihenfolge von unten
        # nach oben – zuerst gepackt landet ganz unten.
        self._build_stac_functions(stac_tab)
        self._build_stats(stac_tab)
        self._build_tree(stac_tab)

    def _build_environment(self, parent):
        sec = ttk.LabelFrame(parent, text="1   Umgebung",
                             padding=8, style="Section.TLabelframe")
        sec.pack(fill="x", pady=(0, 4))

        # Zeile 1: Umgebungswahl. Zeile 2: "ITEM-Liste laden" direkt darunter
        # + "STAC Browser öffnen". Die URL steht nicht separat da – "STAC
        # Browser öffnen" verlinkt ohnehin dorthin.
        row1 = ttk.Frame(sec)
        row1.pack(side="top", anchor="w")

        ttk.Label(row1, text="Umgebung:").pack(side="left", padx=(0, 6))
        self._env_var = tk.StringVar(value="PROD")
        for env in ("INT", "PROD"):
            ttk.Radiobutton(row1, text=env, variable=self._env_var, value=env,
                            command=self._on_env_change).pack(side="left", padx=4)

        row2 = ttk.Frame(sec)
        row2.pack(side="top", anchor="w", pady=(6, 0))

        self._load_btn = ttk.Button(
            row2, text=self._LOAD_BTN_LABEL, command=self._load,
            style="AmberBold.TButton")
        self._load_btn.pack(side="left", padx=(0, 6))

        ttk.Button(row2, text="STAC Browser öffnen",
                   command=self._open_stac_browser).pack(side="left")

    def _build_filters(self, parent):
        sec = ttk.LabelFrame(parent, text="2   Filter",
                             padding=8, style="Section.TLabelframe")
        sec.pack(fill="x", pady=(0, 4))
        sec.columnconfigure(4, weight=1)

        # Auftragstyp
        ttk.Label(sec, text="Auftragstyp:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        # Default "Alle" (leeres Suchpräfix) – sonst erster Eintrag als Fallback.
        default_typ = "Alle" if "Alle" in AUFTRAGSTYPEN else next(iter(AUFTRAGSTYPEN))
        self._auftragstyp_var = tk.StringVar(value=default_typ)
        col = 1
        for typ in AUFTRAGSTYPEN:
            ttk.Radiobutton(sec, text=typ, variable=self._auftragstyp_var, value=typ,
                            command=self._on_auftragstyp_change).grid(
                row=0, column=col, sticky="w", padx=(0, 12))
            col += 1

        # Jahr und Area je in einer eigenen Zeile: Jahr-Hinweis und Extent-
        # Button hätten nebeneinander in der Mindestbreite (1040 px) keinen
        # Platz. Der Rest jeder Zeile ist ein Frame über die Spalten 1–4, damit
        # er die Grid-Spalten nicht verbreitert (sonst rücken die Auftragstyp-
        # Radiobuttons auseinander).
        ttk.Label(sec, text="Jahr:").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        year_row = ttk.Frame(sec)
        year_row.grid(row=1, column=1, columnspan=4, sticky="w", pady=(6, 0))
        # Ein Jahr ("2025") oder ein Zeitraum ("2021-2025"), siehe _parse_year_filter
        self._year_var = tk.StringVar()
        self._year_var.trace_add("write", lambda *_: self._apply_filters())
        ttk.Entry(year_row, textvariable=self._year_var, width=11).pack(side="left")
        ttk.Label(year_row, text='Zeitraum "Jahr-Jahr" möglich',
                  font=("Segoe UI", 8), style="Dim.TLabel").pack(side="left", padx=(8, 0))

        ttk.Label(sec, text="Area:").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        area_row = ttk.Frame(sec)
        area_row.grid(row=2, column=1, columnspan=4, sticky="w", pady=(6, 0))
        self._area_var = tk.StringVar()
        self._area_var.trace_add("write", lambda *_: self._apply_filters())
        ttk.Entry(area_row, textvariable=self._area_var, width=20).pack(side="left")
        # Räumlicher Filter per Rechteck auf der Landeskarte (Toggle: aktiv
        # amber "Aktuellen Extent aufheben", siehe _on_extent_btn)
        self._extent_btn = ttk.Button(
            area_row, text=self._EXTENT_BTN_LABEL, command=self._on_extent_btn)
        self._extent_btn.pack(side="left", padx=(8, 0))

        # Item-ID / Suche (eigene Zeile)
        ttk.Label(sec, text="Item-ID / Suche:").grid(
            row=3, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        self._search_var = tk.StringVar()
        self._search_var.trace_add("write", lambda *_: self._apply_filters())
        ttk.Entry(sec, textvariable=self._search_var, width=34).grid(
            row=3, column=1, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(sec, text="Teilstring genügt  (für direkten Abruf: vollständige ID)",
                  font=("Segoe UI", 8), style="Dim.TLabel").grid(
            row=3, column=3, sticky="w", padx=(8, 0), pady=(6, 0))

        # Suchfeld gleich mit dem Default-Auftragstyp vorbefüllen (Radiobutton-Command
        # feuert sonst erst bei einem tatsächlichen Klick, nicht bei der Vorauswahl).
        self._on_auftragstyp_change()

        # Asset-Key (analog topo-STACdelete)
        ttk.Label(sec, text="Asset-Key:").grid(
            row=4, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        self._asset_filter_var = tk.StringVar()
        self._asset_filter_var.trace_add("write", lambda *_: self._apply_filters())
        ttk.Entry(sec, textvariable=self._asset_filter_var, width=34).grid(
            row=4, column=1, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(sec, text='Teilstring im Key oder Dateinamen, z.B. "nrgb" oder "16bit"',
                  font=("Segoe UI", 8), style="Dim.TLabel").grid(
            row=4, column=3, sticky="w", padx=(8, 0), pady=(6, 0))

        # Dateiendung
        ttk.Label(sec, text="Dateiendung:").grid(row=5, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        ext_frame = ttk.Frame(sec)
        ext_frame.grid(row=5, column=1, columnspan=4, sticky="w", pady=(6, 0))
        self._ext_vars: List[Tuple[tk.BooleanVar, List[str]]] = []
        for label, exts in EXT_PRESETS:
            var = tk.BooleanVar(value=False)
            var.trace_add("write", lambda *_: self._apply_filters())
            self._ext_vars.append((var, exts))
            ttk.Checkbutton(ext_frame, text=label, variable=var).pack(side="left", padx=(0, 10))

    def _build_stac_functions(self, parent):
        # Kompaktes 2-zeiliges Toolbar-Layout statt einer eigenen Zeile pro
        # Funktionsgruppe: gibt der Item/Asset-Liste darunter deutlich mehr
        # vertikalen Platz. Gruppen bleiben durch eine kleine, dezente
        # Beschriftung + Trennlinie erkennbar.
        sec = ttk.LabelFrame(parent, text="STAC-Funktionen",
                             padding=(8, 4), style="Section.TLabelframe")
        sec.pack(side="bottom", fill="x", pady=(4, 0))

        _hdr_font = ("Segoe UI", 7, "bold")

        bar_top = ttk.Frame(sec)
        bar_top.pack(side="top", anchor="w", fill="x")
        bar_bottom = ttk.Frame(sec)
        bar_bottom.pack(side="top", anchor="w", fill="x", pady=(6, 0))

        def _group(bar, caption):
            grp = ttk.Frame(bar)
            grp.pack(side="left", anchor="n", padx=(0, 10))
            ttk.Label(grp, text=caption, font=_hdr_font,
                      style="Accent.TLabel").pack(side="top", anchor="w")
            row = ttk.Frame(grp)
            row.pack(side="top", anchor="w", pady=(1, 0))
            return row

        def _sep(bar):
            ttk.Separator(bar, orient="vertical").pack(
                side="left", fill="y", padx=(0, 10))

        # ── Zeile 1: Quality Check | Export ─────────────────────────────────
        row1 = _group(bar_top, "Quality Check")

        self._check_btn = ttk.Button(
            row1, text="Assets prüfen  (HEAD)", command=self._check_assets,
            state="disabled")
        self._check_btn.pack(side="left")

        self._show_faulty_btn = ttk.Button(
            row1, text=self._SHOW_FAULTY_BTN_LABEL,
            command=self._toggle_faulty_filter, state="disabled")
        self._show_faulty_btn.pack(side="left", padx=(4, 0))
        # Text-Sync mit self._error_filter_var (existiert erst nach
        # _build_tree()) wird dort verdrahtet, siehe _build_tree().

        # Nur bei Auftragstyp RAM relevant (Thumbnail-Pflicht) – wird erst
        # sichtbar gepackt, wenn AUFTRAGSTYPEN[...] == "ram" ist, siehe
        # _update_no_thumb_btn_visibility(). pack(after=...) dort hält die
        # Position stets direkt hinter "Fehlerhafte anzeigen", unabhängig
        # davon, ob "ITEMs only with Thumbnail" bereits gepackt ist.
        self._show_no_thumb_btn = ttk.Button(
            row1, text=self._SHOW_NO_THUMB_BTN_LABEL,
            command=self._toggle_no_thumb_filter, state="disabled")
        self._update_no_thumb_btn_visibility()

        self._show_only_thumb_btn = ttk.Button(
            row1, text=self._SHOW_ONLY_THUMB_BTN_LABEL,
            command=self._toggle_only_thumb_filter, state="disabled")
        self._show_only_thumb_btn.pack(side="left", padx=(4, 0))

        self._show_no_desc_btn = ttk.Button(
            row1, text=self._SHOW_NO_DESC_BTN_LABEL,
            command=self._toggle_no_desc_filter, state="disabled")
        self._show_no_desc_btn.pack(side="left", padx=(4, 0))

        # ── Zeile 2: Export Links | direkter Download | ASSET Viewer ────────
        row2 = _group(bar_bottom, "Export Links")

        self._export_links_btn = ttk.Button(
            row2, text="STAC-Browser",
            command=self._export_stac_browser_links, state="disabled")
        self._export_links_btn.pack(side="left", padx=(0, 4))

        self._export_stac_btn = ttk.Button(
            row2, text="STAC-JSON",
            command=self._export_stac_json, state="disabled")
        self._export_stac_btn.pack(side="left", padx=(0, 4))

        self._create_links_btn = ttk.Button(
            row2, text=self._ASSET_DOWNLOAD_BTN_LABEL,
            command=self._create_download_links, state="disabled")
        self._create_links_btn.pack(side="left")

        _sep(bar_bottom)
        row_dl = _group(bar_bottom, "direkter Download")

        self._download_btn = ttk.Button(
            row_dl, text="Download Assets",
            command=self._download_assets, state="disabled")
        self._download_btn.pack(side="left")

        _sep(bar_bottom)
        row3 = _group(bar_bottom, "ASSET Viewer")

        self._map_viewer_btn = ttk.Button(
            row3, text="Link auf Kartenviewer",
            command=self._open_map_viewer, state="disabled")
        self._map_viewer_btn.pack(side="left", padx=(0, 4))

        self._viewer_win_btn = ttk.Button(
            row3, text=self._VIEWER_WIN_BTN_LABEL,
            command=self._on_viewer_win_btn, state="disabled")
        self._viewer_win_btn.pack(side="left")

    def _build_tree(self, parent):
        frame = ttk.LabelFrame(parent, text="3   Items & Assets",
                               padding=4, style="Section.TLabelframe")
        frame.pack(fill="both", expand=True, pady=(0, 4))
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)

        toolbar = ttk.Frame(frame)
        toolbar.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))

        # "Alle auswählen"/"Alles abwählen" und "Alle aufklappen"/"Alle
        # einklappen" sind je ein einzelner Toggle-Button (Text + Amber-Stil
        # wechseln je nach aktuellem Zustand) statt zwei Buttons pro Aktion –
        # spart Platz. ("ITEM-Liste laden" sitzt in Abschnitt 1, siehe
        # _build_environment.)
        toggle_row = ttk.Frame(toolbar)
        toggle_row.pack(side="top", anchor="w")

        _btn_w = 18

        self._select_toggle_btn = ttk.Button(
            toggle_row, text=self._SELECT_ALL_BTN_LABEL,
            command=self._toggle_select_all, state="disabled", width=_btn_w)
        self._select_toggle_btn.pack(side="left", padx=(0, 4))

        self._expand_toggle_btn = ttk.Button(
            toggle_row, text=self._COLLAPSE_ALL_BTN_LABEL,
            command=self._toggle_expand_all, state="disabled", width=_btn_w)
        self._expand_toggle_btn.pack(side="left")

        # Eigene Checkbox "Assets mit ERRORs anzeigen" entfernt – redundant
        # zum Button "Fehlerhafte anzeigen" (STAC-Funktionen), der dieselbe
        # Variable steuert.
        self._error_filter_var = tk.BooleanVar(value=False)
        # Hält Text und Stil von self._show_faulty_btn (STAC-Funktionen,
        # "Assets prüfen") synchron mit dem Filterzustand.
        self._error_filter_var.trace_add("write", lambda *_: self._sync_faulty_btn())

        self._tree = ttk.Treeview(
            # "extended": Zeilen markieren wie im Windows Explorer (Klick,
            # Ctrl+Klick = hinzufügen/entfernen, Shift+Klick = Bereich). Ein
            # Klick auf den Auswahl-Kreis einer markierten Zeile wählt alle
            # markierten Zeilen aus (siehe _on_tree_click).
            frame, columns=self._COLS, show="tree headings", selectmode="extended")

        self._tree.column("#0", width=620, minwidth=500, stretch=False)
        for col in self._COLS:
            self._tree.column(col, width=self._COL_W[col],
                              minwidth=55, stretch=False, anchor="center")
        # Spaltenköpfe sind klickbar -> Sortierung (siehe _on_heading_click)
        for col in ("#0",) + self._COLS:
            self._tree.heading(col, text=self._COL_HEADS[col],
                               command=lambda c=col: self._on_heading_click(c))

        vsb = ttk.Scrollbar(frame, orient="vertical",   command=self._tree.yview)
        hsb = ttk.Scrollbar(frame, orient="horizontal", command=self._tree.xview)
        self._tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        self._tree.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")

        self._ctx = tk.Menu(self, tearoff=0)
        self._tree.bind("<Button-3>",  self._on_right_click)
        self._tree.bind("<Double-1>",  self._on_double_click)
        self._tree.bind("<Button-1>",  self._on_tree_click)

    def _build_stats(self, parent):
        self._stats_outer = tk.Frame(parent)
        self._stats_outer.pack(side="bottom", fill="x", pady=(0, 2))
        self._stats_lbl = tk.Label(
            self._stats_outer, text="Keine Daten geladen.",
            font=("Segoe UI", 9), anchor="w")
        self._stats_lbl.pack(side="left", padx=4)

    def _build_log(self, parent):
        # Log ist standardmässig eingeklappt (zeigt nur die letzte Meldung) –
        # der Inhalt ist meist nur "verbunden" / "N Assets geladen" und
        # braucht nicht dauerhaft Platz. Bei Bedarf per Klick aufklappbar.
        frm = ttk.LabelFrame(parent, text="Log",
                              padding=4, style="Section.TLabelframe")
        frm.pack(fill="x")

        header = ttk.Frame(frm)
        header.pack(fill="x")

        self._log_expanded = False
        self._log_toggle_btn = ttk.Button(
            header, text="▸ Details einblenden", width=22,
            command=self._toggle_log)
        self._log_toggle_btn.pack(side="left")

        self._log_preview_lbl = ttk.Label(
            header, text="Bereit.", style="Dim.TLabel",
            font=("Segoe UI", 8, "italic"))
        self._log_preview_lbl.pack(side="left", padx=(10, 0))

        self._log_body = ttk.Frame(frm)
        self._log = scrolledtext.ScrolledText(
            self._log_body, height=6, state="disabled",
            font=("Cascadia Mono", 8), wrap="word")
        self._log.pack(fill="both")

    def _toggle_log(self):
        self._log_expanded = not self._log_expanded
        if self._log_expanded:
            self._log_body.pack(fill="both", pady=(4, 0))
            self._log_toggle_btn.config(text="▾ Details ausblenden")
        else:
            self._log_body.pack_forget()
            self._log_toggle_btn.config(text="▸ Details einblenden")

    # ── Theme ─────────────────────────────────────────────────────────────────

    def _toggle_theme(self):
        self._apply_theme(not self._dark)

    def _apply_theme(self, dark: bool):
        self._dark = dark
        T = DARK if dark else LIGHT

        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".",
            background=T["panel"], foreground=T["fg"],
            fieldbackground=T["input"],
            selectbackground=T["sel_bg"], selectforeground=T["sel_fg"],
            bordercolor=T["sep"], lightcolor=T["panel"], darkcolor=T["sep"],
            insertcolor=T["fg"], troughcolor=T["root"])
        s.configure("TFrame",    background=T["panel"])
        s.configure("TNotebook",
            background=T["panel"], bordercolor=T["sep"], tabmargins=(2, 4, 2, 0))
        s.configure("TNotebook.Tab",
            background=T["btn"], foreground=T["fg_dim"],
            bordercolor=T["sep"], padding=(12, 5), font=("Segoe UI", 9))
        s.map("TNotebook.Tab",
            background=[("selected", T["panel"]), ("active", T["btn_hover"])],
            foreground=[("selected", T["accent"]), ("active", T["fg"])],
            padding=[("selected", (16, 8)), ("!selected", (12, 5))],
            font=[("selected", ("Segoe UI", 9, "bold"))],
            expand=[("selected", (1, 1, 1, 0))])
        s.configure("TLabelframe",
            background=T["panel"], bordercolor=T["sep"])
        s.configure("TLabelframe.Label",
            background=T["panel"], foreground=T["fg"], font=("Segoe UI", 9, "bold"))
        s.configure("Section.TLabelframe",
            background=T["panel"], bordercolor=T["sep"])
        s.configure("Section.TLabelframe.Label",
            background=T["panel"], foreground=T["accent"], font=("Segoe UI", 10, "bold"))
        s.configure("TLabel",    background=T["panel"], foreground=T["fg"])
        s.configure("Dim.TLabel", background=T["panel"], foreground=T["fg_dim"])
        s.configure("Accent.TLabel", background=T["panel"], foreground=T["accent"])
        s.configure("TButton",
            background=T["btn"], foreground=T["fg"],
            bordercolor=T["sep"], relief="flat", padding=(8, 4), focuscolor=T["panel"])
        s.map("TButton",
            background=[("active", T["btn_hover"]), ("pressed", T["sep"])],
            foreground=[("active", T["fg"])],
            relief=[("pressed", "flat")])
        s.configure("Amber.TButton",
            background=T["btn"], foreground=T["warn"],
            bordercolor=T["sep"], relief="flat", padding=(8, 4), focuscolor=T["panel"])
        s.map("Amber.TButton",
            background=[("active", T["btn_hover"]), ("pressed", T["sep"])],
            foreground=[("active", T["warn"])],
            relief=[("pressed", "flat")])
        s.configure("AmberBold.TButton",
            background=T["btn"], foreground=T["warn"],
            bordercolor=T["sep"], relief="flat", padding=(8, 4), focuscolor=T["panel"],
            font=("Segoe UI", 9, "bold"))
        s.map("AmberBold.TButton",
            background=[("active", T["btn_hover"]), ("pressed", T["sep"])],
            foreground=[("active", T["warn"])],
            relief=[("pressed", "flat")])
        s.configure("Green.TButton",
            background=T["btn"], foreground=T["ok"],
            bordercolor=T["sep"], relief="flat", padding=(8, 4), focuscolor=T["panel"])
        s.map("Green.TButton",
            background=[("disabled", T["btn"]), ("active", T["btn_hover"]), ("pressed", T["sep"])],
            foreground=[("disabled", T["fg_dim"]), ("active", T["ok"])],
            relief=[("pressed", "flat")])
        # Rot = nach der HEAD-Prüfung liegen fehlerhafte Assets vor (siehe
        # _refresh_faulty_btn_style). Im disabled-Zustand bewusst gedimmt,
        # damit ein noch nicht nutzbarer Button nicht alarmiert.
        s.configure("Red.TButton",
            background=T["btn"], foreground=T["err"],
            bordercolor=T["sep"], relief="flat", padding=(8, 4), focuscolor=T["panel"])
        s.map("Red.TButton",
            background=[("disabled", T["btn"]), ("active", T["btn_hover"]), ("pressed", T["sep"])],
            foreground=[("disabled", T["fg_dim"]), ("active", T["err"])],
            relief=[("pressed", "flat")])
        s.configure("TRadiobutton",
            background=T["panel"], foreground=T["fg"], focuscolor=T["panel"])
        s.map("TRadiobutton",
            background=[("active", T["panel"])], foreground=[("active", T["fg"])])
        s.configure("TCheckbutton",
            background=T["panel"], foreground=T["fg"], focuscolor=T["panel"])
        s.map("TCheckbutton",
            background=[("active", T["panel"])], foreground=[("active", T["fg"])])
        s.configure("TEntry",
            fieldbackground=T["input"], foreground=T["fg"],
            bordercolor=T["sep"], insertcolor=T["fg"],
            selectbackground=T["sel_bg"], selectforeground=T["sel_fg"])
        s.configure("TCombobox",
            fieldbackground=T["input"], background=T["btn"], foreground=T["fg"],
            arrowcolor=T["fg"], bordercolor=T["sep"], insertcolor=T["fg"],
            selectbackground=T["sel_bg"], selectforeground=T["sel_fg"])
        s.map("TCombobox",
            fieldbackground=[("readonly", T["input"]), ("disabled", T["panel"])],
            foreground=[("readonly", T["fg"]), ("disabled", T["fg_dim"])],
            background=[("readonly", T["btn"]), ("active", T["btn_hover"])],
            arrowcolor=[("disabled", T["fg_dim"])])
        # Popdown-Listbox der Combobox ist ein natives Tk-Widget, nicht per
        # ttk.Style themebar – daher über die Option-Datenbank einfärben.
        self.option_add("*TCombobox*Listbox.background", T["input"])
        self.option_add("*TCombobox*Listbox.foreground", T["fg"])
        self.option_add("*TCombobox*Listbox.selectBackground", T["sel_bg"])
        self.option_add("*TCombobox*Listbox.selectForeground", T["sel_fg"])
        s.configure("Vertical.TScrollbar",
            background=T["btn"], troughcolor=T["root"],
            bordercolor=T["sep"], arrowcolor=T["fg"])
        s.configure("Horizontal.TScrollbar",
            background=T["btn"], troughcolor=T["root"],
            bordercolor=T["sep"], arrowcolor=T["fg"])
        s.configure("Treeview",
            background=T["list"], foreground=T["fg"],
            fieldbackground=T["list"], rowheight=22, bordercolor=T["sep"])
        s.configure("Treeview.Heading",
            background=T["btn"], foreground=T["fg"],
            relief="flat", padding=(4, 4))
        s.map("Treeview",
            background=[("selected", T["sel_bg"])],
            foreground=[("selected", T["sel_fg"])])
        s.map("Treeview.Heading",
            background=[("active", T["btn_hover"])])

        self._tree.tag_configure("item",
            foreground=T["tree_item"], font=("Segoe UI", 9, "bold"))
        # Amber (bestehende warn-Akzentfarbe), sobald vollständig ausgewählt –
        # bei Assets nur solange noch kein HTTP-Prüfergebnis vorliegt, damit die
        # aussagekräftigere ok/err/warn-Statusfarbe nach der Prüfung erhalten bleibt.
        self._tree.tag_configure("item_selected",
            foreground=T["tree_warn"], font=("Segoe UI", 9, "bold"))
        self._tree.tag_configure("asset_selected", foreground=T["tree_warn"])
        self._tree.tag_configure("asset_ok",   foreground=T["tree_ok"])
        self._tree.tag_configure("asset_err",  foreground=T["tree_err"])
        self._tree.tag_configure("asset_warn", foreground=T["tree_warn"])
        self._tree.tag_configure("asset_dim",  foreground=T["tree_dim"])

        self.configure(bg=T["root"])
        self._hdr.configure(bg=T["hdr_bg"])
        self._hdr_lbl.configure(bg=T["hdr_bg"], fg=T["hdr_fg"])
        self._theme_btn.configure(
            bg=T["hdr_bg"], fg=T["hdr_fg"],
            activebackground=T["btn"], activeforeground=T["fg"],
            text="Hell" if dark else "Dark")
        self._log.configure(bg=T["log_bg"], fg=T["log_fg"],
                             insertbackground=T["log_fg"])
        self._stats_outer.configure(bg=T["panel"])
        self._stats_lbl.configure(bg=T["panel"], fg=T["fg_dim"])
        self._ctx.configure(
            bg=T["btn"], fg=T["fg"],
            activebackground=T["sel_bg"], activeforeground=T["sel_fg"])

        self._set_titlebar_dark(dark)
        self._sync_viewer_theme()

    def _set_titlebar_dark(self, dark: bool):
        if not self.winfo_ismapped():
            self.after(50, lambda: self._set_titlebar_dark(dark))
            return
        try:
            hwnd  = int(self.wm_frame(), 16)
            value = ctypes.c_int(1 if dark else 0)
            for attr in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                        hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                    break
            ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)
        except Exception:
            pass

    # ── Event Handler ─────────────────────────────────────────────────────────

    def _on_env_change(self):
        # Geladene Liste gehört zur alten Umgebung -> wieder "laden" statt "aktualisieren"
        self._items_loaded_once = False
        self._load_btn.configure(text=self._LOAD_BTN_LABEL, style="AmberBold.TButton")

    def _open_stac_browser(self, item_id: Optional[str] = None):
        url = browser_url(self._env_var.get(), item_id)
        webbrowser.open(url)
        self.clipboard_clear()
        self.clipboard_append(url)
        self._log_write(f"[STAC Browser] geöffnet & kopiert: {url}\n")

    def _on_auftragstyp_change(self):
        typ     = self._auftragstyp_var.get()
        suggest = AUFTRAGSTYPEN[typ]
        known   = set(AUFTRAGSTYPEN.values())
        cur     = self._search_var.get().strip()
        if not cur or cur in known:
            self._search_var.set(suggest)
        # Erster Aufruf kommt aus _build_filters(), BEVOR _build_stac_functions()
        # den Button überhaupt erzeugt hat – dort wird die Sichtbarkeit separat
        # gesetzt, hier nur bei echten (späteren) Auftragstyp-Wechseln nötig.
        if hasattr(self, "_show_no_thumb_btn"):
            self._update_no_thumb_btn_visibility()

    def _update_no_thumb_btn_visibility(self):
        """'ITEMs ohne Thumbnail' ergibt nur bei RAM (Thumbnail-Pflicht) Sinn –
        Button nur dort einblenden. Beim Wegschalten von RAM wird ein aktiver
        Filter automatisch zurückgesetzt (sonst bliebe die Ansicht unsichtbar
        gefiltert hängen)."""
        # winfo_manager() statt winfo_ismapped(): Letzteres hängt zusätzlich
        # davon ab, ob das Fenster gerade tatsächlich auf dem Bildschirm
        # sichtbar ist (z.B. False direkt nach dem Bauen, vor dem ersten
        # Map-Event) – winfo_manager() spiegelt zuverlässig nur den reinen
        # Pack-Zustand des Widgets.
        is_ram = AUFTRAGSTYPEN.get(self._auftragstyp_var.get(), "") == "ram"
        if is_ram:
            if self._show_no_thumb_btn.winfo_manager() != "pack":
                self._show_no_thumb_btn.pack(
                    side="left", padx=(8, 0), after=self._show_faulty_btn)
        else:
            if self._show_no_thumb_btn.winfo_manager() == "pack":
                self._show_no_thumb_btn.pack_forget()
            if self._show_no_thumb_only:
                self._show_no_thumb_only = False
                self._show_no_thumb_btn.config(
                    text=self._SHOW_NO_THUMB_BTN_LABEL, style="TButton")

    # ── Laden ─────────────────────────────────────────────────────────────────

    def _load(self):
        env = self._env_var.get()
        self._base_url = ENVIRONMENTS[env]
        self._log_write(f"[Umgebung] {env} – {self._base_url}\n")
        self._load_btn.configure(style="TButton")
        self._all_items.clear()
        self._asset_info.clear()
        self._visible_items = []
        self._assets_checked_once = False
        self._error_filter_var.set(False)
        self._show_no_thumb_only = False
        self._show_no_thumb_btn.config(
            text=self._SHOW_NO_THUMB_BTN_LABEL, style="TButton")
        self._show_only_thumb = False
        self._show_only_thumb_btn.config(
            text=self._SHOW_ONLY_THUMB_BTN_LABEL, style="TButton")
        self._show_no_desc = False
        self._show_no_desc_btn.config(
            text=self._SHOW_NO_DESC_BTN_LABEL, style="TButton")
        self._check_btn.config(style="TButton")
        self._populate_tree([], [], [], False)  # Bestehende Liste sofort leeren, bevor neu geladen wird
        self._set_busy(True)
        search = self._search_var.get().strip()
        threading.Thread(target=self._worker_load, args=(search,), daemon=True).start()

    def _worker_load(self, search: str):
        try:
            if search:
                self._log_write(f"[Laden] Prüfe exakte Item-ID: {search} …\n")
                item = get_item_direct(self._base_url, search)
                if item is not None:
                    self._all_items = [item]
                    self._log_write(f"[OK] {item['id']} geladen (Direct-Lookup).\n")
                    self.after(0, self._apply_filters)
                    return
                self._log_write("[Info] Keine exakte Übereinstimmung – "
                                "lade gesamte Collection …\n")
            else:
                self._log_write("[Laden] Hole alle Items der Collection …\n")
            items = get_collection_items(self._base_url, self._log_write)
            self._all_items = items
            self._log_write(f"[Laden] {len(items)} Items geladen.\n")
            self.after(0, self._apply_filters)
        except Exception as exc:
            self._log_write(f"[FEHLER] {exc}\n")
            self.after(0, lambda msg=str(exc): messagebox.showerror("Fehler", msg))
        finally:
            self.after(0, lambda: self._set_busy(False))

    def _set_busy(self, busy: bool):
        state = "disabled" if busy else "normal"
        self._load_btn.config(state=state)
        if busy:
            self._check_btn.config(state="disabled")
            self._export_links_btn.config(state="disabled")
            self._download_btn.config(state="disabled")
            self._create_links_btn.config(state="disabled")
            self._export_stac_btn.config(state="disabled")
            self._map_viewer_btn.config(state="disabled")
            self._start_load_spinner()
        else:
            self._stop_load_spinner()

    def _start_load_spinner(self):
        self._spinner_idx = 0
        self._animate_load_spinner()

    def _animate_load_spinner(self):
        frame = self._SPINNER_FRAMES[self._spinner_idx % len(self._SPINNER_FRAMES)]
        self._load_btn.config(text=f"{frame}  Lade Items …")
        self._spinner_idx += 1
        self._spinner_job = self.after(120, self._animate_load_spinner)

    def _stop_load_spinner(self):
        if self._spinner_job is not None:
            self.after_cancel(self._spinner_job)
            self._spinner_job = None
        label = self._RELOAD_BTN_LABEL if self._items_loaded_once else self._LOAD_BTN_LABEL
        # Grün nur, wenn dieser Lauf tatsächlich Items geliefert hat – _load()
        # leert _all_items vorab, bei Fehler/leerem Resultat bleibt sie leer.
        style = "Green.TButton" if self._all_items else "TButton"
        self._load_btn.config(text=label, style=style)

    # ── Generischer Busy-Spinner für weitere Buttons ─────────────────────────
    # (eigenständig vom Lade-Spinner oben, damit mehrere Buttons parallel
    # "busy" sein können, z.B. Kartenviewer während einer HEAD-Prüfung.)

    def _start_btn_spinner(self, btn: ttk.Button, label: str) -> str:
        """Startet eine Spinner-Animation auf `btn` (Text wechselt zyklisch zu
        '<Frame>  <label>'), bis _stop_btn_spinner(btn, ...) sie beendet – für
        Hintergrund-Aktionen (Threads), die währenddessen echt animiert
        werden können. Gibt den ursprünglichen Button-Text zurück."""
        orig_text = btn.cget("text")
        self._btn_spinners[btn] = {"idx": 0, "after_id": None, "label": label}
        self._animate_btn_spinner(btn)
        return orig_text

    def _animate_btn_spinner(self, btn: ttk.Button):
        entry = self._btn_spinners.get(btn)
        if entry is None:
            return
        frame = self._SPINNER_FRAMES[entry["idx"] % len(self._SPINNER_FRAMES)]
        btn.config(text=f"{frame}  {entry['label']}")
        entry["idx"] += 1
        entry["after_id"] = self.after(120, lambda: self._animate_btn_spinner(btn))

    def _stop_btn_spinner(self, btn: ttk.Button, restore_text: str):
        entry = self._btn_spinners.pop(btn, None)
        if entry and entry["after_id"] is not None:
            self.after_cancel(entry["after_id"])
        btn.config(text=restore_text)

    def _run_blocking_with_spinner(self, btn: ttk.Button, label: str, fn):
        """Zeigt auf `btn` kurz einen Busy-Zustand, solange `fn()` synchron
        läuft. Da der Aufruf blockierend ist (kein Hintergrund-Thread), gibt
        es keine Bild-für-Bild-Animation wie bei _start_btn_spinner – aber
        Text/Deaktivierung werden per erzwungenem Redraw vor der (potenziell
        spürbaren) Operation sichtbar gemacht und danach zuverlässig wieder-
        hergestellt (auch bei einer Exception in fn)."""
        orig_text = btn.cget("text")
        btn.config(text=f"{self._SPINNER_FRAMES[0]}  {label}", state="disabled")
        self.update_idletasks()
        try:
            fn()
        finally:
            btn.config(text=orig_text, state="normal")

    # ── Filter + Treeview ─────────────────────────────────────────────────────

    def _active_extensions(self) -> List[str]:
        result = []
        for var, exts in self._ext_vars:
            if var.get():
                result.extend(exts)
        return result

    def _active_terms(self) -> List[str]:
        term = self._asset_filter_var.get().strip().lower()
        return [term] if term else []

    @staticmethod
    def _asset_matches(href: str, key: str, exts: List[str], terms: List[str]) -> bool:
        href_l = href.lower()
        key_l  = key.lower()
        if exts and not any(href_l.endswith(e) or key_l.endswith(e) for e in exts):
            return False
        # Asset-Key-Filter: Treffer im Key oder im Dateinamen (nicht im ganzen
        # href-Pfad, sonst matcht z.B. die Collection-ID in jeder URL)
        fname_l = href_l.rsplit("/", 1)[-1]
        if terms and not any(t in key_l or t in fname_l for t in terms):
            return False
        return True

    def _asset_is_error(self, item_id: str, asset_key: str) -> bool:
        """True, wenn das Asset bereits per HEAD geprüft wurde und dabei
        keinen Status 200 hatte. Noch ungeprüfte Assets gelten nicht als
        Fehler (unbekannt statt fehlerhaft). Status -4 (Asset > 50 GB, von
        CloudFront korrekterweise mit 400 beantwortet) gilt ebenfalls nicht
        als Fehler."""
        info = self._asset_info.get(item_id, {}).get(asset_key)
        return bool(info) and info.get("status") not in (200, -4)

    def _on_error_filter_toggle(self):
        # Ansicht wechselt (alle Assets <-> nur Fehler) -> bisherige Auswahl
        # verwerfen, damit keine inzwischen unsichtbaren Assets exportiert/
        # geprüft werden.
        self._checked.clear()
        self._refresh_select_toggle_btn()
        self._apply_filters()

    def _toggle_faulty_filter(self):
        """Schaltet den Fehler-Filter um (self._error_filter_var, Text-/Stil-
        Sync von self._show_faulty_btn per trace_add in _build_tree())."""
        self._error_filter_var.set(not self._error_filter_var.get())
        self._on_error_filter_toggle()

    def _has_faulty_assets(self) -> bool:
        """True, wenn der Fehler-Filter unter den aktuellen Filtereinstellungen
        mindestens ein Asset finden würde. Bewertet mit demselben Prädikat wie
        der Filter selbst (_asset_is_error) und über dieselbe Asset-Vorauswahl,
        damit rote Markierung und gefilterte Ansicht nicht auseinanderlaufen.
        Ungeprüfte Assets gelten dabei nicht als Fehler, vor der HEAD-Prüfung
        ist das Ergebnis also False."""
        exts  = self._active_extensions()
        terms = self._active_terms()
        for item in self._visible_items:
            iid = item["id"]
            for ak, aval in item.get("assets", {}).items():
                if not self._asset_matches(aval.get("href", ""), ak, exts, terms):
                    continue
                if self._asset_is_error(iid, ak):
                    return True
        return False

    def _sync_faulty_btn(self):
        """Setzt Text und Stil von self._show_faulty_btn. Amber, solange die
        gefilterte Ansicht aktiv ist (dann ist der Hinweis auf Fehler
        überflüssig, man sieht sie ja gerade), sonst Rot bei vorhandenen
        fehlerhaften Assets und andernfalls neutral."""
        aktiv = self._error_filter_var.get()
        if aktiv:
            stil = "Amber.TButton"
        else:
            stil = "Red.TButton" if self._has_faulty_assets() else "TButton"
        self._show_faulty_btn.config(
            text=self._SHOW_ALL_BTN_LABEL if aktiv else self._SHOW_FAULTY_BTN_LABEL,
            style=stil)

    def _item_has_thumbnail(self, item: Dict) -> bool:
        return any(is_thumbnail_asset(k) or is_thumbnail_asset(v.get("href", ""))
                   for k, v in item.get("assets", {}).items())

    def _no_thumb_excluded(self, iid: str) -> bool:
        """True für Items, die planmässig nie ein Thumbnail haben (siehe
        _NO_THUMB_EXCLUDE_SUBSTR) – im 'ITEMs ohne Thumbnail'-Filter keine
        echten Kandidaten."""
        return self._NO_THUMB_EXCLUDE_SUBSTR in iid.lower()

    def _item_only_thumbnail(self, item: Dict) -> bool:
        """True, wenn ein Item GENAU 1 Asset besitzt und dieses ein
        Thumbnail ist – solche Items bestehen praktisch nur aus dem
        Thumbnail, ohne echte Nutzdaten."""
        assets = item.get("assets", {})
        if len(assets) != 1:
            return False
        (k, v), = assets.items()
        return is_thumbnail_asset(k) or is_thumbnail_asset(v.get("href", ""))

    def _toggle_only_thumb_filter(self):
        """Blendet die Baumansicht auf Items ein, die GENAU 1 Asset besitzen
        und dieses ein Thumbnail ist. Kombiniert sich mit den übrigen
        Filtern inkl. 'Fehlerhafte anzeigen' / 'ITEMs ohne Thumbnail'."""
        self._show_only_thumb = not self._show_only_thumb
        self._show_only_thumb_btn.config(
            text=self._SHOW_ALL_BTN_LABEL if self._show_only_thumb
                 else self._SHOW_ONLY_THUMB_BTN_LABEL,
            style="Amber.TButton" if self._show_only_thumb else "TButton")
        self._checked.clear()
        self._refresh_select_toggle_btn()
        self._apply_filters()

    @staticmethod
    def _asset_lacks_description(ak: str, aval: Dict) -> bool:
        """True, wenn das Asset keine (bzw. eine leere) 'description' hat.
        Fehlender Key, None und reine Leerzeichen gelten als leer.
        Thumbnails sind ausgenommen – sie brauchen keine Description und
        sollen nicht in die href-Liste für topo-STACassetEditor."""
        if is_thumbnail_asset(ak) or is_thumbnail_asset(aval.get("href", "")):
            return False
        return not str(aval.get("description") or "").strip()

    def _toggle_no_desc_filter(self):
        """Blendet die Baumansicht auf Assets OHNE (bzw. mit leerer)
        'description' ein/aus. Kombiniert sich mit den übrigen Filtern.
        Solange aktiv, heisst der Export-Button 'Asset-href-Links' und
        exportiert eine reine href-Liste (Eingabe für topo-STACassetEditor)."""
        self._show_no_desc = not self._show_no_desc
        self._show_no_desc_btn.config(
            text=self._SHOW_ALL_BTN_LABEL if self._show_no_desc
                 else self._SHOW_NO_DESC_BTN_LABEL,
            style="Amber.TButton" if self._show_no_desc else "TButton")
        self._checked.clear()
        self._refresh_select_toggle_btn()
        self._apply_filters()

    def _toggle_no_thumb_filter(self):
        """Blendet die Baumansicht auf Items OHNE Thumbnail-Asset ein/aus
        (nur bei Auftragstyp RAM verfügbar). Kombiniert sich mit den übrigen
        Filtern inkl. 'Fehlerhafte anzeigen'."""
        self._show_no_thumb_only = not self._show_no_thumb_only
        self._show_no_thumb_btn.config(
            text=self._SHOW_ALL_BTN_LABEL if self._show_no_thumb_only
                 else self._SHOW_NO_THUMB_BTN_LABEL,
            style="Amber.TButton" if self._show_no_thumb_only else "TButton")
        self._checked.clear()
        self._refresh_select_toggle_btn()
        self._apply_filters()

    def _apply_filters(self):
        if not self._all_items:
            return
        self._items_loaded_once = True
        year        = self._year_var.get().strip()
        area        = self._area_var.get().strip()
        search      = self._search_var.get().strip()
        exts        = self._active_extensions()
        terms       = self._active_terms()
        errors_only = self._error_filter_var.get()
        no_desc     = self._show_no_desc

        items = self._all_items
        if search:
            items = filter_items(items, search)
        year_range = _parse_year_filter(year) if year else None
        if year:
            if year_range is None:
                # Ungültige bzw. unvollständige Eingabe -> keine Treffer
                # (Hinweis zum Format in der Statuszeile, siehe unten)
                items = []
            else:
                lo, hi = year_range
                def _in_range(it):
                    y = stac_item_year(it)
                    return bool(y) and lo <= int(y) <= hi
                items = [it for it in items if _in_range(it)]
        if area:
            items = [it for it in items if area.lower() in stac_item_area(it).lower()]
        if self._extent:
            hits = self._extent_item_ids()
            items = [it for it in items if it["id"] in hits]
        if exts or terms or errors_only or no_desc:
            def _has_match(it):
                iid = it["id"]
                for k, v in it.get("assets", {}).items():
                    if not self._asset_matches(v.get("href", ""), k, exts, terms):
                        continue
                    if errors_only and not self._asset_is_error(iid, k):
                        continue
                    if no_desc and not self._asset_lacks_description(k, v):
                        continue
                    return True
                return False
            items = [it for it in items if _has_match(it)]
        if self._show_no_thumb_only:
            items = [it for it in items
                     if not self._item_has_thumbnail(it)
                     and not self._no_thumb_excluded(it["id"])]
        if self._show_only_thumb:
            items = [it for it in items if self._item_only_thumbnail(it)]

        self._visible_items = items
        self._populate_tree(items, exts, terms, errors_only)
        if year and year_range is None:
            self._stats_lbl.configure(
                text=f"Jahr «{year}» nicht erkannt – Format: 2025 oder 2021-2025")
        # Nach jeder Filteränderung neu bewerten: ein Extension-Filter kann die
        # fehlerhaften Assets aus- oder wieder einblenden.
        self._sync_faulty_btn()

    # ── Räumlicher Filter (Extent) ────────────────────────────────────────────

    def _on_extent_btn(self):
        """Toggle: ohne Extent öffnet der Button die Landeskarte zum Erfassen,
        bei aktivem Extent hebt er den Filter auf."""
        if self._extent:
            self._extent = None
            self._log_write("[Extent] Filter aufgehoben.\n")
            self._refresh_extent_btn()
            self._apply_filters()
        else:
            ExtentDialog(self, self._dark, on_search=self._set_extent)

    def _set_extent(self, extent: Tuple[float, float, float, float]):
        self._extent = extent
        self._refresh_extent_btn()
        self._log_write(f"[Extent] {_fmt_extent(extent)}\n")
        if not self._all_items:
            self._log_write("[Extent] Noch keine Items geladen – der Filter gilt "
                            "ab «ITEM-Liste laden».\n")
            return
        self._apply_filters()
        self._log_write(f"[Extent] {len(self._extent_item_ids())} der "
                        f"{len(self._all_items)} geladenen Items liegen im Extent, "
                        f"{len(self._visible_items)} davon passen zu den übrigen Filtern.\n")

    def _refresh_extent_btn(self):
        self._extent_btn.config(
            text=self._EXTENT_CLEAR_BTN_LABEL if self._extent else self._EXTENT_BTN_LABEL,
            style="Amber.TButton" if self._extent else "TButton")

    def _extent_item_ids(self) -> Set[str]:
        """IDs der geladenen Items, deren Geometrie den Extent schneidet.
        Zwischengespeichert, bis sich Item-Liste oder Extent ändern – die
        Filterfelder rufen _apply_filters bei jedem Tastendruck auf."""
        items = self._all_items
        c = self._extent_cache
        if (c is None or c[0] is not items or c[1] != len(items)
                or c[2] != self._extent):
            hits = set()
            for it in items:
                try:
                    if item_intersects_extent(it, self._extent):
                        hits.add(it["id"])
                except (TypeError, ValueError, IndexError, KeyError):
                    pass  # unbrauchbare Geometrie: räumlich nicht zuordenbar
            self._extent_cache = c = (items, len(items), self._extent, hits)
        return c[3]

    def _populate_tree(self, items: List[Dict], exts: List[str], terms: List[str],
                        errors_only: bool = False):
        self._tree.delete(*self._tree.get_children())
        self._nodes.clear()
        self._item_order = []

        if not items:
            self._stats_lbl.configure(text="Keine Items nach aktuellem Filter.")
            self._toggle_tree_buttons(False)
            self._refresh_create_links_btn(has_assets=False)
            return

        sorted_items = sorted(items, key=stac_item_acq_date, reverse=True)
        total_assets = 0
        _pfx         = COLLECTION_ID + "_"

        for item in sorted_items:
            iid     = item["id"]
            area    = stac_item_area(item)
            acq     = stac_item_acq_date(item)
            display = iid[len(_pfx):] if iid.startswith(_pfx) else iid

            assets = item.get("assets", {})
            if exts or terms or errors_only or self._show_no_desc:
                asset_keys = [
                    k for k, v in assets.items()
                    if self._asset_matches(v.get("href", ""), k, exts, terms)
                    and (not errors_only or self._asset_is_error(iid, k))
                    and (not self._show_no_desc or self._asset_lacks_description(k, v))
                ]
            else:
                asset_keys = list(assets.keys())

            total_assets += len(asset_keys)

            meta = "  ".join(p for p in [area, acq] if p)
            label = display + (f"   [{meta}]" if meta else "")

            asset_node_ids = [f"asset::{iid}::{ak}" for ak in asset_keys]

            node_id    = f"item::{iid}"
            item_glyph = self._item_check_glyph(asset_node_ids)
            self._tree.insert("", "end", iid=node_id,
                              text=f"  {label}",
                              values=(item_glyph, area,
                                      "", "", f"{len(asset_keys)} Assets", ""),
                              tags=(self._item_tag(item_glyph == self._CHK_ON),), open=True)
            self._nodes[node_id] = {"kind": "item", "item_id": iid, "item": item}
            self._item_order.append(node_id)

            item_info = self._asset_info.get(iid, {})
            for ak in sorted(asset_keys):
                aval     = assets.get(ak, {})
                href     = aval.get("href", "")
                atype    = aval.get("type", "")
                ext      = Path(href).suffix if href else ""
                a_area   = asset_area(aval)
                info     = item_info.get(ak)
                sc       = info.get("status")   if info else None
                sz       = info.get("size_bytes") if info else None
                lm       = info.get("last_modified") if info else None
                stxt, tg = _status_label(sc)

                anid = f"asset::{iid}::{ak}"
                self._tree.insert(node_id, "end", iid=anid,
                                  text=f"        {ak}",
                                  values=(self._chk_glyph(anid), a_area, stxt,
                                          ext or atype[:22], _fmt_size(sz), _fmt_date(lm)),
                                  tags=(self._asset_tag(self._is_checked(anid), tg),))
                self._nodes[anid] = {
                    "kind": "asset", "item_id": iid, "asset_key": ak,
                    "href": href, "item": item,
                }

        # Gewählte Spaltensortierung auch nach Filterwechsel/Neuladen beibehalten
        self._apply_sort()

        n = len(sorted_items)
        self._stats_lbl.configure(
            text=f"{n} Item(s)  |  {total_assets} Asset(s)  "
                 f"(Gesamtcollection: {len(self._all_items)} Items)")
        # _populate_tree fügt Items immer aufgeklappt ein (open=True oben) –
        # Toggle-Button-Zustand nach jedem (Neu-)Aufbau daran angleichen.
        self._all_expanded = True
        self._refresh_expand_toggle_btn()
        self._toggle_tree_buttons(True)
        self._refresh_create_links_btn(has_assets=total_assets > 0)

    # ── Sortierung (Klick auf Spaltenkopf) ────────────────────────────────────

    def _on_heading_click(self, col: str):
        """1. Klick auf eine Spalte sortiert absteigend, jeder weitere Klick
        auf dieselbe Spalte kehrt die Richtung um. Eine andere Spalte startet
        wieder absteigend."""
        if self._sort_col == col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col, self._sort_desc = col, True
        for c in ("#0",) + self._COLS:
            text = self._COL_HEADS[c]
            if c == self._sort_col:
                text += self._SORT_ARROW[self._sort_desc]
            self._tree.heading(c, text=text)
        self._apply_sort()
        self._tree.yview_moveto(0)

    @staticmethod
    def _sorted_by(nids: List[str], keys: Dict[str, object], desc: bool) -> List[str]:
        """Stabile Sortierung von nids nach keys. Einträge ohne Wert (None,
        z.B. noch nicht per HEAD geprüft) stehen unabhängig von der Richtung
        am Ende, damit sie die eigentlichen Werte nicht verdrängen."""
        present = [n for n in nids if keys[n] is not None]
        missing = [n for n in nids if keys[n] is None]
        # reverse=True erhält die Stabilität (gleiche Keys behalten ihre Folge)
        present.sort(key=keys.__getitem__, reverse=desc)
        return present + missing

    def _asset_sort_key(self, nid: str, col: str):
        d = self._nodes[nid]
        if col == "#0":
            return d["asset_key"].lower()
        if col == "sel":
            return int(self._is_checked(nid))
        if col in ("area", "typ"):
            # Textspalten: angezeigten Wert verwenden ("–"/leer = kein Wert)
            txt = str(self._tree.set(nid, col)).strip()
            return txt.lower() if txt and txt != "–" else None
        info = self._asset_info.get(d["item_id"], {}).get(d["asset_key"]) or {}
        if col == "status":
            return _status_sort_key(info.get("status"))
        if col == "groesse":
            return info.get("size_bytes")
        if col == "geaendert":
            return _lm_sort_key(info.get("last_modified"))
        return None

    def _item_sort_key(self, nid: str, col: str, child_keys: List):
        """Sortierwert eines Items. Für die Asset-Spalten aus den (sichtbaren)
        Assets abgeleitet: Grösse = Summe, Geändert = jüngstes Datum, Status =
        schlechtester Status, Typ = Liste der vorkommenden Endungen."""
        d = self._nodes[nid]
        if col == "#0":
            return d["item_id"].lower()
        if col == "sel":
            return {self._CHK_ON: 2, self._CHK_PARTIAL: 1}.get(
                self._tree.set(nid, "sel"), 0)
        if col == "area":
            return stac_item_area(d["item"]).lower() or None
        vals = [k for k in child_keys if k is not None]
        if not vals:
            return None
        if col == "groesse":
            return sum(vals)
        if col == "typ":
            return ",".join(sorted(set(vals)))
        return max(vals)

    def _apply_sort(self):
        """Ordnet die bestehenden Baumknoten nach self._sort_col um. Kein
        Neuaufbau: Auswahl, Auf-/Zuklapp-Zustand und Prüfergebnisse bleiben
        erhalten. set_children ersetzt die Kinderliste in einem Tcl-Aufruf
        (dieselben Knoten, nur neue Reihenfolge) – auch bei Tausenden Items
        schnell. Die Assets eines Items folgen derselben Spalte."""
        col = self._sort_col
        if not col or not self._item_order:
            return
        desc = self._sort_desc
        try:
            item_keys: Dict[str, object] = {}
            for nid in self._item_order:
                # Ausgangsbasis: Standardfolge der Assets (alphabetisch)
                children = sorted(self._tree.get_children(nid),
                                  key=lambda n: self._nodes[n]["asset_key"])
                child_keys = {n: self._asset_sort_key(n, col) for n in children}
                if len(children) > 1:
                    self._tree.set_children(
                        nid, *self._sorted_by(children, child_keys, desc))
                item_keys[nid] = self._item_sort_key(
                    nid, col, list(child_keys.values()))
            self._tree.set_children(
                "", *self._sorted_by(self._item_order, item_keys, desc))
        except (tk.TclError, KeyError, TypeError) as exc:
            # Sortierung ist reine Komfortfunktion – bei Fehlern Ansicht
            # unverändert lassen statt die GUI zu blockieren.
            self._log_write(f"[Sortierung] Fehler bei Spalte '{col}': {exc}\n")

    def _refresh_create_links_btn(self, has_assets: bool):
        """Beschriftung + Farbe des Export-Buttons an den Modus anpassen:
        Bei aktivem 'Assets ohne Description' exportiert er eine reine
        href-Liste ('Asset-href-Links') – grün, sobald Assets gelistet sind,
        sonst Standardfarbe. Ohne diesen Filter: 'Asset-Download', neutral."""
        if self._show_no_desc:
            self._create_links_btn.config(
                text=self._HREF_LINKS_BTN_LABEL,
                style="Green.TButton" if has_assets else "TButton")
        else:
            self._create_links_btn.config(
                text=self._ASSET_DOWNLOAD_BTN_LABEL, style="TButton")

    def _toggle_tree_buttons(self, on: bool):
        state = "normal" if on else "disabled"
        self._check_btn.config(state=state)
        self._export_links_btn.config(state=state)
        self._download_btn.config(state=state)
        self._create_links_btn.config(state=state)
        self._export_stac_btn.config(state=state)
        self._map_viewer_btn.config(state=state)
        self._viewer_win_btn.config(state=state)
        self._expand_toggle_btn.config(state=state)
        # Auswahl-Toggle auch bei leerer Filteransicht klickbar lassen, solange
        # (ausgeblendete) Assets ausgewählt sind – sonst liesse sich die
        # Auswahl nur nach Zurückstellen der Filter abwählen.
        self._select_toggle_btn.config(
            state="normal" if (on or any(self._checked.values())) else "disabled")
        # Unabhängig von der aktuellen Filter-Trefferzahl klickbar halten,
        # sonst könnten sich diese Toggle-Buttons selbst aussperren, falls der
        # gefilterte Blick (z.B. "Fehlerhafte anzeigen") gerade leer ist –
        # ein erneuter Klick müsste dann trotzdem wieder alle Assets zeigen
        # können.
        has_data = bool(self._all_items)
        self._show_faulty_btn.config(
            state="normal" if (has_data and self._assets_checked_once) else "disabled")
        # "ITEMs ohne Thumbnail"/"ITEMs only with Thumbnail" sind reine
        # Metadaten-Prüfungen – anders als der Fehler-Filter unabhängig von
        # einer HEAD-Prüfung nutzbar.
        self._show_no_thumb_btn.config(state="normal" if has_data else "disabled")
        self._show_only_thumb_btn.config(state="normal" if has_data else "disabled")
        self._show_no_desc_btn.config(state="normal" if has_data else "disabled")

    def _expand_all(self):
        for node in self._tree.get_children():
            self._tree.item(node, open=True)

    def _collapse_all(self):
        for node in self._tree.get_children():
            self._tree.item(node, open=False)

    def _toggle_expand_all(self):
        """Toggle-Button: Text zeigt stets die Aktion, die ein Klick auslöst
        ('Alle einklappen' solange aufgeklappt, danach 'Alle aufklappen')."""
        if self._all_expanded:
            self._collapse_all()
        else:
            self._expand_all()
        self._all_expanded = not self._all_expanded
        self._refresh_expand_toggle_btn()

    def _refresh_expand_toggle_btn(self):
        self._expand_toggle_btn.config(
            text=self._COLLAPSE_ALL_BTN_LABEL if self._all_expanded
                 else self._EXPAND_ALL_BTN_LABEL,
            style="TButton" if self._all_expanded else "Amber.TButton")

    # ── Export-Auswahl (Checkboxen) ───────────────────────────────────────────

    def _is_checked(self, asset_nid: str) -> bool:
        # Default: abgewählt – Nutzer wählt Assets/Items bewusst für Export/
        # Kartenviewer aus, statt sie aktiv abzuwählen.
        return self._checked.get(asset_nid, False)

    def _chk_glyph(self, asset_nid: str) -> str:
        return self._CHK_ON if self._is_checked(asset_nid) else self._CHK_OFF

    def _item_asset_nids(self, item_id: str) -> List[str]:
        return [nid for nid, d in self._nodes.items()
                if d["kind"] == "asset" and d["item_id"] == item_id]

    def _item_check_glyph(self, asset_nids: List[str]) -> str:
        if not asset_nids:
            return self._CHK_OFF
        states = [self._is_checked(n) for n in asset_nids]
        if all(states):
            return self._CHK_ON
        if not any(states):
            return self._CHK_OFF
        return self._CHK_PARTIAL

    def _asset_status_tag(self, asset_nid: str) -> str:
        """HTTP-Prüfstatus-Tag eines Assets, unabhängig vom Auswahlstatus."""
        d    = self._nodes.get(asset_nid, {})
        info = self._asset_info.get(d.get("item_id"), {}).get(d.get("asset_key"))
        sc   = info.get("status") if info else None
        _, tag = _status_label(sc)
        return tag

    def _asset_tag(self, checked: bool, status_tag: str) -> str:
        """Zeilen-Tag für ein Asset: amber, wenn ausgewählt und noch nicht
        HTTP-geprüft; sonst der Prüfstatus-Tag unverändert."""
        return "asset_selected" if checked and status_tag == "asset_dim" else status_tag

    def _item_tag(self, all_checked: bool) -> str:
        """Zeilen-Tag für ein Item: amber, wenn alle Assets ausgewählt sind,
        sonst die bisherige Item-Kennfarbe."""
        return "item_selected" if all_checked else "item"

    def _refresh_select_toggle_btn(self):
        """Text + Farbe des kombinierten Auswahl-Toggle-Buttons: 'Alles
        abwählen' + amber, sobald mindestens ein Asset (bzw. Item, da dessen
        Auswahl über seine Assets läuft) ausgewählt ist – sonst 'Alles
        auswählen' in neutraler Standardfarbe."""
        any_checked = any(self._checked.values())
        self._select_toggle_btn.config(
            text=self._DESELECT_ALL_BTN_LABEL if any_checked
                 else self._SELECT_ALL_BTN_LABEL,
            style="Amber.TButton" if any_checked else "TButton")
        # Läuft bei jeder Auswahländerung – daher hier auch der Viewer-Button
        self._refresh_viewer_btn()

    def _refresh_viewer_btn(self):
        """Viewer-Button nach Auswahl: grün bei genau einem Asset, ohne
        Auswahl Standardfarbe. Bei mehreren (der Viewer zeigt nur eines) wird
        er – amber wie die übrigen Abwahl-Buttons – zum Abwahl-Button (siehe
        _on_viewer_win_btn); der Text nennt dann auch den Grund."""
        n = len(self._checked_asset_nodes())
        style = "Green.TButton" if n == 1 else "Amber.TButton" if n > 1 else "TButton"
        text = self._VIEWER_DESELECT_BTN_LABEL if n > 1 else self._VIEWER_WIN_BTN_LABEL
        self._viewer_win_btn.config(style=style, text=text)

    def _on_viewer_win_btn(self):
        """Doppelfunktion: bei mehreren gewählten Assets Abwahl (danach
        wieder 'GUI Viewer öffnen'), sonst Viewer öffnen. Entschieden wird zum
        Klickzeitpunkt, nicht über den angezeigten Text."""
        if len(self._checked_asset_nodes()) > 1:
            self._deselect_all(self._viewer_win_btn)
        else:
            self._open_viewer_window()

    def _refresh_item_glyph(self, item_id: str,
                            asset_nids: Optional[List[str]] = None):
        """asset_nids optional vorberechnet übergeben – bei Massen-Updates
        sonst O(Items × Knoten) durch _item_asset_nids()."""
        item_nid = f"item::{item_id}"
        if not self._tree.exists(item_nid):
            return
        if asset_nids is None:
            asset_nids = self._item_asset_nids(item_id)
        glyph = self._item_check_glyph(asset_nids)
        vals  = list(self._tree.item(item_nid, "values"))
        vals[0] = glyph
        self._tree.item(item_nid, values=vals,
                        tags=(self._item_tag(glyph == self._CHK_ON),))

    def _on_tree_click(self, event):
        if self._tree.identify_region(event.x, event.y) != "cell":
            return
        if self._tree.identify_column(event.x) != "#1":  # "sel"-Spalte
            return
        row = self._tree.identify_row(event.y)
        d = self._nodes.get(row)
        if not d:
            return

        marked = self._tree.selection()
        if row in marked and len(marked) > 1:
            # Kreis einer von mehreren markierten Zeilen: alle markierten
            # Zeilen gemeinsam aus-/abwählen (Items samt ihren Assets)
            self._toggle_marked_rows(marked)
        elif d["kind"] == "asset":
            self._checked[row] = not self._is_checked(row)
            vals = list(self._tree.item(row, "values"))
            vals[0] = self._chk_glyph(row)
            row_tag = self._asset_tag(self._checked[row], self._asset_status_tag(row))
            self._tree.item(row, values=vals, tags=(row_tag,))
            self._refresh_item_glyph(d["item_id"])
        else:  # item: alle zugehörigen Assets gemeinsam (de)selektieren
            asset_nids = self._item_asset_nids(d["item_id"])
            new_state  = self._item_check_glyph(asset_nids) != self._CHK_ON
            for nid in asset_nids:
                self._checked[nid] = new_state
                vals = list(self._tree.item(nid, "values"))
                vals[0] = self._chk_glyph(nid)
                row_tag = self._asset_tag(new_state, self._asset_status_tag(nid))
                self._tree.item(nid, values=vals, tags=(row_tag,))
            self._refresh_item_glyph(d["item_id"])
        self._refresh_select_toggle_btn()
        return "break"

    def _toggle_marked_rows(self, rows):
        """Auswahl für mehrere markierte Zeilen: ein Item zählt mit allen
        seinen angezeigten Assets, ein Asset für sich. Ist noch nicht alles
        davon ausgewählt, wird alles ausgewählt, sonst alles abgewählt – ein
        zweiter Klick macht den ersten also rückgängig."""
        asset_nids: Dict[str, None] = {}   # geordnet und ohne Doppelte
        for r in rows:
            d = self._nodes.get(r)
            if not d:
                continue
            if d["kind"] == "asset":
                asset_nids[r] = None
            else:
                asset_nids.update(dict.fromkeys(self._tree.get_children(r)))
        new_state = not all(self._is_checked(n) for n in asset_nids)
        for nid in asset_nids:
            self._checked[nid] = new_state
        self._update_rows(list(asset_nids))

    def _toggle_select_all(self):
        """Toggle-Button: solange irgendetwas ausgewählt ist, wählt ein Klick
        alles ab; sonst wählt er alles aus (Text/Farbe siehe
        _refresh_select_toggle_btn)."""
        if any(self._checked.values()):
            self._deselect_all()
        else:
            self._select_all()

    def _select_all(self):
        self._run_blocking_with_spinner(
            self._select_toggle_btn, "Wähle aus …", lambda: self._set_all_checked(True))
        # Erst NACH dem Spinner aktualisieren: _run_blocking_with_spinner
        # stellt sonst wieder den Button-Text von vor dem Klick her.
        self._refresh_select_toggle_btn()

    def _deselect_all(self, spinner_btn: Optional[ttk.Button] = None):
        """Master-Abwahl: verwirft die GESAMTE Auswahl – auch Assets, die durch
        den aktuellen Filter (Extension, 'Fehlerhafte anzeigen', 'Assets ohne
        Description' usw.) gerade ausgeblendet sind. spinner_btn: Button, der
        den Busy-Zustand zeigt (Standard: Auswahl-Toggle)."""
        def _clear_all():
            # Nur tatsächlich ausgewählte UND sichtbare Zeilen neu zeichnen –
            # ausgeblendete Auswahl wird einfach mit verworfen.
            checked_visible = [nid for nid, on in self._checked.items()
                               if on and nid in self._nodes]
            self._checked.clear()
            self._update_rows(checked_visible)
        self._run_blocking_with_spinner(
            spinner_btn or self._select_toggle_btn, "Wähle ab …", _clear_all)
        self._refresh_select_toggle_btn()
        # Bei leerer Filteransicht wieder sperren (siehe _toggle_tree_buttons).
        if not self._nodes:
            self._select_toggle_btn.config(state="disabled")

    def _set_all_checked(self, state: bool):
        asset_nids = [nid for nid, d in self._nodes.items() if d["kind"] == "asset"]
        for nid in asset_nids:
            self._checked[nid] = state
        self._update_rows(asset_nids)

    def _update_rows(self, asset_nids: List[str]):
        """Zeichnet die gegebenen Asset-Zeilen sowie ihre Items gemäss
        _checked neu. Item→Assets-Zuordnung wird einmalig aufgebaut (O(n)),
        statt pro Item alle Knoten zu durchsuchen (O(n²) – fror die GUI bei
        grossen Collections für ~30 s ein)."""
        affected_items = set()
        for nid in asset_nids:
            d = self._nodes.get(nid)
            if not d or not self._tree.exists(nid):
                continue
            vals = list(self._tree.item(nid, "values"))
            vals[0] = self._chk_glyph(nid)
            row_tag = self._asset_tag(self._is_checked(nid), self._asset_status_tag(nid))
            self._tree.item(nid, values=vals, tags=(row_tag,))
            affected_items.add(d["item_id"])
        if not affected_items:
            return
        item_assets: Dict[str, List[str]] = {}
        for nid, d in self._nodes.items():
            if d["kind"] == "asset" and d["item_id"] in affected_items:
                item_assets.setdefault(d["item_id"], []).append(nid)
        for iid in affected_items:
            self._refresh_item_glyph(iid, item_assets.get(iid, []))

    # ── HEAD-Prüfung ──────────────────────────────────────────────────────────

    def _check_assets(self):
        """Prüft ALLE unter dem aktuellen Filter aufgelisteten Assets (nicht nur
        ausgewählte) – analog zum 'Assets prüfen (HEAD)'-Button in
        topo-deleteDATAfromSTAC. Items ganz ohne Assets ('leere' Items) werden
        dabei ebenfalls erfasst und im Log ausgewiesen, auch wenn für sie kein
        HEAD-Request möglich ist."""
        # Spinner + Deaktivierung SOFORT sichtbar machen (per erzwungenem
        # Redraw), bevor die möglicherweise etwas dauernde Vorarbeit unten
        # (Item-/Asset-Liste zusammenstellen) läuft – sonst wirkt die GUI bis
        # zum Threadstart eingefroren, weil Tk erst beim nächsten Idle-
        # Durchlauf neu zeichnet.
        self._check_btn.config(state="disabled", style="TButton")
        orig_check_text = self._start_btn_spinner(self._check_btn, "Prüfe Assets …")
        self.update_idletasks()

        all_assets = [
            (d["item_id"], d["asset_key"], d["href"])
            for nid, d in self._nodes.items()
            if d["kind"] == "asset" and d.get("href")
        ]
        # Einmaliges Set statt pro Item über alle Knoten zu iterieren
        # (_item_asset_nids wäre hier O(n²) bei vielen Items/Assets).
        items_with_assets = {d["item_id"] for nid, d in self._nodes.items() if d["kind"] == "asset"}
        empty_items = sorted(
            d["item_id"] for nid, d in self._nodes.items()
            if d["kind"] == "item" and d["item_id"] not in items_with_assets)

        if not all_assets and not empty_items:
            self._log_write("[Prüfung] Keine Items/Assets im aktuellen Filter.\n")
            self._stop_btn_spinner(self._check_btn, orig_check_text)
            self._check_btn.config(state="normal")
            return

        # Wie im Delete-Tool: Thumbnails werden mitgeprüft, keine Sonderrolle.
        tasks = all_assets

        self._log_write(f"[Prüfung] {len(tasks)} Assets aus allen aufgelisteten Items …\n")
        if empty_items:
            self._log_write(
                f"[Prüfung] {len(empty_items)} Item(s) ohne Assets (leer): "
                + ", ".join(empty_items) + "\n")

        if not tasks:
            self._assets_checked_once = True
            self._stop_btn_spinner(self._check_btn, orig_check_text)
            self._check_btn.config(state="normal", style="Green.TButton")
            self._enable_error_filter_btn()
            return

        # Spinner setzen
        for iid, ak, _ in tasks:
            nid = f"asset::{iid}::{ak}"
            if self._tree.exists(nid):
                cur = self._tree.item(nid, "values")
                self._tree.item(nid, values=(cur[0], cur[1], "⟳", cur[3], "–", "–"),
                                tags=("asset_dim",))

        threading.Thread(target=self._worker_check, args=(tasks, orig_check_text), daemon=True).start()

    def _worker_check(self, tasks: List[Tuple[str, str, str]], orig_check_text: str):
        ok_cnt  = err_cnt = 0
        tot_sz  = 0

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            future_map = {
                pool.submit(check_asset_info, href): (iid, ak)
                for iid, ak, href in tasks
            }
            for fut in concurrent.futures.as_completed(future_map):
                iid, ak = future_map[fut]
                try:
                    info = fut.result()
                except Exception:
                    info = {"status": -3, "size_bytes": None, "last_modified": None}

                self._asset_info.setdefault(iid, {})[ak] = info

                sc       = info.get("status")
                sz       = info.get("size_bytes")
                lm       = info.get("last_modified")
                stxt, tg = _status_label(sc)

                if sc in (200, -4):
                    ok_cnt += 1
                    tot_sz += sz or 0
                elif sc is not None:
                    err_cnt += 1

                # Treeview nur im GUI-Thread anfassen (Tk ist nicht thread-safe)
                self.after(0, lambda n=f"asset::{iid}::{ak}", s=stxt,
                           sz_=_fmt_size(sz), lm_=_fmt_date(lm), tag=tg:
                           self._update_checked_asset_row(n, s, sz_, lm_, tag))

                if sc not in (200, -4):
                    self._log_write(f"  {ak}  →  {stxt}  {_fmt_size(sz)}\n")

        self._log_write(
            f"[Prüfung] Fertig: ✓ {ok_cnt}  ✗ {err_cnt}  "
            f"|  Gesamtgrösse (OK): {_fmt_size(tot_sz)}\n")
        self.after(0, lambda: self._stop_btn_spinner(self._check_btn, orig_check_text))
        # Grün = alle Assets/Items unter den aktuellen Filtereinstellungen geprüft.
        self.after(0, lambda: self._check_btn.config(state="normal", style="Green.TButton"))
        self.after(0, self._enable_error_filter_btn)
        self.after(0, lambda: self._refresh_stats(ok_cnt, err_cnt, tot_sz))
        # Aktive Sortierung mit den neuen Prüfwerten (Status/Grösse/Datum)
        # nachziehen – läuft nach allen oben eingereihten Zeilen-Updates.
        self.after(0, self._apply_sort)

    def _update_checked_asset_row(self, nid: str, stxt: str, sz_txt: str,
                                  lm_txt: str, tag: str):
        """Schreibt das Prüfergebnis in die Asset-Zeile. Die Zeile kann während
        der Prüfung durch Filter/Neuaufbau des Baums verschwunden sein."""
        if not self._tree.exists(nid):
            return
        cur = self._tree.item(nid, "values")
        self._tree.item(nid, values=(self._chk_glyph(nid), cur[1], stxt, cur[3],
                                     sz_txt, lm_txt), tags=(tag,))

    def _enable_error_filter_btn(self):
        self._assets_checked_once = True
        self._show_faulty_btn.config(state="normal")
        # Erst jetzt liegen Prüfergebnisse vor -> ggf. rote Textfarbe setzen.
        self._sync_faulty_btn()

    def _refresh_stats(self, ok: int, err: int, total_bytes: int):
        n_items  = len(self._visible_items)
        n_assets = sum(len(v) for v in self._asset_info.values())
        self._stats_lbl.configure(
            text=(f"{n_items} Item(s)  |  {n_assets} Asset(s) geprüft  |  "
                  f"✓ {ok} OK   ✗ {err} Fehler  |  "
                  f"Gesamtgrösse: {_fmt_size(total_bytes)}"))

    # ── Kontextmenü / Doppelklick ─────────────────────────────────────────────

    def _on_right_click(self, event):
        row = self._tree.identify_row(event.y)
        if not row:
            return
        # Rechtsklick in eine Mehrfachmarkierung behält diese bei (Explorer)
        if row not in self._tree.selection():
            self._tree.selection_set(row)
        d = self._nodes.get(row, {})
        self._ctx.delete(0, "end")

        if d.get("kind") == "asset":
            href = d.get("href", "")
            iid  = d.get("item_id", "")
            if href:
                self._ctx.add_command(
                    label="URL kopieren",
                    command=lambda h=href: self._clip(h))
                self._ctx.add_command(
                    label="Im Browser öffnen",
                    command=lambda h=href: webbrowser.open(h))
                self._ctx.add_separator()
            self._ctx.add_command(
                label="Item-ID kopieren",
                command=lambda i=iid: self._clip(i))

        if d.get("kind") in ("asset", "item"):
            item = d.get("item")
            if item:
                self._ctx.add_command(
                    label="Item-JSON anzeigen",
                    command=lambda it=item: ItemJsonDialog(self, it, self._dark))
                self._ctx.add_command(
                    label="Im STAC Browser öffnen",
                    command=lambda i=d.get("item_id"): self._open_stac_browser(i))

        self._ctx.tk_popup(event.x_root, event.y_root)

    def _on_double_click(self, event):
        row = self._tree.identify_row(event.y)
        if not row:
            return
        d = self._nodes.get(row, {})
        if d.get("kind") == "item":
            self._open_stac_browser(d.get("item_id"))
        elif d.get("kind") == "asset":
            href = d.get("href", "")
            if href:
                webbrowser.open(href)
        # Verhindert das Standard-Auf-/Zuklappen der Treeview bei Doppelklick
        # (Ein-/Ausklappen soll nur über den Button oder das Dreieck erfolgen)
        return "break"

    def _clip(self, text: str):
        self.clipboard_clear()
        self.clipboard_append(text)
        self._log_write(f"[Clipboard] {text}\n")

    # ── Export ────────────────────────────────────────────────────────────────

    def _export_stac_browser_links(self):
        """Schreibt je Item einen STAC-Browser-Link (Ansicht im Browser).
        Auswahl und Blockaufbau sind identisch zu "Asset-Download", nur die
        Asset-Links fehlen – ein Item erscheint also genau dann, wenn davon
        mindestens ein Asset gefiltert und angehakt ist."""
        if not self._visible_items:
            messagebox.showwarning("Keine Daten", "Keine Items geladen.")
            return

        env    = self._env_var.get()
        exts   = self._active_extensions()
        terms  = self._active_terms()
        _pfx   = COLLECTION_ID + "_"
        blocks = []
        for item in sorted(self._visible_items, key=stac_item_acq_date, reverse=True):
            iid     = item["id"]
            display = iid[len(_pfx):] if iid.startswith(_pfx) else iid
            year    = stac_item_year(item)
            area    = stac_item_area(item)
            # Die Assets werden nur für die Auswahl ausgewertet (welche Items
            # überhaupt vorkommen) – ausgegeben wird allein der Item-Link. Die
            # Asset-Links liefert der Export "Asset-Download".
            if not any(self._asset_matches(aval.get("href", ""), ak, exts, terms)
                       and self._is_checked(f"asset::{iid}::{ak}")
                       for ak, aval in item.get("assets", {}).items()):
                continue
            info = " ".join(v for v in (year, area) if v)
            blocks.append("\n".join([
                f"info: {info}",
                f"item: {display};",
                f"- {browser_url(env, iid, include_lang=False)}",
            ]))

        if not blocks:
            messagebox.showwarning("Keine Auswahl", "Keine ausgewählten Assets nach Filter.")
            return

        content = "\n\n\n".join(blocks) + "\n"

        def _on_saved(path):
            self._log_write(f"[Export] STAC-Browser-Links: {path}\n")
            messagebox.showinfo("Export erfolgreich",
                                f"{len(blocks)} Item(s) exportiert.\n{path}")

        ExportPreviewDialog(
            self, self._dark, "Item - STAC Browser Links exportieren", content,
            initialfile=f"item_STAC-Browser-Links_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.txt",
            filetypes=[("Textdatei", "*.txt"), ("Alle Dateien", "*.*")],
            defaultextension=".txt", on_saved=_on_saved,
        )

    def _export_stac_json(self):
        """Exportiert die ausgewählten Items/Assets als valide STAC-1.0.0-
        ItemCollection (GeoJSON FeatureCollection) – dasselbe Format, das auch
        die STAC-API unter /items bzw. /search liefert. Die Assets werden auf
        die per Filter und Checkbox getroffene Auswahl reduziert; build_stac_item
        ergänzt die nötige stac_extensions-Deklaration (siehe api/stac_api.py).

        Anders als "Asset-Download" (reine Href-Liste) ist das Ergebnis
        ein maschinenlesbarer STAC-Katalogauszug, z.B. für pystac, GDAL/OGR
        (STACIT-Treiber) oder QGIS.
        """
        if not self._visible_items:
            messagebox.showwarning("Keine Daten", "Keine Items geladen.")
            return

        exts        = self._active_extensions()
        terms       = self._active_terms()
        items_out   = []
        asset_count = 0
        for item in self._visible_items:
            iid    = item["id"]
            assets_out: Dict = {}
            for ak, aval in item.get("assets", {}).items():
                href = aval.get("href", "")
                if not self._asset_matches(href, ak, exts, terms):
                    continue
                if not self._is_checked(f"asset::{iid}::{ak}"):
                    continue
                assets_out[ak] = aval
            if not assets_out:
                continue
            items_out.append(build_stac_item(item, assets_out))
            asset_count += len(assets_out)

        if not items_out:
            messagebox.showwarning("Keine Auswahl", "Keine ausgewählten Assets nach Filter.")
            return

        content = json.dumps({"type": "FeatureCollection", "features": items_out},
                             indent=2, ensure_ascii=False)

        def _on_saved(path):
            self._log_write(f"[Export] STAC JSON: {path}\n")
            messagebox.showinfo("Export erfolgreich",
                                f"{len(items_out)} Item(s)  |  {asset_count} Asset(s)\n{path}")

        ExportPreviewDialog(
            self, self._dark, "Item - STAC JSON exportieren", content,
            initialfile=f"item_STAC_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.json",
            filetypes=[("JSON", "*.json"), ("Alle Dateien", "*.*")],
            defaultextension=".json", on_saved=_on_saved,
        )

    _LARGE_ASSET_HINT = (
        '  >50GB - Download nur per HTTP Range-Requests möglich (CloudFront-'
        'Limit), siehe swisstopo-Anleitung "Downloading Large Assets (> 50 GB)": '
        'https://docs.geo.admin.ch/download-data/stac-api/large-assets.html'
    )

    def _asset_is_large(self, item_id: str, asset_key: str) -> bool:
        """True, wenn eine vorherige HEAD-Prüfung das Asset als > 50 GB
        identifiziert hat (Status -4, siehe check_asset_info)."""
        info = self._asset_info.get(item_id, {}).get(asset_key)
        if not info:
            return False
        if info.get("status") == -4:
            return True
        sz = info.get("size_bytes")
        return bool(sz and sz > LARGE_ASSET_THRESHOLD_BYTES)

    def _create_download_links(self):
        if not self._visible_items:
            messagebox.showwarning("Keine Daten", "Keine Items geladen.")
            return
        if self._show_no_desc:
            self._create_href_list_no_desc()
            return

        env   = self._env_var.get()
        exts  = self._active_extensions()
        terms = self._active_terms()
        _pfx  = COLLECTION_ID + "_"
        blocks      = []
        asset_count = 0
        large_count = 0
        # Neuestes Item zuoberst – gleiche Reihenfolge wie in der Baumansicht
        for item in sorted(self._visible_items, key=stac_item_acq_date, reverse=True):
            iid     = item["id"]
            display = iid[len(_pfx):] if iid.startswith(_pfx) else iid
            year    = stac_item_year(item)
            area    = stac_item_area(item)
            assets  = item.get("assets", {})
            asset_entries = []
            for ak, aval in assets.items():
                href = aval.get("href", "")
                if not self._asset_matches(href, ak, exts, terms):
                    continue
                if not self._is_checked(f"asset::{iid}::{ak}"):
                    continue
                asset_entries.append((ak, href))
            if not asset_entries:
                continue
            asset_entries.sort(key=lambda e: e[0])
            info = " ".join(v for v in (year, area) if v)
            lines = [
                f"info: {info}",
                # Item-Zeile trägt zusätzlich den STAC-Browser-Link, damit der
                # Kunde neben den reinen Download-Hrefs auch die Metadaten-
                # Ansicht des Items erreicht.
                f"item: {display}; {browser_url(env, iid, include_lang=False)}",
                "asset: ",
            ]
            for i, (ak, href) in enumerate(asset_entries):
                # Leerzeile zwischen den Assets hält Name und href als Paar
                # zusammen – auch wenn der Editor lange URLs umbricht.
                if i:
                    lines.append("")
                lines.append(ak)
                lines.append(f"- {href}")
                asset_count += 1
                if self._asset_is_large(iid, ak):
                    lines.append(self._LARGE_ASSET_HINT)
                    large_count += 1
            blocks.append("\n".join(lines))

        if not blocks:
            messagebox.showwarning("Keine Auswahl", "Keine ausgewählten Assets nach Filter.")
            return

        content = "\n\n\n".join(blocks) + "\n"

        def _on_saved(path):
            self._log_write(f"[Export] Download-Links: {path}\n")
            extra = f"  (davon {large_count} > 50GB)" if large_count else ""
            messagebox.showinfo("Export erfolgreich",
                                f"{asset_count} Asset-Link(s) exportiert{extra}.\n{path}")

        ExportPreviewDialog(
            self, self._dark, "Download-Links exportieren", content,
            initialfile=f"download_links_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.txt",
            filetypes=[("Textdatei", "*.txt"), ("Alle Dateien", "*.*")],
            defaultextension=".txt", on_saved=_on_saved,
        )

    def _create_href_list_no_desc(self):
        """Reine href-Liste (eine URL pro Zeile, ohne weiteren Text) der
        ausgewählten Assets ohne Description – direkt lesbar von
        topo-STACassetEditor ('Aus TXT-Datei laden…' / read_hrefs)."""
        exts  = self._active_extensions()
        terms = self._active_terms()
        hrefs: List[str] = []
        seen = set()
        for item in sorted(self._visible_items, key=stac_item_acq_date, reverse=True):
            iid = item["id"]
            for ak, aval in sorted(item.get("assets", {}).items()):
                href = aval.get("href", "")
                if (not href
                        or not self._asset_matches(href, ak, exts, terms)
                        or not self._asset_lacks_description(ak, aval)
                        or not self._is_checked(f"asset::{iid}::{ak}")
                        or href in seen):
                    continue
                seen.add(href)
                hrefs.append(href)

        if not hrefs:
            messagebox.showwarning("Keine Auswahl",
                                   "Keine ausgewählten Assets ohne Description.")
            return

        content = "\n".join(hrefs) + "\n"
        env = self._env_var.get()

        def _on_saved(path):
            self._log_write(f"[Export] href-Liste Assets ohne Description ({env}): {path}\n")
            messagebox.showinfo("Export erfolgreich",
                                f"{len(hrefs)} Asset-href(s) exportiert.\n{path}")

        ExportPreviewDialog(
            self, self._dark, "Asset-hrefs ohne Description exportieren", content,
            initialfile=f"asset_hrefs_ohne_description_{env}_"
                        f"{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.txt",
            filetypes=[("Textdatei", "*.txt"), ("Alle Dateien", "*.*")],
            defaultextension=".txt", on_saved=_on_saved,
        )

    # ── ASSET-Download ────────────────────────────────────────────────────────

    @staticmethod
    def _sanitize_filename(name: str) -> str:
        return re.sub(r'[<>:"/\\|?*]', "_", name)

    def _download_assets(self):
        tasks = [
            (d["item_id"], d["asset_key"], d["href"])
            for nid, d in self._nodes.items()
            if d["kind"] == "asset" and d.get("href") and self._is_checked(nid)
        ]
        if not tasks:
            messagebox.showwarning("Keine Auswahl", "Keine Assets ausgewählt.")
            return

        dest_dir = filedialog.askdirectory(title="Zielordner für Download wählen")
        if not dest_dir:
            return

        if not messagebox.askyesno(
                "Download starten",
                f"{len(tasks)} Asset(s) werden nach\n{dest_dir}\n"
                f"heruntergeladen (ein Unterordner pro Item). Assets > 50GB "
                f"werden automatisch per Range-Requests geladen. Fortfahren?"):
            return

        self._download_btn.config(state="disabled", style="TButton")
        orig_text = self._start_btn_spinner(self._download_btn, "Download läuft …")
        threading.Thread(target=self._worker_download,
                          args=(tasks, dest_dir, orig_text), daemon=True).start()

    def _download_progress_cb(self, ak: str):
        """Baut einen throttled progress_cb (max. alle 5s bzw. bei Prozent-
        wechsel eine Logzeile) für download_asset()."""
        state = {"t": 0.0, "pct": -1}

        def cb(downloaded: int, total: Optional[int]):
            now = time.monotonic()
            pct = (downloaded * 100 // total) if total else None
            if pct == state["pct"] and now - state["t"] < 5.0:
                return
            state["t"], state["pct"] = now, pct
            if total:
                msg = f"    {ak}: {pct}%  ({_fmt_size(downloaded)} / {_fmt_size(total)})\n"
            else:
                msg = f"    {ak}: {_fmt_size(downloaded)}\n"
            self.after(0, lambda: self._log_write(msg))
        return cb

    def _worker_download(self, tasks: List[Tuple[str, str, str]], dest_dir: str,
                          orig_text: str):
        ok_cnt = err_cnt = skip_cnt = 0
        tot_bytes = 0

        for iid, ak, href in tasks:
            item_dir = Path(dest_dir) / self._sanitize_filename(iid)
            item_dir.mkdir(parents=True, exist_ok=True)
            fname = Path(urlparse(href).path).name or self._sanitize_filename(ak)
            dest_path = item_dir / fname

            if dest_path.exists():
                skip_cnt += 1
                self._log_write(
                    f"[Download] {iid} / {ak}: bereits vorhanden – übersprungen "
                    f"({dest_path})\n")
                continue

            self._log_write(f"[Download] {iid} / {ak}  →  {dest_path}\n")
            tmp_path = dest_path.with_name(dest_path.name + ".part")
            result = download_asset(href, str(tmp_path),
                                    progress_cb=self._download_progress_cb(ak))
            if result["ok"]:
                tmp_path.rename(dest_path)
                ok_cnt    += 1
                tot_bytes += result["bytes"]
                self._log_write(
                    f"[Download] {iid} / {ak}: OK ({_fmt_size(result['bytes'])})\n")
            else:
                err_cnt += 1
                if tmp_path.exists():
                    tmp_path.unlink()
                self._log_write(
                    f"[Download] {iid} / {ak}: FEHLER – {result['error']}\n")

        self._log_write(
            f"[Download] Fertig: ✓ {ok_cnt}  ✗ {err_cnt}  ⏭ {skip_cnt} übersprungen  "
            f"|  {_fmt_size(tot_bytes)} geladen\n")
        self.after(0, lambda: self._stop_btn_spinner(self._download_btn, orig_text))
        self.after(0, lambda: self._download_btn.config(
            state="normal", style="Green.TButton" if err_cnt == 0 else "TButton"))

    def _open_map_viewer(self):
        if not self._visible_items:
            messagebox.showwarning("Keine Daten", "Keine Items geladen.")
            return

        exts    = self._active_extensions()
        terms   = self._active_terms()
        targets = []
        for item in self._visible_items:
            iid    = item["id"]
            assets = item.get("assets", {})
            for ak, aval in assets.items():
                href = aval.get("href", "")
                if not self._asset_matches(href, ak, exts, terms):
                    continue
                if not self._is_checked(f"asset::{iid}::{ak}"):
                    continue
                if is_cog_asset(href) or is_ebo_ebn_asset(ak) or is_ebo_ebn_asset(href):
                    targets.append((item, ak, href))

        if not targets:
            messagebox.showwarning(
                "Keine darstellbaren Assets",
                "Keine ausgewählten Assets sind als GeoTIFF (.tif/.tiff) oder als "
                "EBO/EBN-Foto (zugehöriges Tages-KML) im Kartenviewer darstellbar.")
            return

        self._log_write(f"[Kartenviewer] Löse Layer für {len(targets)} Asset(s) auf …\n")
        orig_map_text = self._start_btn_spinner(self._map_viewer_btn, "Löse Layer auf …")
        self._map_viewer_btn.config(state="disabled")
        threading.Thread(target=self._worker_open_map_viewer,
                          args=(targets, orig_map_text), daemon=True).start()

    def _worker_open_map_viewer(self, targets: List[Tuple[Dict, str, str]], orig_map_text: str):
        layers   = []
        bboxes   = []
        seen_kml = set()
        skipped  = 0
        for item, _ak, href in targets:
            if is_cog_asset(href):
                layers.append(f"COG|{href}")
                bboxes.append(item.get("bbox"))
                continue
            kml_href = self._find_ebo_ebn_kml_href(item)
            if kml_href and kml_href not in seen_kml:
                seen_kml.add(kml_href)
                layers.append(f"KML|{kml_href}")
            elif not kml_href:
                skipped += 1

        def _finish():
            self._stop_btn_spinner(self._map_viewer_btn, orig_map_text)
            self._map_viewer_btn.config(state="normal")
            if not layers:
                messagebox.showwarning(
                    "Kein Layer gefunden",
                    "Für die ausgewählten Assets konnte kein darstellbarer "
                    "Layer (COG/KML) ermittelt werden.")
                return
            # Nur über die COG-Bboxen zoomen (nicht über die der KML-Tages-
            # übersichten – die Bbox des einzelnen Foto-Items wäre für die
            # Tagesübersicht keine sinnvolle Zoomstufe, s. embed_viewer_url).
            url = map_viewer_url(layers, union_bbox(bboxes))
            webbrowser.open(url)
            hinweis = f"  ({skipped} ohne auflösbares Tages-KML übersprungen)" if skipped else ""
            self._log_write(f"[Kartenviewer] {len(layers)} Layer geöffnet{hinweis}\n{url}\n")
        self.after(0, _finish)

    def _find_ebo_ebn_kml_href(self, item: Dict) -> Optional[str]:
        """Löst zu einem EBO/EBN-Foto-Item das zugehörige Tagesübersicht-Item
        (fixe Zeit 23595900) auf und liefert dessen KML-Asset-Href. Sucht
        zuerst in den bereits geladenen Items, sonst per Direct-Lookup."""
        sibling_id = ebo_ebn_kml_item_id(item.get("id", ""))
        if not sibling_id:
            return None
        sibling = next((it for it in self._all_items if it.get("id") == sibling_id), None)
        if sibling is None and self._base_url:
            try:
                sibling = get_item_direct(self._base_url, sibling_id)
            except Exception as exc:
                self._log_write(f"[Viewer] KML-Lookup {sibling_id} fehlgeschlagen: {exc}\n")
                return None
        if not sibling:
            return None
        for aval in sibling.get("assets", {}).values():
            href = aval.get("href", "")
            if href.lower().endswith(".kml"):
                return href
        return None

    # ── Angedocktes Viewer-Fenster (Chrome-App-Modus, rechts vom Hauptfenster) ──

    def _checked_asset_nodes(self) -> List[Dict]:
        return [d for nid, d in self._nodes.items()
                if d["kind"] == "asset" and self._is_checked(nid)]

    def _open_viewer_window(self):
        checked = self._checked_asset_nodes()
        if len(checked) != 1:
            messagebox.showinfo(
                "Auswahl erforderlich",
                "Bitte nur ein Asset für die Ansicht im Viewer auswählen. "
                "Bitte treffen Sie eine Auswahl eines Assets.")
            return

        d = checked[0]
        item, ak, href = d["item"], d["asset_key"], d["href"]
        if not (is_cog_asset(href) or is_copc_asset(href)
                or is_ebo_ebn_asset(ak) or is_ebo_ebn_asset(href)):
            messagebox.showwarning(
                "Nicht darstellbar",
                f"Das Asset '{ak}' ist weder ein GeoTIFF (.tif/.tiff), eine "
                "COPC-Punktwolke (.copc.laz) noch ein EBO/EBN-Foto (.jpg) und "
                "kann daher nicht im Viewer dargestellt werden.")
            return

        key = (item["id"], ak)

        if self._viewer_proc and self._viewer_proc.poll() is None:
            if key == self._viewer_shown_key:
                self._reposition_viewer_window()
                return
            self._close_viewer_window()

        if is_copc_asset(href):
            url = self._local_viewer_url("pointcloud", href, ak)
            if url:
                self._launch_viewer_window(url, key, f"{item['id']} (COPC) / {href}")
            return

        if is_cog_asset(href):
            # Format aus dem TIFF-Header bestimmen (Netzwerk, daher im
            # Hintergrundthread): eigener Raster-Viewer, falls er es lesen kann.
            self._log_write(f"[Viewer-Fenster] Prüfe GeoTIFF-Header {item['id']} / {ak} …\n")

            def _probe():
                try:
                    info = probe_geotiff(href)
                except Exception as exc:
                    self._log_write(f"[Viewer-Fenster] Header nicht lesbar ({exc}) – "
                                    "öffne map.geo.admin.ch\n")
                    info = None
                self.after(0, lambda: self._on_cog_probed(item, ak, href, key, info))
            threading.Thread(target=_probe, daemon=True).start()
            return

        # EBO/EBN-Foto: zugehöriges Tages-KML auflösen – ggf. Netzwerkzugriff,
        # daher im Hintergrundthread, um die GUI nicht zu blockieren.
        self._log_write(f"[Viewer-Fenster] Suche Tages-KML zu {item['id']} / {ak} …\n")

        def _worker():
            kml_href = self._find_ebo_ebn_kml_href(item)
            self.after(0, lambda: self._on_kml_resolved_for_viewer(item, ak, key, kml_href))
        threading.Thread(target=_worker, daemon=True).start()

    def _on_kml_resolved_for_viewer(self, item: Dict, ak: str, key: Tuple[str, str],
                                     kml_href: Optional[str]):
        if not kml_href:
            messagebox.showwarning(
                "Kein KML gefunden",
                f"Für {item['id']} / {ak} konnte kein zugehöriges Tages-KML "
                "gefunden werden.")
            return
        self._launch_map_viewer_window(item, "KML", kml_href, key, fit_to_bbox=False)

    def _on_cog_probed(self, item: Dict, ak: str, href: str, key: Tuple[str, str],
                       info: Optional[Dict]):
        """GeoTIFFs im eigenen Raster-Viewer (u.a. 16-bit NRGB und 8-bit RGBN,
        die map.geo.admin.ch falsch darstellt, sowie DSM mit Höhenfarben);
        nicht unterstützte Formate wie bisher in map.geo.admin.ch."""
        if info is not None and raster_viewer_supports(info):
            url = self._local_viewer_url("raster", href, ak)
            if url:
                self._launch_viewer_window(
                    url, key, f"{item['id']} (Raster {info['samples']} "
                              f"Band/Bänder, {info['bits']} bit) / {href}")
            return
        self._launch_map_viewer_window(item, "COG", href, key, fit_to_bbox=True)

    def _local_viewer_url(self, kind: str, href: str, title: str) -> Optional[str]:
        """URL des eigenen Viewers ("pointcloud" für COPC, "raster" für
        GeoTIFFs); startet dafür bei Bedarf den lokalen Viewer-Server
        (nur 127.0.0.1). None bei Fehler."""
        try:
            if self._viewer_server is None:
                self._viewer_server = ViewerServer(open_asset_stream)
                self._sync_viewer_theme()
            self._viewer_server.start()
            if kind == "pointcloud":
                return self._viewer_server.pointcloud_url(href, title=title)
            return self._viewer_server.raster_url(href, title=title)
        except OSError as e:
            messagebox.showerror(
                "Viewer nicht verfügbar",
                f"Der lokale Server für die eigenen Viewer konnte nicht "
                f"gestartet werden:\n{e}")
            return None

    def _sync_viewer_theme(self):
        """Gibt das aktuelle GUI-Theme (Dark/Hell) an die eigenen Viewer
        weiter; ein offener Viewer übernimmt die Farben selbständig."""
        if self._viewer_server is not None:
            self._viewer_server.set_theme("dark" if self._dark else "light",
                                          DARK if self._dark else LIGHT)

    def _viewer_geometry(self) -> Tuple[int, int, int, int]:
        """Position/Grösse (x, y, w, h) des angedockten Viewers: rechts neben
        dem Hauptfenster, gleich gross, mindestens 480×480."""
        x = self.winfo_x() + self.winfo_width()
        y = self.winfo_y()
        w = max(self.winfo_width(), 480)
        h = max(self.winfo_height(), 480)
        return x, y, w, h

    def _launch_map_viewer_window(self, item: Dict, layer_type: str, layer_href: str,
                                   key: Tuple[str, str], fit_to_bbox: bool):
        """Angedockter map.geo.admin.ch-Viewer (Embed) für COG- und KML-Layer."""
        self.update_idletasks()
        _, _, w, h = self._viewer_geometry()
        url = embed_viewer_url(item, f"{layer_type}|{layer_href}", w, h, fit_to_bbox=fit_to_bbox)
        self._launch_viewer_window(url, key, f"{item['id']} ({layer_type}) / {layer_href}")

    def _launch_viewer_window(self, url: str, key: Tuple[str, str], log_label: str):
        if not _WIN32_AVAILABLE:
            messagebox.showerror(
                "Viewer nicht verfügbar",
                "Das angedockte Viewer-Fenster benötigt die Windows-API "
                "(user32.dll) und ist nur unter Windows verfügbar.")
            return
        browser = _find_browser_exe()
        if not browser:
            messagebox.showerror(
                "Viewer nicht verfügbar",
                "Weder Google Chrome noch Microsoft Edge wurden auf diesem Rechner "
                "gefunden. Das Viewer-Fenster benötigt einen der beiden Browser.")
            return

        # Asynchrone Abläufe (Header-Prüfung, KML-Suche) können sich bei
        # schnellem Klicken überholen: immer nur ein angedocktes Fenster.
        if self._viewer_proc and self._viewer_proc.poll() is None:
            self._close_viewer_window()

        self.update_idletasks()
        x, y, w, h = self._viewer_geometry()

        if self._viewer_profile_dir is None:
            self._viewer_profile_dir = tempfile.mkdtemp(prefix="stac_monitor_viewer_")

        try:
            proc = subprocess.Popen([
                browser, f"--app={url}",
                f"--user-data-dir={self._viewer_profile_dir}",
                f"--window-size={w},{h}", f"--window-position={x},{y}",
                "--no-first-run", "--no-default-browser-check",
            ])
        except OSError as e:
            messagebox.showerror("Viewer nicht verfügbar", f"Browser konnte nicht gestartet werden:\n{e}")
            return

        self._viewer_proc        = proc
        self._viewer_hwnd        = None
        self._viewer_shown_key   = key
        self._log_write(f"[Viewer-Fenster] {log_label}\n{url}\n")

        threading.Thread(target=self._wait_and_style_viewer_window,
                          args=(proc.pid,), daemon=True).start()

    def _wait_and_style_viewer_window(self, pid: int):
        """Läuft in einem Hintergrundthread: sucht das neu geöffnete Browser-
        Fenster per PID, entfernt Titelleiste/Rahmen für den angedockten Look.
        Reine win32-Aufrufe auf ein fremdes Fensterhandle – keine Tkinter-
        Widget-Zugriffe, daher unkritisch ausserhalb des Hauptthreads.

        Chrome und Edge (beide Chromium-basiert) nutzen normalerweise die
        Fensterklasse "Chrome_WidgetWin_1"; nach 4s ohne Treffer wird die
        Suche zur Sicherheit auf jedes hinreichend grosse PID-Fenster
        erweitert, falls eine Browser-Variante davon abweicht."""
        hwnd_found = None
        deadline    = time.time() + 8
        broaden_at  = time.time() + 4
        while time.time() < deadline and not hwnd_found:
            strict = time.time() < broaden_at

            def _match(hwnd) -> bool:
                if _win_pid(hwnd) != pid:
                    return False
                if strict:
                    return _win_class_name(hwnd) == "Chrome_WidgetWin_1"
                w, h = _win_size(hwnd)
                return w >= 200 and h >= 200

            hwnd_found = _find_top_window(_match)
            if not hwnd_found:
                time.sleep(0.25)

        if not hwnd_found:
            return

        style = _user32.GetWindowLongW(hwnd_found, _GWL_STYLE)
        _user32.SetWindowLongW(hwnd_found, _GWL_STYLE,
                               style & ~(_WS_CAPTION | _WS_THICKFRAME))

        self._viewer_hwnd = hwnd_found
        self.after(0, self._reposition_viewer_window)

    def _reposition_viewer_window(self):
        if not _WIN32_AVAILABLE or not self._viewer_hwnd:
            return
        if not _user32.IsWindow(self._viewer_hwnd):
            self._viewer_hwnd      = None
            self._viewer_proc      = None
            self._viewer_shown_key = None
            return
        x, y, w, h = self._viewer_geometry()
        _user32.SetWindowPos(
            self._viewer_hwnd, None, x, y, w, h,
            _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED)

    def _on_main_window_configure(self, event):
        if event.widget is not self:
            return
        if self._reposition_job is not None:
            self.after_cancel(self._reposition_job)
        self._reposition_job = self.after(80, self._reposition_viewer_window)

    def _close_viewer_window(self):
        if self._viewer_proc and self._viewer_proc.poll() is None:
            try:
                self._viewer_proc.terminate()
            except OSError:
                pass
        self._viewer_proc      = None
        self._viewer_hwnd      = None
        self._viewer_shown_key = None

    def _on_app_close(self):
        self._close_viewer_window()
        if self._viewer_server is not None:
            self._viewer_server.stop()
        self.destroy()

    # ── Logging ───────────────────────────────────────────────────────────────

    def _log_write(self, text: str):
        def _do():
            self._log.config(state="normal")
            self._log.insert("end", text)
            self._log.see("end")
            self._log.config(state="disabled")
            # Letzte nichtleere Zeile auch eingeklappt sichtbar machen – das ist
            # der Teil des Logs, den man im Alltag tatsächlich braucht.
            lines = [ln for ln in text.strip().splitlines() if ln.strip()]
            if lines:
                self._log_preview_lbl.config(text=lines[-1])
        self.after(0, _do)


# ─── Einstiegspunkt ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    app = StacMonitorApp()
    app.mainloop()
