// basemap.js – Hintergrundkarte des Raster-Viewers von swisstopo, direkt vom
// WMTS-Dienst wmts.geo.admin.ch: Landeskarte (Standard) oder – für
// DSM-Differenzen – das multidirektionale Relief von swissSURFACE3D.
//
// Kachelraster LV95 (EPSG:2056) gemäss WMTS-Capabilities: Ursprung oben links
// 2 420 000 / 1 350 000, 256 × 256 px; TileMatrixSet 2056_27 (28 Stufen bis
// 0.25 m) bzw. 2056_26 (27 Stufen bis 0.5 m). Nutzung frei (OGD swisstopo),
// Quellenangabe "© swisstopo".

const ORIGIN_X = 2420000;
const ORIGIN_Y = 1350000;
const EXTENT_W = 480000;   // bis 2 900 000
const EXTENT_H = 320000;   // bis 1 030 000
const TILE = 256;
const RESOLUTIONS = [
  4000, 3750, 3500, 3250, 3000, 2750, 2500, 2250, 2000, 1750, 1500, 1250, 1000, 750,
  650, 500, 250, 100, 50, 20, 10, 5, 2.5, 2, 1.5, 1, 0.5, 0.25,
];
const WMTS = "https://wmts.geo.admin.ch/1.0.0";
const MAX_LOADS = 8;
const MAX_TILES = 400;

// maxZoom: feinste Stufe des TileMatrixSet (Index in RESOLUTIONS)
const LAYERS = {
  landeskarte: {
    id: "ch.swisstopo.pixelkarte-farbe", ext: "jpeg", maxZoom: 27,
    attribution: "Hintergrund: Landeskarte © swisstopo",
  },
  swisssurface3d: {
    id: "ch.swisstopo.swisssurface3d-reliefschattierung-multidirektional", ext: "png", maxZoom: 26,
    attribution: "Hintergrund: swissSURFACE3D Relief © swisstopo",
  },
};

export class Basemap {
  /** onLoad: wird nach jeder geladenen Kachel aufgerufen (neu zeichnen).
   *  layer: Schlüssel in LAYERS. */
  constructor(onLoad, layer = "landeskarte") {
    this.layer = LAYERS[layer] ?? LAYERS.landeskarte;
    this.attribution = this.layer.attribution;
    this.onLoad = onLoad;
    this.tiles = new Map();
    this.loading = 0;
    this.frame = 0;
  }

  /** Stufe, die nicht feiner als nötig ist (≤ 1.25 Kartenpixel je Gerätepixel). */
  _zoom(resDevice) {
    for (let z = this.layer.maxZoom; z >= 0; z--) {
      if (RESOLUTIONS[z] >= resDevice / 1.25) return z;
    }
    return 0;
  }

  _range(z, left, top, right, bottom) {
    const span = TILE * RESOLUTIONS[z];
    const cols = Math.ceil(EXTENT_W / span);
    const rows = Math.ceil(EXTENT_H / span);
    return {
      c0: Math.max(0, Math.floor((left - ORIGIN_X) / span)),
      c1: Math.min(cols - 1, Math.floor((right - ORIGIN_X) / span)),
      r0: Math.max(0, Math.floor((ORIGIN_Y - top) / span)),
      r1: Math.min(rows - 1, Math.floor((ORIGIN_Y - bottom) / span)),
    };
  }

  _drawLevel(ctx, z, f, right, bottom, missing) {
    const r = this._range(z, f.left, f.top, right, bottom);
    const span = TILE * RESOLUTIONS[z];
    for (let row = r.r0; row <= r.r1; row++) {
      for (let col = r.c0; col <= r.c1; col++) {
        const key = `${z}/${col}/${row}`;
        const tile = this.tiles.get(key);
        if (tile) tile.used = this.frame;
        if (tile?.state === "ready") {
          const x0 = ORIGIN_X + col * span;
          const y0 = ORIGIN_Y - row * span;
          const sx = Math.round((x0 - f.left) / f.resDevice);
          const sy = Math.round((f.top - y0) / f.resDevice);
          const sw = Math.round((x0 + span - f.left) / f.resDevice) - sx;
          const sh = Math.round((f.top - (y0 - span)) / f.resDevice) - sy;
          ctx.imageSmoothingEnabled = true;
          ctx.drawImage(tile.img, sx, sy, sw, sh);
        } else if (!tile && missing) {
          missing.push({ key, z, col, row, d: (col - (r.c0 + r.c1) / 2) ** 2 + (row - (r.r0 + r.r1) / 2) ** 2 });
        }
      }
    }
  }

  /** Zeichnet die Karte für den Ausschnitt f = { left, top, resDevice } (Gerätepixel). */
  draw(ctx, f, width, height) {
    this.frame++;
    const right = f.left + width * f.resDevice;
    const bottom = f.top - height * f.resDevice;
    const z = this._zoom(f.resDevice);
    // Gröbere, schon geladene Stufen zuerst: überbrückt das Nachladen beim Zoomen
    for (const zz of [z - 3, z - 2, z - 1]) {
      if (zz >= 0) this._drawLevel(ctx, zz, f, right, bottom, null);
    }
    const missing = [];
    this._drawLevel(ctx, z, f, right, bottom, missing);
    missing.sort((a, b) => a.d - b.d);
    for (const m of missing) {
      if (this.loading >= MAX_LOADS) break;
      this._load(m);
    }
    this._evict();
  }

  _load({ key, z, col, row }) {
    const img = new Image();
    const tile = { img, state: "loading", used: this.frame };
    this.tiles.set(key, tile);
    this.loading++;
    img.decoding = "async";
    img.onload = () => {
      tile.state = "ready";
      this.loading--;
      this.onLoad();
    };
    img.onerror = () => {
      // Ausserhalb der Schweiz oder offline: Kachel leer lassen, nicht erneut laden
      tile.state = "error";
      this.loading--;
      this.onLoad();
    };
    img.src = `${WMTS}/${this.layer.id}/default/current/2056/${z}/${col}/${row}.${this.layer.ext}`;
  }

  _evict() {
    if (this.tiles.size <= MAX_TILES) return;
    const old = [...this.tiles.entries()]
      .filter(([, t]) => t.state !== "loading" && t.used < this.frame)
      .sort((a, b) => a[1].used - b[1].used);
    for (const [key] of old.slice(0, this.tiles.size - MAX_TILES)) this.tiles.delete(key);
  }
}
