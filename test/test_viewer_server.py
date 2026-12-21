"""
test_viewer_server.py  –  Unit-Tests für den lokalen Viewer-Server
(viewer/server.py) und stac_api.is_copc_asset. Der Upstream (data.geo.admin.ch)
wird durch eine Fake-Funktion ersetzt – kein Netzwerkzugriff nach aussen.

Aufruf:  pytest test/test_viewer_server.py
"""

import http.client
import importlib.util
import json
import pathlib
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from api import stac_api as api
from viewer.server import ViewerServer

_HREF = "https://data.geo.admin.ch/coll/item/item-pointcloud.copc.laz"
_DATA = bytes(range(256)) * 4


# ─── stac_api.is_copc_asset ─────────────────────────────────────────────────

@pytest.mark.parametrize("href, expected", [
    ("https://x/a/kry-2012-pointcloud.copc.laz", True),
    ("https://x/a/KRY-POINTCLOUD.COPC.LAZ", True),
    ("https://x/a/punktwolke.laz", False),
    ("https://x/a/ortho.tif", False),
    ("", False),
    (None, False),
])
def test_is_copc_asset(href, expected):
    assert api.is_copc_asset(href) is expected


# ─── Fake-Upstream ──────────────────────────────────────────────────────────

class _FakeRaw:
    def __init__(self, data: bytes):
        self._data = data

    def stream(self, size, decode_content=True):
        for i in range(0, len(self._data), size):
            yield self._data[i:i + size]


