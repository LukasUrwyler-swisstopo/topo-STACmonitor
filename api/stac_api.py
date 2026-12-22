"""
stac_api.py  –  STAC API Hilfsfunktionen für ch.swisstopo.spezialbefliegungen
(Monitoring-Version: read-only, keine Delete-Funktionen)

Kein Login nötig: Die STAC-API und die Assets sind für Lesezugriffe öffentlich.
"""

import json
import logging
import math
import re
import struct
import time
import requests
import urllib3
from pathlib import Path
from urllib.parse import urljoin
from typing import Dict, List, Optional, Tuple

_log = logging.getLogger(__name__)

# verify=False ist im Bundesnetz nötig, da proxy-bvcol.admin.ch HTTPS mit
# eigenem Zertifikat terminiert (TLS-Interception). Die dadurch bei jedem
# Request ausgelöste InsecureRequestWarning wird deshalb bewusst unterdrückt.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# Firmenproxy für externe Verbindungen (data.geo.admin.ch / sys-data.int.bgdi.ch).
# Quelle: proxys/proxy_config.json (erster Eintrag mit "enabled": true). Fehlt
# die Datei (nicht versioniert) oder ist sie unbrauchbar, gilt der BVCOL-Proxy.
_DEFAULT_PROXY_URL = "http://proxy-bvcol.admin.ch:8080"
_PROXY_CONFIG_PATH = Path(__file__).resolve().parent.parent / "proxys" / "proxy_config.json"


def load_proxy_url(cfg_path: Path = _PROXY_CONFIG_PATH) -> str:
    """Liefert die URL des ersten aktivierten Proxys aus cfg_path, sonst den
    BVCOL-Default."""
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        for entry in cfg.get("proxies", []):
            if entry.get("enabled") and entry.get("url"):
                return entry["url"]
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as exc:
        _log.warning("Proxy-Konfiguration %s unbrauchbar (%s) – verwende %s",
                     cfg_path, exc, _DEFAULT_PROXY_URL)
    return _DEFAULT_PROXY_URL


PROXY_URL = load_proxy_url()
_PROXY = {"http": PROXY_URL, "https": PROXY_URL}

COLLECTION_ID = "ch.swisstopo.spezialbefliegungen"

# CloudFront blockiert HEAD/GET (ohne Range) für Objekte > 50 GB mit Status 400
# (siehe swisstopo-Anleitung "Downloading Large Assets (> 50 GB)"). Solche
# Assets werden per sequenziellen Range-Requests direkt vom S3-Origin geladen.
LARGE_ASSET_THRESHOLD_BYTES = 50 * 1024 ** 3
DEFAULT_DOWNLOAD_CHUNK_BYTES = 20 * 1024 ** 3

# STAC-API-Basis je Umgebung. Pfadsegment ist "v1" (nicht "v1.0" – das liefert
# 404); die API deklariert darunter stac_version "1.0.0". Der abgekündigte
# v0.9-Endpunkt läuft noch parallel, liefert aber die alten Extension-Feldnamen
# (eo:gsd statt gsd, checksum:multihash statt file:checksum).
ENVIRONMENTS = {
    "INT":  "https://sys-data.int.bgdi.ch/api/stac/v1/",
    "PROD": "https://data.geo.admin.ch/api/stac/v1/",
}

# Hash-Routing-Basis des STAC-Browsers je Umgebung (für Kunden-Weitergabe).
# INT läuft direkt auf der Domain-Root, PROD unter /browser/index.html.
_BROWSER_BASE = {
    "INT":  "https://sys-data.int.bgdi.ch/#/collections/{cid}",
    "PROD": "https://data.geo.admin.ch/browser/index.html#/collections/{cid}",
}


def browser_url(env: str, item_id: Optional[str] = None, include_lang: bool = True) -> str:
    """Liefert den STAC-Browser-Link zur Collection, optional zu einem Item.

    ``include_lang=False`` liefert den Link ohne "?.language=en"-Anhängsel,
    z.B. für eine saubere Dokumentation in Exportdateien.
    """
    url = _BROWSER_BASE[env].format(cid=COLLECTION_ID)
    if item_id:
        url += f"/items/{item_id}"
    return (url + "?.language=en") if include_lang else url


# Assets, die map.geo.admin.ch als Cloud-Optimized-GeoTIFF (COG-Layer) direkt
# darstellen kann. Andere Formate (z.B. .copc.laz) unterstützt der Kartenviewer
# über den "layers=COG|..."-Mechanismus nicht.
_COG_EXTENSIONS = (".tif", ".tiff")

_MAP_VIEWER_BASE = "https://map.geo.admin.ch/#/map"


def is_cog_asset(href: str) -> bool:
    """Prüft, ob ein Asset-Href als COG-Layer im map.geo.admin.ch-Kartenviewer
    darstellbar ist (aktuell nur GeoTIFF/.tif/.tiff)."""
    return href.lower().endswith(_COG_EXTENSIONS)


def is_copc_asset(href: str) -> bool:
    """Prüft, ob ein Asset-Href eine Cloud-Optimized-Point-Cloud (.copc.laz)
    ist. Gewöhnliche .laz-Dateien zählen nicht dazu: Nur COPC hat den
    Oktree-Index, über den der Punktwolken-Viewer per HTTP-Range-Request
    gezielt einzelne Detailstufen nachlädt."""
    return (href or "").lower().endswith(".copc.laz")


# EBO/EBN-Fotos (Einzelbild-Oblique/-Nadir) liegen als .jpg vor und sind selbst
# nicht im Kartenviewer darstellbar. Zu jedem Tag gibt es aber ein separates
# "Tagesübersicht"-Item mit fester Zeit "23595900" (23:59:59, unabhängig vom
# Zeitpunkt der einzelnen Fotos) und einem KML-Asset, das alle Fotos dieses
# Tages als Platzhalter enthält – dieses KML wird stattdessen angezeigt.
_EBO_EBN_ASSET_RE  = re.compile(r"-(ebo|ebn)-photo\.jpg$", re.IGNORECASE)
_ITEM_ID_TIME_RE   = re.compile(r"^(?P<prefix>.+t)\d+$", re.IGNORECASE)
_KML_DAILY_SUFFIX  = "23595900"


