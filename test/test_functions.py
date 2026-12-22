"""
test_functions.py  –  Unit-Tests für die reinen Hilfsfunktionen von
api/stac_api.py und GUI_STACmonitor.py (kein Netzwerk-/GUI-Zugriff).

Aufruf:  pytest test/test_functions.py
"""

import importlib.util
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from api import stac_api as api

# Laden über importlib anhand des Dateipfads (liegt ausserhalb des Package-Baums).
_gui_path = _PROJECT_ROOT / "GUI_STACmonitor.py"
_spec = importlib.util.spec_from_file_location("gui_stac_monitor", _gui_path)
gui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gui)


# ─── stac_api.browser_url ──────────────────────────────────────────────────

def test_browser_url_collection_int():
    url = api.browser_url("INT")
    assert url.startswith("https://sys-data.int.bgdi.ch/#/collections/")
    assert api.COLLECTION_ID in url
    assert "/items/" not in url


def test_browser_url_item_prod():
    url = api.browser_url("PROD", "kry-2025-09-19t09470000")
    assert url.startswith("https://data.geo.admin.ch/browser/index.html#/collections/")
    assert "/items/kry-2025-09-19t09470000" in url
    assert url.endswith("?.language=en")


# ─── stac_api.filter_items ─────────────────────────────────────────────────

def test_filter_items_empty_term_returns_all():
    items = [{"id": "kry-a"}, {"id": "ram-b"}]
    assert api.filter_items(items, "") == items


def test_filter_items_case_insensitive_substring():
    items = [{"id": "KRY-2025-09-19T09470000"}, {"id": "ram-2025-01-01t00000000"}]
    result = api.filter_items(items, "kry")
    assert result == [items[0]]


# ─── stac_api.stac_item_acq_date / stac_item_year ──────────────────────────

def test_acq_date_from_item_id():
    item = {"id": "kry-2025-09-19t09470000"}
    assert api.stac_item_acq_date(item) == "2025-09-19"


def test_acq_date_fallback_to_properties_datetime():
    item = {"id": "kry-ohne-datum", "properties": {"datetime": "2025-09-19T09:47:00Z"}}
    assert api.stac_item_acq_date(item) == "2025-09-19T09:47:00Z"


def test_item_year_from_item_id():
    assert api.stac_item_year({"id": "kry-2025-09-19t09470000"}) == "2025"


def test_item_year_fallback_to_properties():
    item = {"id": "kry-ohne-jahr", "properties": {"datetime": "2024-01-01T00:00:00Z"}}
    assert api.stac_item_year(item) == "2024"


def test_item_year_missing_returns_empty_string():
    assert api.stac_item_year({"id": "kry-ohne-jahr"}) == ""


# ─── stac_api.parse_asset_description / asset_area ─────────────────────────

def test_parse_asset_description_typical():
    desc = ("Area: RANDA, TerrainModel: DTM, "
             "Acquisition time: t1,t2,t3, LineId: L01,L02, Commentary: ok")
    result = api.parse_asset_description(desc)
    assert result["Area"] == "RANDA"
    assert result["TerrainModel"] == "DTM"
    # Werte mit eingebetteten Kommas dürfen nicht am Komma zerschnitten werden.
    assert result["Acquisition time"] == "t1,t2,t3"
    assert result["LineId"] == "L01,L02"
    assert result["Commentary"] == "ok"


def test_parse_asset_description_empty():
    assert api.parse_asset_description("") == {}


def test_asset_area_present():
    asset = {"description": "Area: BIRCH BLATTEN, TerrainModel: DSM"}
    assert api.asset_area(asset) == "BIRCH BLATTEN"


def test_asset_area_missing():
    assert api.asset_area({"description": "TerrainModel: DSM"}) == ""
    assert api.asset_area({}) == ""


# ─── stac_api.stac_item_area ───────────────────────────────────────────────

def test_item_area_from_properties():
    item = {"properties": {"area": "randa"}}
    assert api.stac_item_area(item) == "RANDA"


def test_item_area_fallback_to_asset_description():
    item = {
        "properties": {},
        "assets": {"nrgb.tif": {"description": "Area: Birch Blatten, TerrainModel: DSM"}},
    }
    assert api.stac_item_area(item) == "BIRCH BLATTEN"


