# STAC Monitor – ch.swisstopo.spezialbefliegungen

GUI-Tool zur Überwachung der **STAC-Collection**
`ch.swisstopo.spezialbefliegungen` auf INT- und PROD-Umgebung von swisstopo /
BGDI. Read-only-GUI.

Angebunden ist die **STAC-API v1** (`.../api/stac/v1/`, liefert
`stac_version: 1.0.0`). Der Vorgänger `v0.9` antwortet noch, ist aber
abgekündigt – die Endpunkte stehen in `ENVIRONMENTS` in `api/stac_api.py`.

## Schnellstart

1. **Kein Login nötig:** Die STAC-API ist für Lesezugriffe öffentlich. Der
   Firmenproxy ist im Code hinterlegt, siehe [Einrichtung](#einrichtung)
2. Tool starten: WIN-Taste + cmd (Terminal starten):

   ```bash
   python pfad/GUI_STACmonitor.py
   ```
<img width="968" height="911" alt="image" src="https://github.com/user-attachments/assets/f8de60b2-cb5e-4d97-b75c-1a9ef1808aec" />


### Tab STAC

3. Im GUI oben (Abschnitt 1): **Umgebung** wählen (Default PROD)
4. Optional Filter setzen (Auftragstyp, Jahr, Area, Item-ID, Asset-Key,
   Dateiendung tif/laz/jpg/kml/txt),
   dann in Abschnitt 1 **ITEM-Liste laden** klicken (daneben:
   **STAC Browser öffnen**)
5. In der Baumansicht die gewünschten Items/Assets per Checkbox auswählen
   (oder **Alles auswählen**)
6. Im Bereich **STAC-Funktionen** (Details siehe
   [STAC-Funktionen](#stac-funktionen-button-leiste-unter-der-baumansicht)):
   - **Quality Check**: **Assets prüfen (HEAD)** für Status & Grösse,
     danach optional filtern (**Fehlerhafte anzeigen**, **ITEMs ohne
     Thumbnail**, **ITEMs only with Thumbnail**, **Assets ohne Description**)
   - **Export Links**: **STAC-Browser**, **STAC-JSON** oder
     **Asset-Download** (bzw. **Asset-href-Links**) als Datei exportieren
   - **direkter Download**: **Download Assets** auf die eigene Festplatte
7. **ASSET Viewer**: ein ausgewähltes Asset im angedockten Fenster anzeigen –
   GeoTIFFs im eigenen Raster-Viewer mit Landeskarte, COPC-Punktwolken
   (`.copc.laz`) im eigenen 3D-Viewer, EBO/EBN-Tagesübersichten (KML) in
   map.geo.admin.ch (siehe [Punktwolken-Viewer](#punktwolken-viewer-copc) und
   [Raster-Viewer](#raster-viewer-geotiff))

## Funktionen

### Tab STAC – Laden & Auswahl

- **Items laden & filtern** – ganze Collection oder gezielt per Item-ID;
  Filter nach Auftragstyp, Jahr, Area, Item-ID, Asset-Key (Teilstring im
  Key oder Dateinamen, z.B. `nrgb`, `16bit`) und Dateiendung
  (tif, copc.laz/laz, jpg, kml, txt)
- **Auswahl per Checkbox** – einzelne Assets oder ganze Items, inkl.
  **Alles auswählen** / **Alles abwählen**

### STAC-Funktionen (Button-Leiste unter der Baumansicht)

- Gruppe **Quality Check**:
  - **Assets prüfen (HEAD)** – prüft Status, Dateigrösse und
    Änderungsdatum der ausgewählten Assets. Assets über 50 GB (von
    CloudFront normalerweise mit Fehler 400 gemeldet) werden korrekt als
    ✓ **>50GB** statt als Fehler erkannt
  - **Fehlerhafte anzeigen** – blendet die Baumansicht auf Assets mit
    Fehlerstatus ein. Wird nach der HEAD-Prüfung **rot**, falls es unter
    den aktuellen Filtereinstellungen fehlerhafte Assets gibt – ohne Fehler
    bleibt die Schrift neutral
  - **ITEMs ohne Thumbnail** – nur bei Auftragstyp RAM sichtbar
    (Thumbnail-Pflicht); zeigt Items ohne Thumbnail-Asset
  - **ITEMs only with Thumbnail** – zeigt Items, die genau ein Asset
    besitzen und dieses ein Thumbnail ist (also ohne echte Nutzdaten)
  - **Assets ohne Description** – zeigt Assets ohne bzw. mit leerer
    `description` (Thumbnails ausgenommen). Solange aktiv, wird der
    Export-Button **Asset-Download** zu **Asset-href-Links** (siehe unten)

  Alle Filter-Buttons sind Toggles: aktiv **amber** beschriftet mit **Alle
  Assets wieder anzeigen**, ein zweiter Klick hebt den Filter auf. Sie
  lassen sich untereinander und mit den Filtern oben kombinieren; beim
  Umschalten wird die Auswahl zurückgesetzt
- Gruppe **Export Links** – erzeugt Textdateien zur Auswahl, jeweils mit
  Vorschau vor dem Speichern:
  - **STAC-Browser** – ausschliesslich die STAC-Browser-Links der Items
    (TXT), inkl. Jahr und Area als Info-Zeile. Bewusst ohne Asset-Links;
    die Item-Auswahl ist dieselbe wie bei **Asset-Download**
  - **STAC-JSON** – die Auswahl als valide STAC-1.0.0-ItemCollection
    (GeoJSON FeatureCollection), also maschinenlesbar für pystac, GDAL/OGR
    (STACIT) oder QGIS – inkl. der von der API nicht mitgelieferten
    `stac_extensions`-Deklaration
  - **Asset-Download** – Download-Links der Auswahl zum Weitergeben an
    Kunden, je Item zusätzlich der STAC-Browser-Link auf der `item`-Zeile;
    bei Assets über 50 GB inkl. Hinweis auf die nötige Download-Methode.
    Bei aktivem **Assets ohne Description** heisst der Button
    **Asset-href-Links** und exportiert eine reine href-Liste (Eingabe für
    topo-STACassetEditor); er wird **grün**, sobald Assets gelistet sind
- Gruppe **direkter Download** → **Download Assets** – lädt die ausgewählten
  Assets direkt auf die eigene Festplatte (ein Unterordner pro Item). Assets
  über 50 GB werden automatisch in Teilstücken heruntergeladen, da sie sonst
  am CloudFront-Limit scheitern würden
- Gruppe **ASSET Viewer** – ausgewählte GeoTIFFs bzw. Tagesübersichten
  direkt in map.geo.admin.ch anzeigen:
  - **Link auf Kartenviewer** – öffnet die Ansicht im Browser
  - **GUI Viewer öffnen** – öffnet genau ein Asset in einem angedockten
    Viewer-Fenster: GeoTIFFs im Raster-Viewer, COPC im Punktwolken-Viewer,
    EBO/EBN-Fotos als Tagesübersicht in map.geo.admin.ch (siehe unten). Der
    Button wird **grün**, sobald genau ein Asset gewählt ist. Sind es mehrere,
    wird er **amber** zu „Viewer: nur 1 Asset – abwählen“; ein Klick
    verwirft die Auswahl, danach ist er wieder „GUI Viewer öffnen“

### Punktwolken-Viewer (COPC)

3D-Viewer für Cloud-Optimized Point Clouds nach dem Vorbild von Potree, ohne
Installation: läuft im angedockten Chrome/Edge-Fenster, die nötigen
Bibliotheken liegen im Repo (`viewer/static/vendor`).

- **Start**: Draufsicht auf die ganze Punktwolke, Norden oben
- **Navigation**:
  - **Linke Maustaste ziehen** – verschieben (der gegriffene Punkt bleibt
    unter dem Zeiger)
  - **Mausrad drehen** – zoomen zum Punkt unter dem Zeiger
  - **Mausrad gedrückt ziehen** (oder rechte Maustaste, Shift+links) –
    3D-Ansicht um den angeklickten Punkt drehen
  - **Doppelklick** – an den Punkt heranfliegen
  - **⌂ Zoom to COPC** – zurück zur Draufsicht auf die ganze Punktwolke
  - **Klick auf den Nordpfeil** – einnorden: dreht die Ansicht um die
    Bildmitte, bis Norden oben ist (Neigung und Zoom bleiben)
- **Darstellung**: Höhe (Turbo-Farbskala über Min–Max aus dem LAS-Header),
  Intensität (linear 0–65 535), Klassifikation (ASPRS-Klassen mit Legende),
  RGB (nur Punktformat 7/8, z.B. KRY ab 2026 – dort Standard; als 16 bit
  gemäss LAS 1.4). Ohne Korrekturen: Ausreisser stauchen die Höhenfarben,
  nicht normierte Intensität/RGB erscheinen dunkel, Lücken zwischen den
  Punkten bleiben sichtbar. Die Legende weist auf auffällige Werte hin (z.B.
  „Intensität 0“, „RGB nur 8 bit gespeichert“)
- **Ausdünnung**: keine, jeder 2./4./10./20. Punkt – zufällig und
  gleichmässig über die Fläche, unabhängig von der Punktreihenfolge in der
  Datei; betrifft nur die Darstellung
- **Shadow (EDL)**: Schattierung per Eye-Dome-Lighting für die 3D-Wirkung
  (beim Öffnen eingeschaltet)
- Punktgrösse fest 1 Pixel; höchstens 8 Mio. Punkte gleichzeitig (ohne
  GPU/Software-Rendering 2 Mio.) – feinere Stufen werden beim Heranzoomen
  nachgeladen
- Panel und 3D-Hintergrund folgen dem Dark/Hell-Modus der GUI, auch beim
  Umschalten mit offenem Viewer
- **Koordinaten** des Punktes unter dem Mauszeiger unten rechts (E/N/H in
  LV95, sofern das WKT im Header LV95 ausweist); Koordinatensystem aus dem
  LAS-Header oben im Panel

Technik:

- Es wird nie die ganze Datei geladen: Header, Oktree-Hierarchie und nur die
  gerade sichtbaren Detailstufen kommen per HTTP-Range-Request (COPC 1.0).
  Auch Punktwolken mit über 1 Mrd. Punkten / 13 GB sind nach wenigen Sekunden
  in der Übersicht sichtbar
- Ein lokaler HTTP-Server (`viewer/server.py`, nur Standardbibliothek,
  ausschliesslich auf `127.0.0.1`, zufälliger Port) liefert die Viewer-Dateien
  aus und reicht die Range-Requests über dieselbe Verbindungslogik wie der
  restliche Monitor weiter (Firmenproxy mit Fallback auf Direktverbindung).
  Er startet beim ersten Öffnen einer Punktwolke und endet mit der GUI
- Dekomprimierung (LAZ) mit laz-perf als WebAssembly in Web Workern,
  Darstellung mit three.js (WebGL 2)
- Detailstufen-Auswahl und EDL nach dem Verfahren von Potree (Schütz 2016,
  *Potree: Rendering Large Point Clouds in Web Browsers*, TU Wien)
- Fehlersuche: im Viewer-Fenster F12 → Konsole, `window.viewer`

### Raster-Viewer (GeoTIFF)

Alle GeoTIFF-Assets der Collection öffnet **GUI Viewer öffnen** im eigenen
Raster-Viewer, im gleichen Stil wie der Punktwolken-Viewer und mit der
**Landeskarte von swisstopo** als Hintergrund (bei `dsm-diff`: Relief
**swissSURFACE3D**). map.geo.admin.ch kann keine
16-bit-COGs darstellen, nimmt bei 4-Band-COGs das vierte Band immer als Alpha
(bei den RGBN-Mosaiken ist es NIR) und zeigt das DSM ohne Farbskala.

| Asset | Darstellung | Panel |
|---|---|---|
| `nrgb-16bit` (16 bit, N R G B) | immer NRG (Falschfarben-Infrarot), linear 0–65 535 | ⌂ Zoom to COG |
| `rgbn-mosaic` (8 bit, R G B N, ab 2026) | Umschalter **RGB \| NRG** | ⌂ Zoom to COG |
| `rgb-mosaic`, `qdop-*` (8 bit, JPEG) | wie gespeichert | ⌂ Zoom to Asset |
| `dsm-hillshade` (8 bit, JPEG) | Graustufen | ⌂ Zoom to Asset |
| `dsm-raster` (32 bit Gleitkomma) | Höhenfarben (Turbo) über Min–Max der Höhen, unplausible Werte dunkelgrau, mit Legende | ⌂ Zoom to Asset |
| `dsm-diff` (32 bit Gleitkomma) | feste Klassen 1–2–5–10–20–50–100 m (blau negativ, rot positiv), \|Δ\| ≤ 1 m transparent (abschaltbar), über swissSURFACE3D-Relief, mit Legende | ⌂ Zoom to Asset |

- **Navigation**: ziehen = verschieben, Mausrad = zoomen zum Mauszeiger,
  Doppelklick = heranzoomen; **⌂ Zoom to COG/Asset** zurück zur Gesamtansicht
- **Unten rechts**: Koordinaten (E/N bei EPSG:2056) und die Rohwerte unter dem
  Mauszeiger (Bänder bzw. Höhe in m); stammen sie aus einer Übersicht, steht
  deren Auflösung dabei
- Transparenz über die interne Maske der COG bzw. den NoData-Wert
- Hintergrund: WMTS `ch.swisstopo.pixelkarte-farbe` (LV95), direkt von
  wmts.geo.admin.ch

Welcher Viewer: Die GUI liest vor dem Öffnen den TIFF-Header (ein
Range-Request). Kann der Raster-Viewer das Format nicht lesen (z.B. ZSTD oder
64-bit-Gleitkomma), öffnet sich wie bisher map.geo.admin.ch.

Bandzuordnung aus der Datei: GDAL-Metadatum `COLORINTERP` (16 bit: N R G B),
sonst Photometric RGB/YCbCr (8 bit RGBN: R G B, Band 4 = NIR).

**Darstellung ohne Korrekturen** – der Viewer zeigt die Daten so, wie sie
auf STAC liegen, damit Fehler sichtbar sind:

- 8 bit 1:1 (0–255), 16 bit linear über den vollen Bereich (0–65 535), ohne
  Kontraststreckung – zu dunkle Daten erscheinen dunkel
- Gleitkomma (DSM): Farbskala über Minimum–Maximum der Höhen in der
  kleinsten Übersicht. Werte mit Betrag über 1 000 000 m können keine Höhen
  sein: Sie werden nicht ausgeblendet, sondern **dunkelgrau** gezeichnet, und
  die Legende nennt Anzahl und Wertebereich. Beispiel: Bei den meisten DSM ab
  2016 wurde beim Rechnen der Übersichten NoData (−3.4e38) mitgemittelt – am
  Datenrand entstehen Werte wie −2.6e38 oder +1.8e37, die nicht exakt NoData
  sind. Beim Herauszoomen zeigt sich das als dunkelgrauer Saum; in
  Originalauflösung verschwindet er, weil die Daten dort korrekt sind
- Transparent ist nur, was die Datei als ungültig deklariert (interne Maske,
  Alpha-Band, NoData). Falsch markierte Füllflächen bleiben sichtbar, z.B.
  weisse Blöcke (N=R=G=65535, B=0, laut Maske gültig) bei kry 2013,
  2018–2023 oder schwarze Rahmen ohne Maske/NoData bei kry 2024

Technik: eigener COG-Leser ohne Zusatzbibliothek (TIFF/BigTIFF, Übersichten,
Masken; LZW, Deflate über den eingebauten `DecompressionStream`, JPEG über
den eingebauten JPEG-Decoder, Prädiktor 2 und 3; 8/16 bit und 32-bit-
Gleitkomma) in Web Workern, Darstellung mit Canvas 2D (keine GPU nötig). Nur
die sichtbaren Kacheln der passenden Übersichtsstufe werden geladen; die
Pixelwerte stimmen mit GDAL überein.

### Weitere Funktionen

- Statistik (OK/Fehler/Gesamtgrösse), Item-JSON-Detailansicht,
  Hell/Dark-Theme

## Voraussetzungen

- Python 3.11+ mit Tkinter (in der Standard-Windows-Installation enthalten)
- Paket `requests` (`pip install requests`)
- Für das angedockte Viewer-Fenster: Google Chrome oder Microsoft Edge.
  Die Fenstersteuerung läuft über die Windows-API per `ctypes`
  (Standardbibliothek) – kein `pywin32`, keine Installation zur Laufzeit
- Für den Punktwolken-Viewer zusätzlich WebGL 2 im Browser (Standard in
  Chrome/Edge; auf VDIs ohne GPU läuft es über Software-Rendering langsamer)

## Einrichtung

Zugangsdaten braucht der Monitor keine: Er liest nur (GET/HEAD), und die
STAC-API von swisstopo/BGDI ist für Lesezugriffe öffentlich.

Der Firmenproxy `proxy-bvcol.admin.ch:8080` ist in `api/stac_api.py`
hinterlegt (`_DEFAULT_PROXY_URL`). Im Bundesnetz läuft der Zugriff
automatisch darüber; ausserhalb (z.B. privater Rechner) schaltet das Tool
selbstständig auf eine Direktverbindung um.

Nur falls ein anderer Proxy nötig ist: Datei `proxys/proxy_config.json`
anlegen. Verwendet wird der erste Eintrag mit `"enabled": true`:

```json
{"proxies": [{"url": "http://proxy.example.ch:8080", "enabled": true}]}
```

## Dateien

| Datei | Zweck |
|---|---|
| `GUI_STACmonitor.py` | GUI-Anwendung (Tkinter) |
| `api/stac_api.py` | STAC-API-Hilfsfunktionen (inkl. Download) |
| `viewer/server.py` | Lokaler HTTP-Server für die eigenen Viewer |
| `viewer/static/` | Punktwolken-Viewer (`pointcloud.html`), Raster-Viewer (`raster.html`) und mitgelieferte Bibliotheken (`vendor/`, mit Lizenzen) |
| `test/test_functions.py` | Unit-Tests (pytest) |
| `test/test_viewer_server.py` | Unit-Tests des Viewer-Servers (pytest) |