def is_ebo_ebn_asset(name: str) -> bool:
    """Prüft, ob ein Asset-Key/Href ein EBO- oder EBN-Einzelfoto (.jpg) ist."""
    return bool(_EBO_EBN_ASSET_RE.search(name or ""))


_THUMBNAIL_RE = re.compile(r"thumbnail", re.IGNORECASE)


def is_thumbnail_asset(name: str) -> bool:
    """Prüft, ob ein Asset-Key/Href ein Thumbnail ist (z.B. Asset-Key
    "thumbnail" oder Href "...-thumbnail.jpg"). Thumbnails werden bei der
    HTTP-HEAD-Prüfung übersprungen, da sie die Prüfung stark verlangsamen
    (viele kleine Zusatzdateien) und für die eigentliche Datenkontrolle
    irrelevant sind."""
    return bool(_THUMBNAIL_RE.search(name or ""))


def ebo_ebn_kml_item_id(item_id: str) -> Optional[str]:
    """Leitet aus einer EBO/EBN-Foto-Item-ID (z.B. "ram-2024-06-22t07004200")
    die ID des zugehörigen Tagesübersicht-Items mit dem KML-Asset ab
    (z.B. "ram-2024-06-22t23595900"). None, falls das Muster nicht passt."""
    m = _ITEM_ID_TIME_RE.match(item_id or "")
    return f"{m.group('prefix')}{_KML_DAILY_SUFFIX}" if m else None


def map_viewer_url(layers: List[str], union_bbox: Optional[List[float]] = None,
                    canvas_w: int = 1600, canvas_h: int = 900) -> str:
    """Baut einen map.geo.admin.ch-Link mit den übergebenen, bereits fertig
    formatierten Layer-Ausdrücken (z.B. "COG|<href>", "KML|<href>") als Layer
    (layers=layer1;layer2;...).

    Die Href-Anteile werden unverändert (nicht prozentkodiert) eingesetzt, da
    der Kartenviewer die verschachtelte URL innerhalb des Pipe-getrennten
    Layer-Ausdrucks roh erwartet (analog zu WMS|.../WMTS|...-Syntax).

    ``union_bbox`` (WGS84 [x_min, y_min, x_max, y_max], z.B. die Vereinigung
    der Bbox aller ausgewählten Assets) wird – falls vorhanden – analog zu
    ``embed_viewer_url`` in ``center``/``z`` umgerechnet, damit der Link direkt
    auf die betroffene Fläche zoomt statt auf der Schweiz-Übersicht zu landen
    (dort wäre ein einzelnes COG-Asset nur ein paar Pixel gross und optisch
    nicht von der Karte zu unterscheiden).

    ``bgLayer`` wird wie bei ``embed_viewer_url`` fest gesetzt, da der volle
    Kartenviewer (anders als das saubere Embed-Profil) im Standard-Browser mit
    bestehendem LocalStorage geöffnet wird – ohne expliziten ``bgLayer`` kann
    ein dort gespeicherter alter Zustand den extern übergebenen Layer beim
    Laden verdrängen, so dass der Link nur in einem frischen/Inkognito-Profil
    zuverlässig funktioniert."""
    center_z = _bbox_to_center_zoom(union_bbox, canvas_w, canvas_h)
    return (f"{_MAP_VIEWER_BASE}?lang=de&{center_z}layers={';'.join(layers)}"
            f"&bgLayer=ch.swisstopo.pixelkarte-farbe")


_EMBED_VIEWER_BASE = "https://map.geo.admin.ch/#/embed"

# Fixe Auflösungsstufen (m/Pixel) der LV95-Kartenpyramide von map.geo.admin.ch;
# der URL-Parameter "z" ist ein fraktionaler Index in diese Liste (exponentielle
# Interpolation zwischen den Stufen, analog zur OpenLayers-Zoomlogik des Viewers).
_VIEWER_RESOLUTIONS = [
    4000, 3750, 3500, 3250, 3000, 2750, 2500, 2250, 2000, 1750, 1500, 1250,
    1000, 750, 650, 500, 250, 100, 50, 20, 10, 5, 2.5, 2, 1.5, 1, 0.5, 0.25, 0.1,
]


def _resolution_to_zoom(resolution: float) -> float:
    """Wandelt eine gewünschte Auflösung (m/Pixel) in den fraktionalen
    map.geo.admin.ch Zoom-Level ``z`` um."""
    res = min(_VIEWER_RESOLUTIONS[0], max(_VIEWER_RESOLUTIONS[-1], resolution))
    for i in range(len(_VIEWER_RESOLUTIONS) - 1):
        hi, lo = _VIEWER_RESOLUTIONS[i], _VIEWER_RESOLUTIONS[i + 1]
        if lo <= res <= hi:
            return float(i) if hi == lo else i + math.log(hi / res) / math.log(hi / lo)
    return float(len(_VIEWER_RESOLUTIONS) - 1)


def _wgs84_to_lv95(lon: float, lat: float) -> Tuple[float, float]:
    """Approximationsformel swisstopo (WGS84 -> LV95/EPSG:2056), Genauigkeit
    ca. 1m – für die Kartenzentrierung im Viewer ausreichend, ohne GDAL/pyproj-
    Abhängigkeit (die im ausführenden Python nicht garantiert verfügbar sind).
    Quelle: swisstopo – "Approximate formulas for the transformation between
    Swiss projection coordinates and WGS84"."""
    lat_s = lat * 3600
    lon_s = lon * 3600
    phi = (lat_s - 169028.66) / 10000
    lam = (lon_s - 26782.5) / 10000

    e = (2_600_072.37
         + 211_455.93 * lam
         - 10_938.51 * lam * phi
         - 0.36 * lam * phi ** 2
         - 44.54 * lam ** 3)
    n = (1_200_147.07
         + 308_807.95 * phi
         + 3_745.25 * lam ** 2
         + 76.63 * phi ** 2
         - 194.56 * lam ** 2 * phi
         + 119.79 * phi ** 3)
    return e, n