def test_item_area_none_found():
    item = {"properties": {}, "assets": {}}
    assert api.stac_item_area(item) == ""


# ─── stac_api: räumlicher Filter (Extent in LV95) ──────────────────────────

# Quadrat 10 x 10 km mit Loch 4 x 4 km in der Mitte, direkt in LV95
_E, _N = 2_640_000, 1_140_000
_SQUARE = [[_E, _N], [_E + 10_000, _N], [_E + 10_000, _N + 10_000], [_E, _N + 10_000], [_E, _N]]
_HOLE = [[_E + 3_000, _N + 3_000], [_E + 7_000, _N + 3_000], [_E + 7_000, _N + 7_000],
         [_E + 3_000, _N + 7_000], [_E + 3_000, _N + 3_000]]
_POLY_ITEM = {"geometry": {"type": "Polygon", "coordinates": [_SQUARE, _HOLE]}}


def _ext(e0, n0, e1, n1):
    return (_E + e0, _N + n0, _E + e1, _N + n1)


@pytest.mark.parametrize("extent, expected", [
    (_ext(-5_000, -5_000, 15_000, 15_000), True),   # Extent umschliesst Fläche
    (_ext(8_000, 8_000, 9_000, 9_000), True),       # Extent ganz in der Fläche
    (_ext(9_000, 4_000, 12_000, 5_000), True),      # schneidet eine Kante
    (_ext(10_000, 0, 12_000, 2_000), True),         # berührt die Kante
    (_ext(4_000, 4_000, 6_000, 6_000), False),      # ganz im Loch
    (_ext(11_000, 0, 12_000, 2_000), False),        # daneben
])
def test_item_intersects_extent_polygon(extent, expected):
    assert api.item_intersects_extent(_POLY_ITEM, extent) is expected


def test_item_intersects_extent_point_wgs84():
    # Aletschgletscher (WGS84) -> per Näherungsformel ~E 2'644'000 / N 1'144'000
    item = {"geometry": {"type": "Point", "coordinates": [8.03, 46.50]}}
    e, n = api._wgs84_to_lv95(8.03, 46.50)
    assert api.item_intersects_extent(item, (e - 100, n - 100, e + 100, n + 100))
    assert not api.item_intersects_extent(item, (e + 100, n - 100, e + 300, n + 100))


def test_item_rings_fallback_to_bbox_and_empty():
    item = {"geometry": None, "bbox": [8.0, 46.4, 8.1, 46.5]}
    rings = api.item_rings_lv95(item)
    assert len(rings) == 1 and len(rings[0]) == 4
    assert all(api._is_lv95_coord(x, y) for x, y in rings[0])
    assert api.item_rings_lv95({"geometry": None}) == []
    assert not api.item_intersects_extent({"geometry": None}, api.SWISS_EXTENT_LV95)


# ─── stac_api.build_stac_item (Extension-Deklaration / Normalisierung) ──────

_PROJ_SCHEMA = "https://stac-extensions.github.io/projection/v1.1.0/schema.json"
_FILE_SCHEMA = "https://stac-extensions.github.io/file/v2.1.0/schema.json"

# Minimal-Item im Format, das die swisstopo-STAC-API v1 liefert: Extension-
# Felder in den Assets, aber ohne "stac_extensions"-Deklaration.
def _v1_item():
    return {
        "id": "kry-2024-08-23t09110000",
        "properties": {"datetime": "2024-08-23T09:11:00Z"},
        "geometry": {"type": "Polygon",
                     "coordinates": [[[8.34, 46.68], [8.35, 46.68],
                                      [8.35, 46.69], [8.34, 46.68]]]},
        "bbox": [8.34, 46.68, 8.35, 46.69],
        "assets": {
            "a.tif": {"href": "https://example.invalid/a.tif", "gsd": 0.1,
                      "proj:epsg": 2056, "file:checksum": "1220ABCDEF"},
        },
    }


def test_build_item_declares_used_extensions():
    built = api.build_stac_item(_v1_item(), _v1_item()["assets"])
    assert built["stac_extensions"] == [_PROJ_SCHEMA, _FILE_SCHEMA]


