"""
server.py  –  Lokaler HTTP-Server für die Browser-Viewer des STAC Monitors

Die Viewer (static/pointcloud.html für COPC, static/raster.html für
mehrbandige COGs) laufen im Browser (Chrome/Edge im App-Modus) und brauchen
dafür einen HTTP-Ursprung: Web Worker und WebAssembly (laz-perf) lassen sich
nicht über file:// laden. Dieser Server liefert deshalb

  /static/<pfad>   die Viewer-Dateien aus viewer/static (HTML, JS, WASM),
  /asset/<token>   freigegebene Assets, deren HTTP-Range-Requests er an
                   data.geo.admin.ch bzw. sys-data.int.bgdi.ch weiterreicht,
  /api/theme       das aktuelle Farbschema der GUI (Dark/Hell), das der
                   Viewer übernimmt und laufend abfragt.

Der Umweg über Python statt eines direkten Browser-Zugriffs nutzt dieselbe
Verbindungslogik wie der restliche Monitor (Firmenproxy mit automatischem
Fallback auf Direktverbindung, TLS-Interception im Bundesnetz) und ist damit
unabhängig von CORS-Einstellungen der Datenserver.

Nur Standardbibliothek; gebunden ausschliesslich an 127.0.0.1. Assets sind nur
über ein zufälliges Token erreichbar, das die GUI vorher registriert – der
Server ist also kein offener Proxy für beliebige URLs.
"""

import json
import logging
import re
import secrets
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Callable, Dict, Optional
from urllib.parse import unquote, urlencode, urlsplit

_log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"

# Explizite MIME-Typen statt des mimetypes-Moduls: Unter Windows liest
# mimetypes die Registry, dort ist .js je nach installierter Software als
# "text/plain" eingetragen – Chrome verweigert dann das Laden als ES-Modul.
_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js":   "text/javascript; charset=utf-8",
    ".mjs":  "text/javascript; charset=utf-8",
    ".css":  "text/css; charset=utf-8",
    ".json": "application/json",
    ".wasm": "application/wasm",
    ".svg":  "image/svg+xml",
    ".png":  "image/png",
    ".ico":  "image/x-icon",
    ".txt":  "text/plain; charset=utf-8",
    ".md":   "text/plain; charset=utf-8",
}

# Nur ein einzelner Byte-Bereich, wie ihn der Viewer anfordert
_RANGE_RE = re.compile(r"^bytes=\d+-\d*$")

# Von der Upstream-Antwort an den Browser durchgereichte Header
_PASSTHROUGH_HEADERS = ("Content-Type", "Content-Length", "Content-Range",
                        "Content-Encoding", "Accept-Ranges", "Last-Modified", "ETag")

_COPY_CHUNK = 256 * 1024

# Abbruch durch den Browser (z.B. Viewer-Fenster geschlossen) ist kein Fehler
_CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)

# open_asset(href, range_header_oder_None, "get"|"head") -> requests.Response
OpenAssetFn = Callable[[str, Optional[str], str], object]