def _bbox_to_center_zoom(bbox: Optional[List[float]], canvas_w: int, canvas_h: int) -> str:
    """Rechnet eine WGS84-Bbox [x_min, y_min, x_max, y_max] in einen
    ``center=...&z=...&``-URL-Parameterteil für map.geo.admin.ch um (leerer
    String, falls keine/ungültige Bbox), so dass die Bbox mit grosszügigem
    Rand ins Kartenfenster (``canvas_w``x``canvas_h``) passt."""
    if not bbox or len(bbox) < 4:
        return ""
    x_min, y_min = _wgs84_to_lv95(bbox[0], bbox[1])
    x_max, y_max = _wgs84_to_lv95(bbox[2], bbox[3])
    cx, cy = (x_min + x_max) / 2, (y_min + y_max) / 2
    if not _is_lv95_coord(cx, cy):
        return ""
    # Die bbox-basierte Zoomberechnung über _VIEWER_RESOLUTIONS/_resolution_to_zoom
    # ergab in der Praxis viel zu nahe Zoomstufen (z.B. z=13 statt einer sinnvollen
    # Übersicht) – der "z"-Parameter von map.geo.admin.ch folgt offenbar nicht der
    # dort angenommenen Auflösungstabelle. Bis das genau geklärt ist, fest auf
    # z=5 (in der Praxis für die üblichen Asset-Grössen dieser Collection ein
    # sinnvoller, deutlich herausgezoomter Ausschnitt).
    z = 5.0
    return f"center={cx:.2f},{cy:.2f}&z={z:.2f}&"


def union_bbox(bboxes: List[List[float]]) -> Optional[List[float]]:
    """Vereinigt mehrere WGS84-Bboxen [x_min, y_min, x_max, y_max] zu einer
    gemeinsamen Bbox. None, falls die Liste leer ist."""
    valid = [b for b in bboxes if b and len(b) >= 4]
    if not valid:
        return None
    return [min(b[0] for b in valid), min(b[1] for b in valid),
            max(b[2] for b in valid), max(b[3] for b in valid)]


def embed_viewer_url(item: Dict, layer_expr: str, canvas_w: int, canvas_h: int,
                      fit_to_bbox: bool = True) -> str:
    """Baut einen map.geo.admin.ch-Embed-Link (kein Menü/keine Suche, nur Karte
    mit Pan/Zoom) mit ``layer_expr`` (z.B. "COG|<href>" oder "KML|<href>") als
    Layer, nach Möglichkeit bereits auf die Item-Bbox gezoomt (grosszügiger
    Rand, damit das ganze Asset sicher sichtbar ist).

    ``fit_to_bbox=False`` (für KML-Tagesübersichten mit ggf. vielen über ein
    grosses Gebiet verteilten Platzhaltern, wo die Bbox des einzelnen Foto-
    Items keine sinnvolle Zoomstufe ergäbe) überspringt die Zoomberechnung und
    liefert die Standardansicht (Übersicht Schweiz) mit dem Layer."""
    center_z = _bbox_to_center_zoom(item.get("bbox"), canvas_w, canvas_h) if fit_to_bbox else ""
    return (f"{_EMBED_VIEWER_BASE}?lang=de&{center_z}"
            f"layers={layer_expr}&bgLayer=ch.swisstopo.pixelkarte-farbe")


AUFTRAGSTYPEN: Dict[str, str] = {
    "KRY (Kryosphäre)":   "kry",
    "RAM (Rapidmapping)": "ram",
    "Alle":               "",
}

EXT_PRESETS: List[Tuple[str, List[str]]] = [
    ("tif / tiff",      [".tif", ".tiff"]),
    ("copc.laz / laz",  [".copc.laz", ".laz"]),
    ("jpg / jpeg",      [".jpg", ".jpeg"]),
    ("kml",             [".kml"]),
    ("txt",             [".txt"]),
]


# ─── Interne Session-Funktionen ───────────────────────────────────────────────

# None = noch nicht getestet, True/False = Ergebnis des ersten Verbindungsversuchs.
# Ausserhalb des Bundesnetz (z.B. privater Rechner) ist proxy-bvcol.admin.ch nicht
# auflösbar -> nach einmaligem ProxyError auf Direktverbindung umschalten.
_USE_PROXY: Optional[bool] = None

# Gemeinsame Session für Connection-Pooling (Keep-Alive statt neuem TCP/TLS-
# Handshake pro Request) – wichtig für Performance bei Pagination und den
# parallelen HEAD-Checks. requests.Session ist für Multithreading geeignet,
# solange kein gemeinsamer Zustand (Header etc.) zur Laufzeit verändert wird.
_SESSION = requests.Session()
_SESSION.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=16))


def _request(method: str, url: str, **kwargs) -> requests.Response:
    global _USE_PROXY
    call = getattr(_SESSION, method)
    if _USE_PROXY is False:
        return call(url, proxies=None, **kwargs)
    try:
        r = call(url, proxies=_PROXY, **kwargs)
        _USE_PROXY = True
        return r
    except requests.exceptions.ProxyError:
        _USE_PROXY = False
        return call(url, proxies=None, **kwargs)


def _session_get(url: str, params: dict = None) -> requests.Response:
    return _request("get", url, params=params, verify=False, timeout=(30, 60))


# ─── Öffentliche API-Funktionen ───────────────────────────────────────────────

def get_item_direct(base_url: str, item_id: str) -> Optional[Dict]:
    """Holt ein einzelnes Item per exakter ID. Gibt None bei 404 zurück."""
    url = urljoin(base_url, f"collections/{COLLECTION_ID}/items/{item_id.strip()}")
    r = _session_get(url)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def get_collection_items(base_url: str, log_fn=print) -> List[Dict]:
    """Holt alle Items der Collection mit Paginierung."""
    all_items = []
    url    = urljoin(base_url, f"collections/{COLLECTION_ID}/items")
    params = {"limit": 1000}
    while url:
        r = _session_get(url, params)
        r.raise_for_status()
        data = r.json()
        all_items.extend(data.get("features", []))
        nxt = next((lk for lk in data.get("links", []) if lk.get("rel") == "next"), None)
        if nxt:
            url    = nxt["href"]
            params = None
            log_fn(f"  Paginierung … bisher {len(all_items)} Items geladen\n")
        else:
            url = None
    return all_items


def filter_items(items: List[Dict], search_term: str = "") -> List[Dict]:
    """Filtert Items nach Teilstring in der ID (case-insensitive)."""
    if not search_term:
        return items
    term = search_term.lower()
    return [item for item in items if term in item.get("id", "").lower()]