def test_build_item_extensions_follow_stac_version():
    # stac_extensions muss laut Feldreihenfolge direkt nach stac_version stehen.
    keys = list(api.build_stac_item(_v1_item(), _v1_item()["assets"]))
    assert keys[:3] == ["type", "stac_version", "stac_extensions"]


def test_build_item_declares_only_extensions_of_selected_assets():
    # Asset ohne proj:epsg -> Projection darf nicht deklariert werden.
    item = _v1_item()
    assets = {"b.tif": {"href": "https://example.invalid/b.tif",
                        "file:checksum": "1220abcdef"}}
    assert api.build_stac_item(item, assets)["stac_extensions"] == [_FILE_SCHEMA]


def test_build_item_without_extension_fields_omits_declaration():
    # Leeres stac_extensions-Array wäre laut Spec unzulässig -> Feld entfällt.
    item = _v1_item()
    assets = {"c.tif": {"href": "https://example.invalid/c.tif", "gsd": 0.1}}
    assert "stac_extensions" not in api.build_stac_item(item, assets)


def test_build_item_keeps_extensions_declared_by_source():
    item = _v1_item()
    item["stac_extensions"] = ["https://example.invalid/custom/schema.json"]
    built = api.build_stac_item(item, item["assets"])
    assert built["stac_extensions"] == ["https://example.invalid/custom/schema.json",
                                        _PROJ_SCHEMA, _FILE_SCHEMA]


def test_build_item_lowercases_file_checksum():
    # Die API liefert den Multihash gross, die File-Extension verlangt
    # ^[a-f0-9]+$ – Hex ist case-insensitiv, der Wert bleibt also derselbe.
    item = _v1_item()
    built = api.build_stac_item(item, item["assets"])
    assert built["assets"]["a.tif"]["file:checksum"] == "1220abcdef"


def test_build_item_does_not_mutate_source_assets():
    item = _v1_item()
    api.build_stac_item(item, item["assets"])
    assert item["assets"]["a.tif"]["file:checksum"] == "1220ABCDEF"


def test_build_item_leaves_non_hex_checksum_untouched():
    item = _v1_item()
    assets = {"a.tif": {"href": "https://example.invalid/a.tif",
                        "file:checksum": "sha256:XYZ"}}
    built = api.build_stac_item(item, assets)
    assert built["assets"]["a.tif"]["file:checksum"] == "sha256:XYZ"


# ─── GUI_STACmonitor._fmt_size ─────────────────────────────────────────────

def test_fmt_size_none():
    assert gui._fmt_size(None) == "–"


def test_fmt_size_bytes():
    assert gui._fmt_size(512) == "512 B"


def test_fmt_size_kb():
    assert gui._fmt_size(2048) == "2.0 KB"


def test_fmt_size_mb():
    assert gui._fmt_size(5 * 1024 ** 2) == "5.0 MB"


def test_fmt_size_gb():
    assert gui._fmt_size(3 * 1024 ** 3) == "3.00 GB"


# ─── GUI_STACmonitor._fmt_date ─────────────────────────────────────────────

def test_fmt_date_none():
    assert gui._fmt_date(None) == "–"


def test_fmt_date_valid_http_header():
    assert gui._fmt_date("Fri, 19 Sep 2025 09:47:00 GMT") == "2025-09-19"


def test_fmt_date_unparsable_fallback():
    assert gui._fmt_date("2025-09-19-irgendwas") == "2025-09-19"


# ─── GUI_STACmonitor._status_label ─────────────────────────────────────────

def test_status_label_none():
    text, tag = gui._status_label(None)
    assert tag == "asset_dim"


def test_status_label_ok():
    text, tag = gui._status_label(200)
    assert "200" in text
    assert tag == "asset_ok"


def test_status_label_http_error():
    text, tag = gui._status_label(404)
    assert "404" in text
    assert tag == "asset_err"


def test_status_label_timeout():
    text, tag = gui._status_label(-2)
    assert tag == "asset_warn"


def test_status_label_other_error():
    text, tag = gui._status_label(-3)
    assert tag == "asset_warn"


# ─── GUI_STACmonitor._parse_year_filter ────────────────────────────────────

def test_year_filter_single_year():
    assert gui._parse_year_filter("2025") == (2025, 2025)