class _FakeResponse:
    def __init__(self, status: int, data: bytes = b"", headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.raw = _FakeRaw(data)
        self.closed = False

    def close(self):
        self.closed = True


class _FakeUpstream:
    """Beantwortet Range-Requests auf _DATA wie S3/CloudFront."""

    def __init__(self, fail_with=None, status=None):
        self.calls = []
        self.responses = []
        self._fail_with = fail_with
        self._status = status

    def __call__(self, href, byte_range, method):
        self.calls.append((href, byte_range, method))
        if self._fail_with:
            raise self._fail_with
        if self._status:
            resp = _FakeResponse(self._status)
        elif byte_range:
            start, _, end = byte_range[len("bytes="):].partition("-")
            start, end = int(start), int(end or len(_DATA) - 1)
            body = _DATA[start:end + 1]
            resp = _FakeResponse(206, body if method == "get" else b"", {
                "Content-Type": "application/vnd.laszip+copc",
                "Content-Length": str(len(body)),
                "Content-Range": f"bytes {start}-{end}/{len(_DATA)}",
            })
        else:
            resp = _FakeResponse(200, _DATA if method == "get" else b"",
                                 {"Content-Length": str(len(_DATA))})
        self.responses.append(resp)
        return resp


@pytest.fixture
def make_server():
    servers = []

    def _make(upstream=None, static_dir=None):
        kwargs = {"static_dir": static_dir} if static_dir else {}
        srv = ViewerServer(upstream or _FakeUpstream(), **kwargs)
        srv.start()
        servers.append(srv)
        return srv

    yield _make
    for srv in servers:
        srv.stop()


def _request(srv, path, headers=None, method="GET"):
    host, port = urlsplit(srv.base_url).netloc.split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


# ─── Statische Viewer-Dateien ───────────────────────────────────────────────

def test_static_viewer_files_have_browser_mime_types(make_server):
    srv = make_server()
    for path, mime in [
        ("/static/pointcloud.html", "text/html"),
        ("/static/js/main.js", "text/javascript"),
        ("/static/vendor/laz-perf.wasm", "application/wasm"),
    ]:
        status, headers, body = _request(srv, path)
        assert status == 200, path
        assert headers["Content-Type"].startswith(mime), path
        assert int(headers["Content-Length"]) == len(body) > 0


def test_static_path_traversal_rejected(make_server, tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "ok.txt").write_text("ok", encoding="utf-8")
    (tmp_path / "geheim.txt").write_text("geheim", encoding="utf-8")
    srv = make_server(static_dir=static)
    assert _request(srv, "/static/ok.txt")[0] == 200
    assert _request(srv, "/static/../geheim.txt")[0] == 404
    assert _request(srv, "/static/%2e%2e/geheim.txt")[0] == 404


def test_static_works_without_path_is_relative_to(make_server, tmp_path, monkeypatch):
    # Python 3.6 (Firmenumgebung) kennt Path.is_relative_to nicht (erst 3.9):
    # Der Server darf es nicht brauchen, sonst ERR_EMPTY_RESPONSE in Edge.
    monkeypatch.delattr(pathlib.PurePath, "is_relative_to", raising=False)
    test_static_path_traversal_rejected(make_server, tmp_path)


def test_unexpected_error_becomes_500(make_server):
    # Interner Fehler (hier: nicht JSON-serialisierbares Theme) → sichtbare
    # 500-Antwort mit Fehlertext statt leerer Antwort.
    srv = make_server()
    srv.set_theme("dark", {"panel": object()})
    status, _, body = _request(srv, "/api/theme")
    assert status == 500
    assert "TypeError" in body.decode("utf-8")


def test_unknown_path_404(make_server):
    srv = make_server()
    assert _request(srv, "/")[0] == 404
    assert _request(srv, "/static/gibt-es-nicht.js")[0] == 404


def test_foreign_host_header_rejected(make_server):
    # Schutz gegen DNS-Rebinding: fremder Host-Header → 403
    srv = make_server()
    status, _, _ = _request(srv, "/static/pointcloud.html", {"Host": "evil.example:80"})
    assert status == 403


# ─── Asset-Weiterleitung ────────────────────────────────────────────────────

def test_asset_range_request_is_forwarded(make_server):
    upstream = _FakeUpstream()
    srv = make_server(upstream)
    token = srv.register_asset(_HREF)
    status, headers, body = _request(srv, f"/asset/{token}", {"Range": "bytes=10-19"})
    assert status == 206
    assert body == _DATA[10:20]
    assert headers["Content-Range"] == f"bytes 10-19/{len(_DATA)}"
    # Range-Antworten nie im Browser-Cache (Chrome: ERR_CACHE_OPERATION_NOT_SUPPORTED)
    assert headers["Cache-Control"] == "no-store"
    assert upstream.calls == [(_HREF, "bytes=10-19", "get")]
    assert upstream.responses[0].closed


def test_asset_head_request(make_server):
    upstream = _FakeUpstream()
    srv = make_server(upstream)
    token = srv.register_asset(_HREF)
    status, headers, body = _request(srv, f"/asset/{token}", method="HEAD")
    assert status == 200 and body == b""
    assert headers["Content-Length"] == str(len(_DATA))
    assert upstream.calls == [(_HREF, None, "head")]


def test_unregistered_token_404_without_upstream_call(make_server):
    upstream = _FakeUpstream()
    srv = make_server(upstream)
    assert _request(srv, "/asset/unbekannt", {"Range": "bytes=0-9"})[0] == 404
    assert upstream.calls == []


def test_invalid_range_rejected(make_server):
    upstream = _FakeUpstream()
    srv = make_server(upstream)
    token = srv.register_asset(_HREF)
    for bad in ("bytes=0-9,20-29", "bytes=-100", "zeilen=0-9"):
        assert _request(srv, f"/asset/{token}", {"Range": bad})[0] == 416, bad
    assert upstream.calls == []


def test_upstream_exception_becomes_502(make_server):
    srv = make_server(_FakeUpstream(fail_with=OSError("Proxy nicht erreichbar")))
    token = srv.register_asset(_HREF)
    status, _, body = _request(srv, f"/asset/{token}", {"Range": "bytes=0-9"})
    assert status == 502
    assert "Proxy nicht erreichbar" in body.decode("utf-8")


def test_upstream_error_status_is_passed_on(make_server):
    srv = make_server(_FakeUpstream(status=403))
    token = srv.register_asset(_HREF)
    assert _request(srv, f"/asset/{token}", {"Range": "bytes=0-9"})[0] == 403


# ─── Registrierung / URLs ───────────────────────────────────────────────────

def test_register_asset_same_href_same_token(make_server):
    srv = make_server()
    t1 = srv.register_asset(_HREF)
    assert srv.register_asset(_HREF) == t1
    assert srv.register_asset(_HREF + "?v=2") != t1


def test_raster_url_points_to_raster_page(make_server):
    srv = make_server()
    href = "https://data.geo.admin.ch/c/i/i-nrgb-16bit.tif"
    url = srv.raster_url(href, title="nrgb")
    assert url.startswith(f"{srv.base_url}/static/raster.html?")
    assert f"src=%2Fasset%2F{srv.register_asset(href)}" in url


def test_pointcloud_url_points_to_viewer_page(make_server):
    srv = make_server()
    url = srv.pointcloud_url(_HREF, title="kry punktwolke")
    token = srv.register_asset(_HREF)
    assert url.startswith(f"{srv.base_url}/static/pointcloud.html?")
    assert f"src=%2Fasset%2F{token}" in url
    assert "title=kry+punktwolke" in url
    assert srv.base_url.startswith("http://127.0.0.1:")


def test_start_is_idempotent_and_stop_frees_server():
    srv = ViewerServer(_FakeUpstream())
    srv.start()
    url = srv.base_url
    srv.start()
    assert srv.base_url == url
    srv.stop()
    assert not srv.running
    with pytest.raises(RuntimeError):
        srv.base_url


# ─── Farbschema der GUI (/api/theme) ────────────────────────────────────────

def test_theme_default_is_dark(make_server):
    srv = make_server()
    status, headers, body = _request(srv, "/api/theme")
    assert status == 200
    assert headers["Cache-Control"] == "no-store"
    assert json.loads(body) == {"mode": "dark", "colors": {}}


def test_theme_follows_set_theme(make_server):
    srv = make_server()
    srv.set_theme("light", {"panel": "#f5f5f5", "fg": "#1a1a1a"})
    theme = json.loads(_request(srv, "/api/theme")[2])
    assert theme == {"mode": "light", "colors": {"panel": "#f5f5f5", "fg": "#1a1a1a"}}


def test_gui_palettes_provide_viewer_colors():
    # Farbschlüssel, die viewer/static/js/common.js (THEME_VARS) aus der
    # GUI-Palette übernimmt – Umbenennungen in der GUI fallen hier auf.
    spec = importlib.util.spec_from_file_location("gui_theme", _PROJECT_ROOT / "GUI_STACmonitor.py")
    gui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gui)
    common_js = (_PROJECT_ROOT / "viewer" / "static" / "js" / "common.js").read_text(encoding="utf-8")
    block = re.search(r"const THEME_VARS = \{(.*?)\};", common_js, re.S).group(1)
    keys = set(re.findall(r':\s*"(\w+)"', block))
    assert keys, "THEME_VARS in common.js nicht gefunden"
    for palette in (gui.DARK, gui.LIGHT):
        assert keys <= palette.keys()
        assert all(re.fullmatch(r"#[0-9a-fA-F]{6}", palette[k]) for k in keys)