def _probe_large_asset(href: str) -> Optional[int]:
    """Prüft per GET Range: bytes=0-0, ob ein Asset > 50 GB ist (CloudFront
    blockiert HEAD/GET für solche Objekte mit Status 400, siehe swisstopo-
    Anleitung 'Downloading Large Assets (> 50 GB)'). Der Range-Request geht
    direkt an den S3-Origin und liefert bei Erfolg 206 mit Content-Range.
    Gibt die Gesamtgrösse in Bytes zurück, wenn das Asset tatsächlich > 50 GB
    ist, sonst None (dann war der 400er ein echter Fehler)."""
    headers = {"Range": "bytes=0-0"}
    try:
        r = _request("get", href, headers=headers, verify=False,
                    timeout=(5, 15), allow_redirects=True, stream=True)
        r.close()
        if r.status_code != 206:
            return None
        m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
        if not m:
            return None
        total_size = int(m.group(1))
        return total_size if total_size > LARGE_ASSET_THRESHOLD_BYTES else None
    except Exception:
        return None


def check_asset_info(href: str) -> Dict:
    """HEAD-Request auf Asset-URL.
    Gibt dict mit status, size_bytes und last_modified zurück.
    status: HTTP-Code oder negativ (-1=kein href, -2=timeout, -3=exception,
    -4=Asset > 50 GB, von CloudFront korrekterweise mit 400 auf HEAD
    beantwortet – siehe _probe_large_asset)."""
    result: Dict = {"status": -1, "size_bytes": None, "last_modified": None}
    if not href:
        return result
    try:
        r = _request("head", href, verify=False,
                    timeout=(5, 15), allow_redirects=True)
        result["status"] = r.status_code
        cl = r.headers.get("Content-Length", "")
        if cl.isdigit():
            result["size_bytes"] = int(cl)
        lm = r.headers.get("Last-Modified")
        if lm:
            result["last_modified"] = lm

        if r.status_code == 400:
            total_size = _probe_large_asset(href)
            if total_size is not None:
                result["status"]     = -4
                result["size_bytes"] = total_size
    except requests.exceptions.Timeout:
        result["status"] = -2
    except Exception:
        result["status"] = -3
    return result


def open_asset_stream(href: str, byte_range: Optional[str] = None,
                      method: str = "get") -> requests.Response:
    """Öffnet ein Asset als Stream, optional mit HTTP-Range-Header (z.B.
    "bytes=0-65535"), über die gemeinsame Session inkl. Proxy-Fallback.
    Grundlage des lokalen Viewer-Servers (viewer/server.py), der die
    Range-Requests des Punktwolken-Viewers hierüber weiterreicht.
    Der Aufrufer muss die Response schliessen."""
    headers = {"Range": byte_range} if byte_range else {}
    return _request(method, href, headers=headers, verify=False,
                    timeout=(10, 120), allow_redirects=True, stream=True)


# TIFF-Feldtypen (TIFF 6.0 / BigTIFF): Bytes je Wert und struct-Format der
# ganzzahligen Typen, die für die Bildstruktur-Tags vorkommen
_TIFF_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8,
                   11: 4, 12: 8, 16: 8, 17: 8, 18: 8}
_TIFF_INT_FMT = {1: "B", 3: "H", 4: "I", 16: "Q"}
# BitsPerSample, Compression, Photometric, SamplesPerPixel, PlanarConfig,
# Predictor, ExtraSamples, SampleFormat
_TIFF_STRUCTURE_TAGS = (258, 259, 262, 277, 284, 317, 338, 339)


def parse_geotiff_header(data: bytes) -> Dict:
    """Bildstruktur des ersten IFD einer TIFF/BigTIFF aus deren ersten Bytes:
    {"bits", "samples", "photometric", "extra_samples", "compression",
    "sample_format", "predictor", "planar"}. ValueError, falls
    keine TIFF-Datei oder der IFD nicht in ``data`` liegt (bei COGs steht er
    gemäss Spezifikation am Dateianfang)."""
    order = {b"II": "<", b"MM": ">"}.get(bytes(data[:2]))
    if order is None:
        raise ValueError("Keine TIFF-Datei")
    try:
        magic = struct.unpack_from(order + "H", data, 2)[0]
        if magic not in (42, 43):
            raise ValueError(f"Keine TIFF-Datei (Kennung {magic})")
        big = magic == 43
        off_fmt = order + ("Q" if big else "I")
        ifd = struct.unpack_from(off_fmt, data, 8 if big else 4)[0]
        count = struct.unpack_from(order + ("Q" if big else "H"), data, ifd)[0]
        pos = ifd + (8 if big else 2)
        tags: Dict[int, tuple] = {}
        for _ in range(count):
            tag, typ = struct.unpack_from(order + "HH", data, pos)
            n = struct.unpack_from(off_fmt, data, pos + 4)[0]
            value_pos = pos + (12 if big else 8)
            if tag in _TIFF_STRUCTURE_TAGS and typ in _TIFF_INT_FMT:
                if _TIFF_TYPE_SIZE[typ] * n > (8 if big else 4):
                    value_pos = struct.unpack_from(off_fmt, data, value_pos)[0]
                tags[tag] = struct.unpack_from(order + _TIFF_INT_FMT[typ] * n, data, value_pos)
            pos += 20 if big else 12
    except struct.error as exc:
        raise ValueError(f"TIFF-Header unvollständig ({exc})") from exc
    return {
        "bits": max(tags.get(258, (1,))),
        "samples": tags.get(277, (1,))[0],
        "photometric": tags.get(262, (1,))[0],
        "extra_samples": list(tags.get(338, ())),
        "compression": tags.get(259, (1,))[0],
        "sample_format": tags.get(339, (1,))[0],
        "predictor": tags.get(317, (1,))[0],
        "planar": tags.get(284, (1,))[0],
    }


def probe_geotiff(href: str, probe_bytes: int = 65536) -> Dict:
    """Liest per Range-Request den Header einer (Cloud-Optimized) GeoTIFF und
    liefert ihre Bildstruktur (siehe parse_geotiff_header)."""
    resp = open_asset_stream(href, f"bytes=0-{probe_bytes - 1}")
    try:
        if resp.status_code not in (200, 206):
            raise ValueError(f"HTTP {resp.status_code}")
        # Auch bei 200 (Range ignoriert) nur den Anfang lesen, nie die ganze Datei
        data = resp.raw.read(probe_bytes, decode_content=True)
    finally:
        resp.close()
    return parse_geotiff_header(data)