@pytest.mark.parametrize("text", ["2021-2025", "2025-2021", " 2021 - 2025 ", "2025–2021"])
def test_year_filter_range_any_order(text):
    assert gui._parse_year_filter(text) == (2021, 2025)


@pytest.mark.parametrize("text", ["202", "2025-", "2025-20", "20a5", "2021/2025", "2021-2025-2026"])
def test_year_filter_invalid_returns_none(text):
    assert gui._parse_year_filter(text) is None


# ─── GUI_STACmonitor._sync_faulty_btn ──────────────────────────────────────
#
# Textfarbe des Buttons "Fehlerhafte anzeigen": rot, sobald die HEAD-Prüfung
# fehlerhafte Assets gefunden hat. Getestet über einen Stub, der nur die von
# _sync_faulty_btn benötigten Attribute mitbringt – so bleibt der Test ohne
# Tk-Fenster lauffähig.

_STATUS_OK    = {"status": 200}
_STATUS_LARGE = {"status": -4}    # >50 GB, laut _asset_is_error kein Fehler
_STATUS_ERR   = {"status": 404}


class _BtnStub:
    def __init__(self):
        self.kw = {}

    def config(self, **kw):
        self.kw.update(kw)


class _FilterVarStub:
    def __init__(self, value):
        self._value = value

    def get(self):
        return self._value


class _AppStub:
    """Minimaler Ersatz für StacMonitorApp mit den echten Methoden."""

    _App = gui.StacMonitorApp
    _SHOW_ALL_BTN_LABEL    = _App._SHOW_ALL_BTN_LABEL
    _SHOW_FAULTY_BTN_LABEL = _App._SHOW_FAULTY_BTN_LABEL
    _asset_matches     = staticmethod(_App._asset_matches)
    _asset_is_error    = _App._asset_is_error
    _has_faulty_assets = _App._has_faulty_assets
    _sync_faulty_btn   = _App._sync_faulty_btn

    def __init__(self, asset_info, filter_active=False, exts=(), visible=None):
        self._asset_info = asset_info
        self._exts = list(exts)
        self._error_filter_var = _FilterVarStub(filter_active)
        self._show_faulty_btn = _BtnStub()
        self._visible_items = visible if visible is not None else [
            {"id": "it1", "assets": {"a.tif": {"href": "https://x/a.tif"},
                                     "b.laz": {"href": "https://x/b.laz"}}}]

    def _active_extensions(self):
        return self._exts

    def _active_terms(self):
        return []


def test_asset_matches_key_filter_on_key_or_filename():
    match = gui.StacMonitorApp._asset_matches
    href = "https://data.geo.admin.ch/ch.swisstopo.spezialbefliegungen/it1/ortho_nrgb_16bit.tif"
    assert match(href, "ortho.tif", [], ["16bit"])           # Treffer im Dateinamen
    assert match(href, "nrgb_ortho.tif", [], ["nrgb"])       # Treffer im Key
    assert not match(href, "ortho.tif", [], ["rgbi"])


def test_asset_matches_key_filter_ignores_url_path():
    # Collection-ID steht in jeder URL, darf aber nicht als Treffer zählen.
    href = "https://data.geo.admin.ch/ch.swisstopo.spezialbefliegungen/it1/a.tif"
    assert not gui.StacMonitorApp._asset_matches(href, "a.tif", [], ["spezialbefliegungen"])


def _btn_style(**kwargs) -> str:
    app = _AppStub(**kwargs)
    app._sync_faulty_btn()
    return app._show_faulty_btn.kw["style"]


def test_faulty_btn_neutral_before_check():
    assert _btn_style(asset_info={}) == "TButton"


def test_faulty_btn_neutral_when_all_ok():
    assert _btn_style(asset_info={"it1": {"a.tif": _STATUS_OK}}) == "TButton"


def test_faulty_btn_neutral_for_large_asset():
    # Status -4 ist das erwartete CloudFront-Verhalten, kein Fehler.
    assert _btn_style(asset_info={"it1": {"a.tif": _STATUS_LARGE}}) == "TButton"


def test_faulty_btn_red_on_error():
    assert _btn_style(asset_info={"it1": {"a.tif": _STATUS_ERR}}) == "Red.TButton"