def _is_within(path: Path, root: Path) -> bool:
    """Liegt ``path`` unterhalb von ``root``? Ersatz für Path.is_relative_to,
    das erst ab Python 3.9 existiert (Firmenumgebung: 3.6)."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class _Handler(BaseHTTPRequestHandler):
    server: "_Server"
    protocol_version = "HTTP/1.1"   # Keep-Alive für die vielen Range-Requests

    def do_GET(self):
        self._dispatch(send_body=True)

    def do_HEAD(self):
        self._dispatch(send_body=False)

    def _dispatch(self, send_body: bool):
        try:
            self._route(send_body)
        except _CLIENT_GONE:
            raise
        except Exception as exc:
            # Unerwarteter Fehler: als HTTP 500 mit Fehlertext im Viewer-Fenster
            # zeigen. Ohne Antwort schliesst socketserver die Verbindung
            # stillschweigend, der Browser meldet dann nur ERR_EMPTY_RESPONSE.
            _log.exception("Viewer-Server: Fehler bei Anfrage %s", self.path)
            self.close_connection = True
            try:
                self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR,
                                explain=f"{type(exc).__name__}: {exc}")
            except Exception:
                pass

    def _route(self, send_body: bool):
        # Schutz gegen DNS-Rebinding: nur Anfragen, die explizit an diesen
        # lokalen Server adressiert sind.
        if self.headers.get("Host", "") not in self.server.allowed_hosts:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        path = unquote(urlsplit(self.path).path)
        if path == "/api/theme":
            self._serve_theme(send_body)
        elif path.startswith("/static/"):
            self._serve_static(path[len("/static/"):], send_body)
        elif path.startswith("/asset/"):
            self._proxy_asset(path[len("/asset/"):], send_body)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def _serve_theme(self, send_body: bool):
        data = json.dumps(self.server.get_theme()).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def _serve_static(self, rel: str, send_body: bool):
        root = self.server.static_dir
        try:
            target = (root / rel).resolve()
        except (OSError, ValueError):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        # Pfad-Traversal ("../") abweisen: nur Dateien unterhalb von static/
        if not _is_within(target, root) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            data = target.read_bytes()
        except OSError as exc:
            _log.warning("Viewer-Datei %s nicht lesbar: %s", target, exc)
            self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type",
                         _MIME_TYPES.get(target.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        # Kein Browser-Cache für die Viewer-Dateien: nach einem Update des
        # Tools soll sofort die neue Version laufen.
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if send_body:
            self.wfile.write(data)

    def _proxy_asset(self, token: str, send_body: bool):
        href = self.server.lookup_asset(token)
        if href is None:
            self.send_error(HTTPStatus.NOT_FOUND, explain="Asset nicht freigegeben")
            return
        byte_range = self.headers.get("Range")
        if byte_range is not None:
            byte_range = byte_range.strip()
            if not _RANGE_RE.match(byte_range):
                self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                return

        try:
            resp = self.server.open_asset(href, byte_range, "get" if send_body else "head")
        except Exception as exc:   # Netzwerk-/Proxyfehler → als 502 an den Viewer
            _log.warning("Asset %s nicht erreichbar: %s", href, exc)
            self.send_error(HTTPStatus.BAD_GATEWAY, explain=f"Datenserver nicht erreichbar: {exc}")
            return

        try:
            if resp.status_code not in (200, 206):
                self.send_error(resp.status_code,
                                explain=f"Datenserver antwortet mit HTTP {resp.status_code}")
                return
            self.send_response(resp.status_code)
            for name in _PASSTHROUGH_HEADERS:
                value = resp.headers.get(name)
                if value is not None:
                    self.send_header(name, value)
            # Range-Antworten nicht im Browser-Cache ablegen: Chrome speichert sie
            # als Teilstücke, und bei vielen gleichzeitigen Range-Requests auf
            # dieselbe Datei scheitern einzelne Cache-Operationen
            # (net::ERR_CACHE_OPERATION_NOT_SUPPORTED → "Failed to fetch").
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if send_body:
                # Rohdaten ohne Dekodierung durchreichen, damit Content-Length
                # und Content-Encoding zur gesendeten Byte-Folge passen.
                for chunk in resp.raw.stream(_COPY_CHUNK, decode_content=False):
                    self.wfile.write(chunk)
        except _CLIENT_GONE:
            _log.debug("Viewer hat Anfrage %s abgebrochen", byte_range)
            self.close_connection = True
        except Exception as exc:
            _log.warning("Weiterleitung von %s abgebrochen: %s", href, exc)
            self.close_connection = True
        finally:
            resp.close()

    # Hinweis: Details bei send_error immer als ``explain`` (HTML-Body, UTF-8)
    # statt als ``message`` übergeben – letzteres landet in der Statuszeile,
    # die nur Latin-1 zulässt.

    def log_message(self, fmt, *args):
        # Standardmässig schreibt http.server jede Anfrage auf stderr.
        _log.debug("%s - %s", self.address_string(), fmt % args)


# ThreadingMixIn + HTTPServer statt http.server.ThreadingHTTPServer: Letzterer
# ist genau diese Kombination, existiert aber erst ab Python 3.7 (Firmen-
# umgebung läuft noch mit 3.6).
class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def __init__(self, address, static_dir: Path, open_asset: OpenAssetFn,
                 lookup_asset: Callable[[str], Optional[str]],
                 get_theme: Callable[[], Dict]):
        super().__init__(address, _Handler)
        self.static_dir = static_dir.resolve()
        self.open_asset = open_asset
        self.lookup_asset = lookup_asset
        self.get_theme = get_theme
        port = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    def handle_error(self, request, client_address):
        # Verbindungsabbrüche des Browsers nicht als Traceback auf stderr
        _log.debug("Verbindungsfehler mit %s", client_address, exc_info=True)


class ViewerServer:
    """Lokaler Viewer-Server; läuft als Daemon-Thread im GUI-Prozess.

    ``open_asset`` öffnet ein Asset als Stream (Signatur siehe
    stac_api.open_asset_stream) – austauschbar für Tests ohne Netzwerk."""

    def __init__(self, open_asset: OpenAssetFn, static_dir: Path = STATIC_DIR,
                 host: str = "127.0.0.1", port: int = 0):
        self._open_asset = open_asset
        self._static_dir = static_dir
        self._address = (host, port)
        self._assets: Dict[str, str] = {}
        self._theme: Dict = {"mode": "dark", "colors": {}}
        self._lock = threading.Lock()
        self._httpd: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def running(self) -> bool:
        return self._httpd is not None

    @property
    def base_url(self) -> str:
        if self._httpd is None:
            raise RuntimeError("Viewer-Server läuft nicht")
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> None:
        """Startet den Server (idempotent). OSError, falls kein Port frei ist."""
        if self._httpd is not None:
            return
        self._httpd = _Server(self._address, self._static_dir,
                              self._open_asset, self._lookup, self._get_theme)
        # Kurzes Poll-Intervall: stop() (beim Schliessen der GUI) wartet sonst
        # bis zu 0.5 s auf die Server-Schleife.
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        kwargs={"poll_interval": 0.1},
                                        name="viewer-server", daemon=True)
        self._thread.start()
        _log.info("Viewer-Server gestartet: %s", self.base_url)

    def stop(self) -> None:
        if self._httpd is None:
            return
        self._httpd.shutdown()
        self._httpd.server_close()
        self._httpd = None
        self._thread = None

    def register_asset(self, href: str) -> str:
        """Gibt ein Asset für den Viewer frei und liefert dessen Token. Gleiche
        Hrefs erhalten dasselbe Token (Browser-Cache bleibt nutzbar)."""
        with self._lock:
            for token, known in self._assets.items():
                if known == href:
                    return token
            token = secrets.token_urlsafe(12)
            self._assets[token] = href
            return token

    def _lookup(self, token: str) -> Optional[str]:
        with self._lock:
            return self._assets.get(token)

    def set_theme(self, mode: str, colors: Dict[str, str]) -> None:
        """Farbschema der GUI ("dark"/"light" und Palette, z.B. GUI-Dict
        DARK/LIGHT) für den Viewer hinterlegen; offene Viewer übernehmen es
        innert ca. 2 s."""
        with self._lock:
            self._theme = {"mode": mode, "colors": dict(colors)}

    def _get_theme(self) -> Dict:
        with self._lock:
            return self._theme

    def page_url(self, page: str, **params: str) -> str:
        """URL einer Viewer-Seite unter /static/, mit Query-Parametern."""
        query = f"?{urlencode(params)}" if params else ""
        return f"{self.base_url}/static/{page}{query}"

    def pointcloud_url(self, href: str, title: str = "") -> str:
        """URL des Punktwolken-Viewers für ein COPC-Asset."""
        token = self.register_asset(href)
        return self.page_url("pointcloud.html", src=f"/asset/{token}", title=title)

    def raster_url(self, href: str, title: str = "") -> str:
        """URL des Raster-Viewers für eine mehrbandige COG (16 bit, RGBN)."""
        token = self.register_asset(href)
        return self.page_url("raster.html", src=f"/asset/{token}", title=title)