# Kompressionen, die der Raster-Viewer (viewer/static/js/cog-worker.js) liest:
# keine, LZW, JPEG, Deflate (alt und neu)
_RASTER_VIEWER_COMPRESSIONS = (1, 5, 7, 8, 32946)


def raster_viewer_supports(info: Dict) -> bool:
    """Ob der eigene Raster-Viewer die COG darstellen kann – dann öffnet
    "GUI Viewer öffnen" sie dort (mit Landeskarte als Hintergrund), sonst wie
    bisher in map.geo.admin.ch. Abgedeckt: 8/16 bit mit 1, 3 oder 4 Bändern
    (Hillshade, DOP, NRGB, RGBN) und einbandige 32-bit-Gleitkomma-Raster
    (DSM); JPEG nur 8 bit mit 1 oder 3 Bändern."""
    compression = info.get("compression", 1)
    if compression not in _RASTER_VIEWER_COMPRESSIONS or info.get("planar", 1) != 1:
        return False
    bits, samples = info["bits"], info["samples"]
    if compression == 7 and (bits != 8 or samples not in (1, 3)):
        return False
    predictor = info.get("predictor", 1)
    if info.get("sample_format", 1) == 3:
        return bits == 32 and samples == 1 and predictor in (1, 3)
    if info.get("sample_format", 1) != 1:
        return False
    return bits in (8, 16) and samples in (1, 3, 4) and predictor in (1, 2)


_DOWNLOAD_READ_CHUNK = 16 * 1024 * 1024  # 16 MB Lesepuffer für Stream-Downloads


def _iter_response_to_file(r: requests.Response, fh, offset: int,
                            downloaded: int, total: Optional[int], progress_cb) -> int:
    """Schreibt eine Response ab `offset` in die (bereits geöffnete) Datei und
    ruft dabei progress_cb(gesamt_downloaded, total) auf. Gibt die neue
    downloaded-Summe zurück."""
    fh.seek(offset)
    for data in r.iter_content(chunk_size=_DOWNLOAD_READ_CHUNK):
        if not data:
            continue
        fh.write(data)
        downloaded += len(data)
        if progress_cb:
            progress_cb(downloaded, total)
    return downloaded


def _download_stream(href: str, dest_path: str, progress_cb=None) -> Dict:
    """Normaler Download per GET-Stream (Assets ≤ 50 GB)."""
    r = _request("get", href, verify=False, timeout=(30, 300),
                allow_redirects=True, stream=True)
    if r.status_code != 200:
        r.close()
        return {"ok": False, "bytes": 0, "error": f"HTTP {r.status_code}"}

    total = None
    cl = r.headers.get("Content-Length", "")
    if cl.isdigit():
        total = int(cl)

    with open(dest_path, "wb") as fh:
        downloaded = _iter_response_to_file(r, fh, 0, 0, total, progress_cb)
    r.close()
    return {"ok": True, "bytes": downloaded, "error": None}


def _download_ranged(href: str, dest_path: str, total_size: int,
                      chunk_size: int, progress_cb=None) -> Dict:
    """Download eines Assets > 50 GB per sequenziellen HTTP-Range-Requests
    (siehe swisstopo-Anleitung 'Downloading Large Assets (> 50 GB)'), mit
    kurzem Retry pro Chunk analog zum dort dokumentierten range_download.py."""
    downloaded = 0
    with open(dest_path, "wb") as fh:
        offset = 0
        while offset < total_size:
            end = min(offset + chunk_size - 1, total_size - 1)
            headers = {"Range": f"bytes={offset}-{end}"}
            last_error = None
            for attempt in range(3):
                try:
                    r = _request("get", href, headers=headers, verify=False,
                                timeout=(30, 600), allow_redirects=True, stream=True)
                    if r.status_code not in (200, 206):
                        r.close()
                        return {"ok": False, "bytes": downloaded,
                                "error": f"HTTP {r.status_code} (Chunk {offset}-{end})"}
                    downloaded = _iter_response_to_file(r, fh, offset, downloaded,
                                                        total_size, progress_cb)
                    r.close()
                    last_error = None
                    break
                except Exception as exc:
                    last_error = str(exc)
                    time.sleep(2 ** attempt)
            if last_error is not None:
                return {"ok": False, "bytes": downloaded, "error": last_error}
            offset = end + 1
    return {"ok": True, "bytes": downloaded, "error": None}


def download_asset(href: str, dest_path: str, progress_cb=None,
                    chunk_size: int = DEFAULT_DOWNLOAD_CHUNK_BYTES) -> Dict:
    """Lädt ein Asset nach dest_path herunter. Erkennt Assets > 50 GB
    automatisch (HEAD liefert dafür 400, siehe check_asset_info/
    _probe_large_asset) und lädt diese per Range-Requests, alle anderen per
    normalem GET-Stream.
    progress_cb(downloaded_bytes, total_bytes_or_None) wird laufend
    aufgerufen. Gibt {"ok": bool, "bytes": int, "error": Optional[str]}
    zurück."""
    try:
        r = _request("head", href, verify=False, timeout=(5, 15), allow_redirects=True)

        if r.status_code == 400:
            total_size = _probe_large_asset(href)
            if total_size is not None:
                return _download_ranged(href, dest_path, total_size,
                                        chunk_size, progress_cb)
            return {"ok": False, "bytes": 0, "error": "HTTP 400"}

        if r.status_code != 200:
            return {"ok": False, "bytes": 0, "error": f"HTTP {r.status_code}"}

        return _download_stream(href, dest_path, progress_cb)
    except requests.exceptions.Timeout:
        return {"ok": False, "bytes": 0, "error": "timeout"}
    except Exception as exc:
        return {"ok": False, "bytes": 0, "error": str(exc)}


def stac_item_acq_date(item: Dict) -> str:
    """Gibt das Aufnahmedatum aus der Item-ID zurück (Format: YYYY-MM-DD)."""
    m = re.search(r"(20\d{2}-\d{2}-\d{2})", item.get("id", ""))
    if m:
        return m.group(1)
    return item.get("properties", {}).get("datetime", "")


def stac_item_year(item: Dict) -> str:
    """Extrahiert das Aufnahmejahr aus der Item-ID."""
    m = re.search(r"\b(20\d{2})\b", item.get("id", ""))
    if m:
        return m.group(1)
    m = re.search(r"\b(20\d{2})\b", item.get("properties", {}).get("datetime", ""))
    return m.group(1) if m else ""