def test_faulty_btn_amber_wins_while_filter_active():
    # Bei aktiver Fehleransicht sind die Fehler sichtbar -> kein roter Hinweis.
    assert _btn_style(asset_info={"it1": {"a.tif": _STATUS_ERR}},
                      filter_active=True) == "Amber.TButton"


def test_faulty_btn_neutral_when_error_filtered_out():
    # Fehlerhaftes .tif per Extension-Filter ausgeblendet -> der Fehler-Filter
    # würde nichts finden, also auch kein roter Hinweis.
    assert _btn_style(asset_info={"it1": {"a.tif": _STATUS_ERR}},
                      exts=[".laz"]) == "TButton"


def test_faulty_btn_red_when_error_matches_filter():
    assert _btn_style(asset_info={"it1": {"a.tif": _STATUS_ERR}},
                      exts=[".tif"]) == "Red.TButton"


def test_faulty_btn_neutral_without_visible_items():
    # Zustand direkt nach einem Reload: Ergebnisse noch da, Liste schon leer.
    assert _btn_style(asset_info={"it1": {"a.tif": _STATUS_ERR}},
                      visible=[]) == "TButton"


def test_faulty_btn_text_follows_filter_state():
    app = _AppStub(asset_info={}, filter_active=True)
    app._sync_faulty_btn()
    assert app._show_faulty_btn.kw["text"] == gui.StacMonitorApp._SHOW_ALL_BTN_LABEL
    app = _AppStub(asset_info={})
    app._sync_faulty_btn()
    assert app._show_faulty_btn.kw["text"] == gui.StacMonitorApp._SHOW_FAULTY_BTN_LABEL


# ─── GUI_STACmonitor._export_stac_browser_links ────────────────────────────
#
# Der Export darf ausschliesslich Item-Links enthalten; die Asset-Links sind
# Sache von "Asset-Download". Die Item-Auswahl muss zwischen beiden Exporten
# identisch bleiben.

_EXPORT_ITEMS = [
    {"id": "it-mit-laz",
     "properties": {"datetime": "2024-08-23T09:11:00Z"},
     "assets": {"a.tif": {"href": "https://x/a.tif", "description": "Area: RHONE"},
                "b.copc.laz": {"href": "https://x/b.copc.laz"}}},
    {"id": "it-nur-tif",
     "properties": {"datetime": "2015-08-05T09:23:00Z"},
     "assets": {"c.tif": {"href": "https://x/c.tif"}}},
]


class _ExportAppStub(_AppStub):
    """Stub für die Text-Exporte; erbt die Filter-Helfer von _AppStub."""

    _env_var = property(lambda self: _FilterVarStub("PROD"))
    _dark = False
    _show_no_desc = False  # Standard-Export, nicht die href-Liste

    def __init__(self, exts=()):
        super().__init__(asset_info={}, exts=exts, visible=_EXPORT_ITEMS)

    def _is_checked(self, node_id):
        return True

    def _asset_is_large(self, item_id, asset_key):
        return False

    def _log_write(self, msg):
        pass


def _run_export(monkeypatch, methode, exts=()):
    """Ruft einen Export auf und gibt den erzeugten Textinhalt zurück."""
    erfasst = {}

    class _DialogStub:
        def __init__(self, parent, dark, title, content, **kw):
            erfasst["content"] = content

    monkeypatch.setattr(gui, "ExportPreviewDialog", _DialogStub)
    monkeypatch.setattr(gui, "messagebox",
                        type("M", (), {"showwarning": staticmethod(lambda *a: None),
                                       "showinfo": staticmethod(lambda *a: None)}))
    methode(_ExportAppStub(exts=exts))
    return erfasst.get("content", "")


def test_browser_export_contains_only_item_links(monkeypatch):
    content = _run_export(monkeypatch, gui.StacMonitorApp._export_stac_browser_links)
    assert "/browser/index.html#/collections/" in content
    # Kein einziger Asset-Href darf auftauchen.
    assert "https://x/" not in content
    assert "asset:" not in content


def test_browser_export_lists_every_selected_item(monkeypatch):
    content = _run_export(monkeypatch, gui.StacMonitorApp._export_stac_browser_links)
    assert content.count("item: ") == len(_EXPORT_ITEMS)