# Bekannte Schlüssel im "Key: Value, Key: Value, ..."-Format der Asset-Description
# (z.B. "Area: RANDA, TerrainModel: ..., Acquisition time: t1,t2,t3, LineId: ...").
# Einzelne Werte (Acquisition time, LineId) enthalten selbst Kommas – ein Split
# ausschliesslich anhand dieser bekannten Schlüssel verhindert falsches Zerteilen.
_ASSET_DESC_KEYS = [
    "Area", "TerrainModel", "SourceReferenceSystem", "CameraSystem",
    "Acquisition time", "LineId", "Commentary",
]


def parse_asset_description(description: str) -> Dict[str, str]:
    """Zerlegt die Asset-Description in ein Dict der bekannten Schlüssel."""
    if not description:
        return {}
    pattern = r"(" + "|".join(re.escape(k) for k in _ASSET_DESC_KEYS) + r"):\s*"
    matches = list(re.finditer(pattern, description))
    result: Dict[str, str] = {}
    for i, m in enumerate(matches):
        start = m.end()
        end   = matches[i + 1].start() if i + 1 < len(matches) else len(description)
        result[m.group(1)] = description[start:end].rstrip(", ").strip()
    return result


def asset_area(asset: Dict) -> str:
    """Extrahiert den 'Area'-Wert aus der Asset-Description, falls vorhanden."""
    return parse_asset_description(asset.get("description", "")).get("Area", "")


def stac_item_area(item: Dict) -> str:
    """Gibt den AOI-Namen zurück: zuerst aus Item-Properties (falls vorhanden),
    sonst aus der Description des ersten passenden Assets."""
    props = item.get("properties", {})
    for key in ("area", "aoi", "area_name", "region"):
        val = str(props.get(key, "")).strip()
        if val:
            return val.upper()
    for asset in item.get("assets", {}).values():
        area = asset_area(asset)
        if area:
            return area.upper()
    return ""


# ─── STAC-1.0.0-Item-Export ────────────────────────────────────────────────────
#
# Die Items dieses Tools stammen bereits als vollständige, valide STAC-1.0.0-
# Features direkt von der swisstopo-STAC-API (data.geo.admin.ch / sys-data.int.
# bgdi.ch) – inkl. geometry/bbox bereits in WGS84 (EPSG:4326), wie von der STAC-
# Spec zwingend gefordert. Es gibt im Tool aktuell keine LV95(EPSG:2056)-Daten.
# Die folgende Transformation ist daher eine reine Absicherung für den Fall,
# dass geometry/bbox eines Items (z.B. aus einer künftigen Datenquelle) doch in
# LV95 vorliegen – im Normalfall ist sie ein No-Op (Passthrough).

# Wertebereich LV95 (EPSG:2056): Easting E ~2.48–2.84 Mio, Northing N ~1.07–1.30
# Mio. Damit eindeutig von WGS84 Lon/Lat (-180..180 / -90..90) unterscheidbar.
_LV95_E_RANGE = (2_400_000, 2_900_000)
_LV95_N_RANGE = (1_000_000, 1_400_000)


def _is_lv95_coord(x: float, y: float) -> bool:
    """Prüft, ob ein Koordinatenpaar plausibel im LV95-Wertebereich (EPSG:2056) liegt."""
    return _LV95_E_RANGE[0] <= x <= _LV95_E_RANGE[1] and _LV95_N_RANGE[0] <= y <= _LV95_N_RANGE[1]


def _lv95_to_wgs84_transform():
    """Baut die Koordinatentransformation LV95 (EPSG:2056) -> WGS84 (EPSG:4326)
    via osgeo.osr. Lazy Import: osgeo wird nur geladen, wenn tatsächlich LV95-
    Koordinaten erkannt werden, damit das Tool ohne osgeo4w-Umgebung lauffähig
    bleibt, solange keine LV95-Transformation nötig ist."""
    from osgeo import osr
    quelle = osr.SpatialReference()
    quelle.ImportFromEPSG(2056)
    ziel = osr.SpatialReference()
    ziel.ImportFromEPSG(4326)
    # Zwingend setzen: sonst liefert osr (X=lat, Y=lon) statt der von GeoJSON/STAC
    # verlangten Reihenfolge [lon, lat] -> ohne dies wären geometry/bbox vertauscht.
    ziel.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return osr.CoordinateTransformation(quelle, ziel)


def _transform_coords(coords, transform):
    """Transformiert rekursiv verschachtelte GeoJSON-Koordinaten (Polygon etc.)
    von LV95 nach WGS84. Koordinaten ausserhalb des LV95-Wertebereichs (bereits
    WGS84) werden unverändert durchgereicht."""
    if isinstance(coords[0], (int, float)):
        x, y = coords[0], coords[1]
        if _is_lv95_coord(x, y):
            lon, lat, _ = transform.TransformPoint(x, y)
            return [lon, lat]
        return [x, y]
    return [_transform_coords(c, transform) for c in coords]


def _flatten_points(coords):
    """Liefert alle [lon, lat]-Punkte einer (verschachtelten) GeoJSON-Koordinatenliste."""
    if isinstance(coords[0], (int, float)):
        yield coords
    else:
        for c in coords:
            yield from _flatten_points(c)


def _ensure_wgs84(geometry: Optional[Dict], bbox: Optional[List[float]]) -> Tuple[Optional[Dict], Optional[List[float]]]:
    """Stellt sicher, dass geometry/bbox in WGS84 (EPSG:4326) vorliegen, wie von
    STAC 1.0.0 zwingend gefordert. Normalfall: Koordinaten sind bereits WGS84 ->
    No-Op. Nur falls die Koordinaten im LV95-Wertebereich liegen, wird via
    osgeo.osr nach WGS84 transformiert und die bbox neu aus der Geometrie berechnet."""
    if not geometry or not geometry.get("coordinates"):
        return geometry, bbox

    coords = geometry["coordinates"]
    erster_punkt = next(_flatten_points(coords), None)
    if not erster_punkt or not _is_lv95_coord(erster_punkt[0], erster_punkt[1]):
        return geometry, bbox

    transform = _lv95_to_wgs84_transform()
    neue_coords = _transform_coords(coords, transform)
    neue_geometry = {**geometry, "coordinates": neue_coords}
    punkte = list(_flatten_points(neue_coords))
    lons = [p[0] for p in punkte]
    lats = [p[1] for p in punkte]
    neue_bbox = [min(lons), min(lats), max(lons), max(lats)]
    return neue_geometry, neue_bbox