def _exported_item_ids(content):
    """Item-IDs aus einem Textexport. Vergleicht die Auswahl unabhängig davon,
    was sonst noch auf der item-Zeile steht (der Asset-Export hängt dort den
    STAC-Browser-Link an)."""
    return [z[len("item: "):].split(";")[0]
            for z in content.splitlines() if z.startswith("item: ")]


def test_browser_and_download_export_select_same_items(monkeypatch):
    # Der .laz-Filter lässt nur das erste Item übrig – in beiden Exporten.
    browser = _run_export(monkeypatch, gui.StacMonitorApp._export_stac_browser_links,
                          exts=[".laz"])
    download = _run_export(monkeypatch, gui.StacMonitorApp._create_download_links,
                           exts=[".laz"])
    assert _exported_item_ids(browser) == _exported_item_ids(download) == ["it-mit-laz"]


def test_text_exports_sort_items_newest_first(monkeypatch):
    # Eingabe bewusst aufsteigend (wie von der API geliefert) – beide
    # TXT-Exporte müssen das neueste Item zuoberst ausgeben.
    monkeypatch.setattr(_ExportAppStub, "__init__",
                        lambda self, exts=(): _AppStub.__init__(
                            self, asset_info={}, exts=exts,
                            visible=list(reversed(_EXPORT_ITEMS))))
    for methode in (gui.StacMonitorApp._create_download_links,
                    gui.StacMonitorApp._export_stac_browser_links):
        content = _run_export(monkeypatch, methode)
        assert _exported_item_ids(content) == ["it-mit-laz", "it-nur-tif"]


def test_download_export_still_contains_asset_links(monkeypatch):
    # Gegenprobe: der Asset-Export darf die Hrefs nicht verloren haben.
    content = _run_export(monkeypatch, gui.StacMonitorApp._create_download_links)
    assert "https://x/a.tif" in content


def test_download_export_item_line_carries_browser_link(monkeypatch):
    # Die item-Zeile trägt den STAC-Browser-Link direkt hinter dem Semikolon.
    content = _run_export(monkeypatch, gui.StacMonitorApp._create_download_links)
    item_zeilen = [z for z in content.splitlines() if z.startswith("item: ")]
    assert item_zeilen, "keine item-Zeile im Export"
    for zeile in item_zeilen:
        iid = zeile[len("item: "):].split(";")[0]
        assert zeile == f"item: {iid}; {api.browser_url('PROD', iid, include_lang=False)}"


def test_download_export_separates_assets_by_blank_line(monkeypatch):
    # Jedes Asset ist eine eigene Gruppe (Name + href), durch eine Leerzeile
    # getrennt – eindeutig lesbar auch bei Zeilenumbruch im Editor.
    content = _run_export(monkeypatch, gui.StacMonitorApp._create_download_links)
    block = content.split("\n\n\n")[0]
    gruppen = block.split("asset: \n", 1)[1].split("\n\n")
    assert gruppen == ["a.tif\n- https://x/a.tif",
                       "b.copc.laz\n- https://x/b.copc.laz"]


# ─── stac_api.load_proxy_url ───────────────────────────────────────────────

def test_load_proxy_url_first_enabled_entry(tmp_path):
    cfg = tmp_path / "proxy_config.json"
    cfg.write_text(
        '{"proxies": [{"url": "http://aus:1", "enabled": false},'
        ' {"url": "http://an:2", "enabled": true}]}', encoding="utf-8")
    assert api.load_proxy_url(cfg) == "http://an:2"


def test_load_proxy_url_fallback(tmp_path):
    # Fehlende und kaputte Datei -> BVCOL-Default
    assert api.load_proxy_url(tmp_path / "fehlt.json") == api._DEFAULT_PROXY_URL
    kaputt = tmp_path / "kaputt.json"
    kaputt.write_text("{kein json", encoding="utf-8")
    assert api.load_proxy_url(kaputt) == api._DEFAULT_PROXY_URL


# ─── GUI_STACmonitor Win32-API (ctypes statt pywin32) ──────────────────────

_nur_windows = pytest.mark.skipif(not gui._WIN32_AVAILABLE,
                                  reason="Win32-API nur unter Windows")


@_nur_windows
def test_find_top_window_ohne_treffer():
    # EnumWindows inkl. Callback-Signatur funktioniert; kein Treffer -> None
    assert gui._find_top_window(lambda hwnd: False) is None


@_nur_windows
def test_find_top_window_ausnahme_im_predicate():
    # Eine Ausnahme im Callback darf weder durchschlagen noch einen Treffer liefern
    def _fehler(hwnd):
        raise RuntimeError("Test")
    assert gui._find_top_window(_fehler) is None


@_nur_windows
def test_win_helpers_auf_sichtbarem_fenster():
    # Das Handle aus dem Callback bleibt gültig (auf 64-bit nicht
    # abgeschnitten) und liefert PID, Klassenname und Grösse.
    hwnd = gui._find_top_window(lambda h: True)
    if hwnd is None:
        pytest.skip("kein sichtbares Fenster (z.B. ohne Desktop-Sitzung)")
    assert gui._user32.IsWindow(hwnd)
    assert gui._win_pid(hwnd) > 0
    assert gui._win_class_name(hwnd)
    w, h = gui._win_size(hwnd)
    assert w >= 0 and h >= 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# ─── stac_api.parse_geotiff_header / needs_raster_viewer ────────────────────

def _tiff_header(entries, big=False, order="<"):
    """Minimaler TIFF/BigTIFF-Header mit einem IFD. entries: [(tag, typ, werte)];
    Werte, die nicht inline passen, folgen hinter dem IFD (wie bei GDAL)."""
    import struct
    fmt = {3: "H", 4: "I", 16: "Q"}
    off = "Q" if big else "I"
    head = (b"II" if order == "<" else b"MM") + (
        struct.pack(order + "HHHQ", 43, 8, 0, 16) if big else struct.pack(order + "HI", 42, 8))
    inline = 8 if big else 4
    extra_pos = len(head) + (8 if big else 2) + len(entries) * (20 if big else 12) + inline
    body, extra = struct.pack(order + ("Q" if big else "H"), len(entries)), b""
    for tag, typ, vals in entries:
        raw = struct.pack(order + fmt[typ] * len(vals), *vals)
        if len(raw) <= inline:
            value = raw.ljust(inline, b"\0")
        else:
            value = struct.pack(order + off, extra_pos + len(extra))
            extra += raw
        body += struct.pack(order + "HH", tag, typ) + struct.pack(order + off, len(vals)) + value
    return head + body + b"\0" * inline + extra


# Bildstruktur-Tags (BitsPerSample 258, Compression 259, Photometric 262,
# SamplesPerPixel 277, Predictor 317, ExtraSamples 338, SampleFormat 339)
# wie in den Assets der Collection
_NRGB_16BIT = [(258, 3, [16] * 4), (259, 3, [5]), (262, 3, [1]), (277, 3, [4]), (338, 3, [0, 0, 0])]
_RGBN_8BIT = [(258, 3, [8] * 4), (259, 3, [8]), (262, 3, [2]), (277, 3, [4]), (317, 3, [2]), (338, 3, [0])]
_DOP_JPEG = [(258, 3, [8] * 3), (259, 3, [7]), (262, 3, [6]), (277, 3, [3])]
_HILLSHADE_JPEG = [(258, 3, [8]), (259, 3, [7]), (262, 3, [1]), (277, 3, [1])]
_DSM_FLOAT = [(258, 3, [32]), (259, 3, [5]), (262, 3, [1]), (277, 3, [1]), (339, 3, [3])]
_DIFF_FLOAT_PRED3 = [(258, 3, [32]), (259, 3, [8]), (262, 3, [1]), (277, 3, [1]), (317, 3, [3]), (339, 3, [3])]
_ZSTD_8BIT = [(258, 3, [8] * 3), (259, 3, [50000]), (262, 3, [2]), (277, 3, [3])]
_FLOAT64 = [(258, 3, [64]), (259, 3, [5]), (262, 3, [1]), (277, 3, [1]), (339, 3, [3])]
_JPEG_4BAND = [(258, 3, [8] * 4), (259, 3, [7]), (262, 3, [2]), (277, 3, [4])]