# ─── Räumlicher Filter (Extent in LV95) ───────────────────────────────────────

# Landeskarte als Basiskarte der Extent-Auswahl. WMS statt WMTS: Tk kann ohne
# Zusatzbibliothek (Pillow) nur PNG/GIF darstellen, die WMTS-Kacheln sind JPEG.
_WMS_URL = "https://wms.geo.admin.ch/"
BASEMAP_LAYER = "ch.swisstopo.pixelkarte-farbe"
# Gesamtansicht Schweiz in LV95 (E_min, N_min, E_max, N_max)
SWISS_EXTENT_LV95 = (2_480_000.0, 1_070_000.0, 2_840_000.0, 1_300_000.0)

Extent = Tuple[float, float, float, float]
Ring = List[Tuple[float, float]]


def fetch_basemap_png(extent: Extent, width: int, height: int) -> bytes:
    """Landeskarte per WMS-GetMap (EPSG:2056) als PNG für den Ausschnitt
    extent (E_min, N_min, E_max, N_max) in width x height Pixel. Bei WMS 1.3.0
    folgt die BBOX der Achsenreihenfolge des CRS – bei EPSG:2056 Ost, Nord."""
    params = {
        "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap",
        "LAYERS": BASEMAP_LAYER, "STYLES": "", "CRS": "EPSG:2056",
        "BBOX": ",".join("{:.1f}".format(v) for v in extent),
        "WIDTH": int(width), "HEIGHT": int(height), "FORMAT": "image/png",
    }
    r = _request("get", _WMS_URL, params=params, verify=False, timeout=(15, 60))
    r.raise_for_status()
    # Fehler meldet der WMS als XML (ServiceException), teils mit Status 200
    if not r.headers.get("Content-Type", "").startswith("image/png"):
        raise ValueError("WMS-Antwort ist kein PNG: " + r.text[:200])
    return r.content


def _to_lv95(x: float, y: float) -> Tuple[float, float]:
    """Punkt nach LV95: liegt er bereits im LV95-Wertebereich, unverändert,
    sonst als WGS84 (lon, lat) per swisstopo-Näherungsformel (~1 m)."""
    return (x, y) if _is_lv95_coord(x, y) else _wgs84_to_lv95(x, y)


def item_rings_lv95(item: Dict) -> List[Ring]:
    """Geometrie des Items als Ringe in LV95: Polygon/MultiPolygon als
    Flächenringe, Point/MultiPoint als Ein-Punkt-'Ringe' (in der Collection
    die grosse Mehrheit, v.a. RAM-Fotos). Andere Typen: bbox als Rechteck.
    Leere Liste, wenn das Item weder Geometrie noch bbox hat (räumlich nicht
    zuordenbar)."""
    geom = item.get("geometry") or {}
    coords = geom.get("coordinates") or []
    gtype = geom.get("type")
    if gtype == "Polygon":
        rings = coords
    elif gtype == "MultiPolygon":
        rings = [ring for poly in coords for ring in poly]
    elif gtype == "Point" and coords:
        rings = [[coords]]
    elif gtype == "MultiPoint":
        rings = [[p] for p in coords]
    else:
        rings = []
    rings = [[_to_lv95(p[0], p[1]) for p in ring] for ring in rings if ring]
    if rings:
        return rings
    bbox = item.get("bbox") or []
    if len(bbox) not in (4, 6):
        return []
    # 2D- oder 3D-bbox: [x_min, y_min, (z_min,) x_max, y_max, (z_max)]
    half = len(bbox) // 2
    x0, y0, x1, y1 = bbox[0], bbox[1], bbox[half], bbox[half + 1]
    return [[_to_lv95(x0, y0), _to_lv95(x1, y0), _to_lv95(x1, y1), _to_lv95(x0, y1)]]


def _segment_hits_extent(x0: float, y0: float, x1: float, y1: float,
                         extent: Extent) -> bool:
    """True, wenn die Strecke das Rechteck schneidet oder darin liegt
    (Clipping nach Liang-Barsky)."""
    e0, n0, e1, n1 = extent
    dx, dy = x1 - x0, y1 - y0
    t_in, t_out = 0.0, 1.0
    for p, q in ((-dx, x0 - e0), (dx, e1 - x0), (-dy, y0 - n0), (dy, n1 - y0)):
        if p == 0:
            if q < 0:          # parallel zur Kante und ausserhalb
                return False
            continue
        t = q / p
        if p < 0:
            t_in = max(t_in, t)
        else:
            t_out = min(t_out, t)
        if t_in > t_out:
            return False
    return True


def _point_in_rings(x: float, y: float, rings: List[Ring]) -> bool:
    """Punkt-in-Polygon nach der Gerade-ungerade-Regel über alle Ringe –
    Löcher (innere Ringe) werden damit korrekt ausgespart."""
    inside = False
    for ring in rings:
        for (xi, yi), (xj, yj) in zip(ring, ring[-1:] + ring[:-1]):
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                inside = not inside
    return inside


def rings_intersect_extent(rings: List[Ring], extent: Extent) -> bool:
    """True, wenn die Fläche das Rechteck schneidet oder berührt (wie der
    bbox-Parameter der STAC-API: 'intersects', nicht 'within'). Entweder
    verläuft eine Kante (teilweise) im Rechteck – das deckt auch Flächen ganz
    im Rechteck ab – oder das Rechteck liegt ganz in der Fläche; dann liegt
    auch sein Mittelpunkt darin. Ein-Punkt-Ringe (Punktgeometrie) ergeben
    eine Kante der Länge 0, also einen Punkt-im-Rechteck-Test."""
    e0, n0, e1, n1 = extent
    pts = [p for ring in rings for p in ring]
    if not pts:
        return False
    # Schneller Ausschluss über die Ausdehnung der Fläche
    if (max(p[0] for p in pts) < e0 or min(p[0] for p in pts) > e1
            or max(p[1] for p in pts) < n0 or min(p[1] for p in pts) > n1):
        return False
    for ring in rings:
        for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
            if _segment_hits_extent(x0, y0, x1, y1, extent):
                return True
    return _point_in_rings((e0 + e1) / 2, (n0 + n1) / 2, rings)


def item_intersects_extent(item: Dict, extent: Extent) -> bool:
    """True, wenn die Fläche des Items den Extent (LV95) schneidet."""
    return rings_intersect_extent(item_rings_lv95(item), extent)


# Präfix der Extension-Felder -> Schema-URI, für die Deklaration in
# "stac_extensions". Die swisstopo-API liefert Extension-Felder (proj:epsg,
# file:checksum), deklariert sie aber nicht – ohne Deklaration beanstanden
# Validatoren (stac-validator, pystac) das exportierte Item.
#
# Projection bewusst v1.1.0 und nicht v2.0.0: v2 hat proj:epsg durch proj:code
# ersetzt, die API liefert weiterhin proj:epsg.
#
# Nur Extensions mit tatsächlich publiziertem Schema sind aufgeführt. Für die
# v0.9-Felder eo:gsd und checksum:multihash gibt es keines: eo:gsd wurde in der
# EO-Extension durch das Common-Metadata-Feld gsd ersetzt (so liefert es v1
# heute auch), und die Checksum-Extension wurde zugunsten der File-Extension
# zurückgezogen. Felder mit unbekanntem Präfix werden daher übersprungen.
_EXTENSION_SCHEMAS = {
    "proj": "https://stac-extensions.github.io/projection/v1.1.0/schema.json",
    "file": "https://stac-extensions.github.io/file/v2.1.0/schema.json",
}


# Die File-Extension verlangt file:checksum als Hex in Kleinschreibung
# (Pattern ^[a-f0-9]+$), die swisstopo-API liefert den Multihash aber in
# Grossschreibung – damit scheitert die Schema-Validierung. Hex ist
# case-insensitiv, das Umschreiben ist also verlustfrei und betrifft nur den
# Export (Upstream-Thema: beim Wechsel von checksum:multihash auf file:checksum
# wurde die Schreibweise nicht mit angepasst).
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _normalize_assets(assets: Dict) -> Dict:
    """Liefert eine Kopie der Assets mit spec-konform kleingeschriebenem
    file:checksum. Bewusst eine Kopie, damit die interne Datenhaltung des Tools
    (die Original-Items der API) unverändert bleibt."""
    normalisiert = {}
    for key, asset in assets.items():
        if isinstance(asset, dict):
            pruefsumme = asset.get("file:checksum")
            if (isinstance(pruefsumme, str) and _HEX_RE.match(pruefsumme)
                    and pruefsumme != pruefsumme.lower()):
                asset = {**asset, "file:checksum": pruefsumme.lower()}
        normalisiert[key] = asset
    return normalisiert


def _collect_extensions(properties: Dict, assets: Dict) -> List[str]:
    """Sammelt die Schema-URIs aller Extensions, deren Felder ("praefix:feld")
    in den Properties oder in mindestens einem Asset vorkommen. Präfixlose
    Felder (z.B. gsd, datetime – Common Metadata) brauchen keine Deklaration.
    Reihenfolge folgt _EXTENSION_SCHEMAS, ist also stabil."""
    praefixe = set()
    for container in (properties, *assets.values()):
        if not isinstance(container, dict):
            continue
        for key in container:
            praefix, _, feld = key.partition(":")
            if feld:
                praefixe.add(praefix)
    return [uri for praefix, uri in _EXTENSION_SCHEMAS.items() if praefix in praefixe]


def build_stac_item(item: Dict, assets: Dict) -> Dict:
    """Baut ein valides STAC-1.0.0-Item (GeoJSON Feature) für den Export.

    Übernimmt die STAC-Pflichtfelder aus dem Original-Item (das bereits ein
    valides Item der swisstopo-API ist) und ersetzt nur "assets" durch die vom
    Aufrufer gefilterte Auswahl (z.B. Extension-/Checkbox-Filter im GUI).
    Die interne Datenhaltung des Tools bleibt davon unberührt.

    Damit das Ergebnis gegen die Schemas validiert, kommen zwei Korrekturen
    dazu, die die API selbst nicht liefert: "stac_extensions" wird um die
    tatsächlich benutzten Extensions ergänzt (siehe _EXTENSION_SCHEMAS) und
    file:checksum auf Kleinschreibung normalisiert (siehe _normalize_assets).
    """
    geometry, bbox = _ensure_wgs84(item.get("geometry"), item.get("bbox"))
    assets = _normalize_assets(assets)

    properties = dict(item.get("properties", {}))
    if not properties.get("datetime"):
        # Fallback: Aufnahmedatum aus der Item-ID (siehe stac_item_acq_date),
        # als ISO-8601-UTC-Datetime gemäss STAC-Vorgabe.
        acq = stac_item_acq_date(item)
        properties["datetime"] = f"{acq}T00:00:00Z" if acq else None

    # Vom Original deklarierte Extensions behalten und um die im Export
    # tatsächlich benutzten ergänzen (ohne Duplikate). Bezieht sich auf die
    # gefilterten `assets`, damit nur deklariert wird, was auch drin ist.
    extensions = list(item.get("stac_extensions") or [])
    extensions += [uri for uri in _collect_extensions(properties, assets)
                   if uri not in extensions]

    stac_item: Dict = {
        # Fest auf "1.0.0", unabhängig von der Quell-API-Version: der Export
        # soll immer ein STAC-1.0.0-Item deklarieren (der v1-Endpunkt liefert
        # bereits "1.0.0", der Alt-Endpunkt v0.9 lieferte "0.9.0").
        "type":         "Feature",
        "stac_version": "1.0.0",
        # Position gemäss STAC-Feldreihenfolge direkt nach stac_version;
        # weggelassen, wenn keine Extension benutzt wird (leeres Array wäre
        # laut Spec unzulässig).
        **({"stac_extensions": extensions} if extensions else {}),
        "id":           item.get("id"),
        "geometry":     geometry,
        "bbox":         bbox,
        "properties":   properties,
        "links":        item.get("links", []),
        "assets":       assets,
    }
    if item.get("collection"):
        stac_item["collection"] = item["collection"]
    return stac_item


if __name__ == "__main__":
    print("stac_api.py – STAC Monitoring Modul (read-only)")
    print(f"  Collection:  {COLLECTION_ID}")
    print(f"  Umgebungen:  {list(ENVIRONMENTS.keys())}")