@pytest.mark.parametrize("big", [False, True])
@pytest.mark.parametrize("order", ["<", ">"])
def test_parse_geotiff_header_nrgb_16bit(big, order):
    info = api.parse_geotiff_header(_tiff_header(_NRGB_16BIT, big=big, order=order))
    assert info == {"bits": 16, "samples": 4, "photometric": 1, "extra_samples": [0, 0, 0],
                    "compression": 5, "sample_format": 1, "predictor": 1, "planar": 1}


@pytest.mark.parametrize("entries, expected", [
    (_NRGB_16BIT, True),        # 16 bit, LZW
    (_RGBN_8BIT, True),         # Deflate + Prädiktor 2
    (_DOP_JPEG, True),          # JPEG YCbCr
    (_HILLSHADE_JPEG, True),    # JPEG einbandig
    (_DSM_FLOAT, True),         # Gleitkomma → Höhenfarben
    (_DIFF_FLOAT_PRED3, True),  # Gleitkomma-Prädiktor
    (_ZSTD_8BIT, False),        # Kompression nicht unterstützt → map.geo.admin.ch
    (_FLOAT64, False),          # 64-bit-Gleitkomma nicht unterstützt
    (_JPEG_4BAND, False),       # JPEG nur mit 1 oder 3 Bändern
])
def test_raster_viewer_supports(entries, expected):
    info = api.parse_geotiff_header(_tiff_header(entries, big=True))
    assert api.raster_viewer_supports(info) is expected


def test_parse_geotiff_header_rejects_non_tiff():
    with pytest.raises(ValueError):
        api.parse_geotiff_header(b"LASF" + b"\0" * 100)


def test_parse_geotiff_header_truncated():
    data = _tiff_header(_NRGB_16BIT, big=True)
    with pytest.raises(ValueError):
        api.parse_geotiff_header(data[:40])


# ─── GUI: Farbe von "GUI Viewer öffnen" nach Auswahl ─────────────────────────

class _ViewerBtnAppStub:
    _VIEWER_WIN_BTN_LABEL = gui.StacMonitorApp._VIEWER_WIN_BTN_LABEL
    _VIEWER_DESELECT_BTN_LABEL = gui.StacMonitorApp._VIEWER_DESELECT_BTN_LABEL
    _refresh_viewer_btn = gui.StacMonitorApp._refresh_viewer_btn
    _on_viewer_win_btn = gui.StacMonitorApp._on_viewer_win_btn
    _checked_asset_nodes = gui.StacMonitorApp._checked_asset_nodes

    def __init__(self, n_checked, n_unchecked=2):
        self._nodes = {"item::i": {"kind": "item"}}
        self._checked = {}
        for k in range(n_checked + n_unchecked):
            nid = f"asset::i::a{k}"
            self._nodes[nid] = {"kind": "asset"}
            self._checked[nid] = k < n_checked
        self._viewer_win_btn = _BtnStub()

    def _is_checked(self, nid):
        return self._checked.get(nid, False)

    # Aufrufe der beiden Zielaktionen protokollieren statt ausführen
    def _deselect_all(self, spinner_btn=None):
        self.called = ("deselect", spinner_btn)

    def _open_viewer_window(self):
        self.called = ("open", None)


@pytest.mark.parametrize("n, style, text", [
    (0, "TButton", "GUI Viewer öffnen"),               # nichts gewählt: Standard-Grau
    (1, "Green.TButton", "GUI Viewer öffnen"),         # genau ein Asset: grün
    (3, "Amber.TButton",                               # mehrere: amber, Abwahl
     "Viewer: nur 1 Asset – abwählen"),
])
def test_viewer_btn_style_by_selection(n, style, text):
    app = _ViewerBtnAppStub(n)
    app._refresh_viewer_btn()
    assert app._viewer_win_btn.kw["style"] == style
    assert app._viewer_win_btn.kw["text"] == text


@pytest.mark.parametrize("n, action", [
    (0, "open"),        # _open_viewer_window meldet selbst "Auswahl erforderlich"
    (1, "open"),
    (2, "deselect"),
])
def test_viewer_btn_click_dispatch(n, action):
    app = _ViewerBtnAppStub(n)
    app._on_viewer_win_btn()
    assert app.called[0] == action
    if action == "deselect":
        # Spinner auf dem geklickten Button, nicht auf "Alles abwählen"
        assert app.called[1] is app._viewer_win_btn
