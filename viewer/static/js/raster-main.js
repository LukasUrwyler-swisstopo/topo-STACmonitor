// raster-main.js – Raster-Viewer für die GeoTIFF-Assets (Einstieg von raster.html)
// mit der Landeskarte von swisstopo als Hintergrund (Differenzmodelle:
// Relief swissSURFACE3D).
//
// Grundsatz: Die Daten werden so dargestellt, wie sie in der Datei stehen –
// ohne Kontraststreckung und ohne Korrekturen. Transparent ist nur, was die
// Datei selbst als ungültig deklariert (interne Maske, Alpha-Band, NoData) –
// einzige Ausnahme: die abschaltbare ±1-m-Schwelle bei Differenzmodellen.
// Zu dunkle Bilder oder falsch markierte Füllflächen sind so sichtbar.
//
//   8 bit                Werte 1:1 (0–255)
//   16 bit               linear über den vollen Bereich (0–65535 → 0–255)
//   16 bit NRGB          immer Falschfarben-Infrarot (NRG)
//   8 bit RGBN           umschaltbar RGB | NRG (map.geo.admin.ch nimmt Band 4 als Alpha)
//   8 bit RGB / NRG      wie gespeichert (DOP, qdop)
//   1 Band 8/16 bit      Graustufen (Hillshade)
//   1 Band Gleitkomma    Höhenfarben über Minimum–Maximum der Daten (DSM);
//                        Differenzmodelle (Asset "…-diff") in festen Klassen
//                        (1–2–5–10–20–50–100 m, blau negativ, rot positiv),
//                        |Δ| ≤ 1 m standardmässig transparent (Schalter im
//                        Panel); unplausible Werte (Betrag > 10⁶ m)
//                        dunkelgrau statt in der Farbskala
//
// URL-Parameter: src   = Pfad/URL der GeoTIFF (Range-Requests nötig)
//                title = Anzeigename (z.B. Asset-Key; dient auch als Ersatz
//                        für die Bandfolge, falls die Datei keine deklariert)
//
// Ablauf: Header lesen (tiff.js) → kleinste Übersicht laden (bei Gleitkomma
// daraus Minimum–Maximum für die Farbskala) → je Zoomstufe die passende Übersicht kachelweise
// nachladen (cog-worker.js) → in Bildfarben umrechnen und mit Canvas 2D über
// der Hintergrundkarte (basemap.js) zeichnen.

import {
  $, fmtNumber, showMessage, hideMessage, startThemeSync, onThemeChange, WorkerPool, turboAt, GRADIENT_CSS,
} from "./common.js";
import { openCog, loadTileIndex, COMPRESSION_NAMES } from "./tiff.js";
import { Basemap } from "./basemap.js";

const CACHE_BYTES = 320 * 1024 * 1024;   // Kachel-Zwischenspeicher (Rohdaten + Bild)
const MAX_REQUESTS = 6;
const MAX_MAGNIFICATION = 16;             // höchstens 16 Bildschirmpixel je Bildpixel
const RETRY_MS = 5000;                     // fehlgeschlagene Kacheln danach erneut laden
const EXPONENT_FROM = 1e6;                 // grössere Beträge in Exponentialschreibweise anzeigen
// Gleitkomma-Raster (Höhen/Differenzen in m): Beträge über 1 000 000 m können
// keine Höhen sein. Solche Pixel – z.B. am Datenrand von DSM-Übersichten, wo
// beim Resampling NoData (−3.4e38) mitgerechnet wurde – werden NICHT
// ausgeblendet, sondern dunkelgrau gezeigt und zählen nicht für die
// Farbskala (sonst fiele das ganze DSM in eine einzige Farbe).
const IMPLAUSIBLE_ABS = 1e6;
const IMPLAUSIBLE_RGB = [35, 35, 35];       // Dunkelgrau (fast schwarz), neutral ohne Farbton
// Differenzmodelle: Beträge bis zu dieser Schwelle (m) gelten als "keine
// Änderung" und werden transparent – nur Darstellung, Werte bleiben abfragbar
const DIFF_HIDE_ABS = 1;
const BACKGROUND = { dark: ["#1b2436", "#07090f"], light: ["#fafafa", "#d9dadc"] };

// Differenzmodelle: feste Klassen nach |Δ| in m (untere Grenzen, Klasse = (b, nächste b]),
// unabhängig von den Daten. Eine lineare Skala über Min–Max (z.B. ±232 m)
// liesse alle Änderungen bis ~20 m fast weiss erscheinen.
const DIFF_BREAKS = [DIFF_HIDE_ABS, 2, 5, 10, 20, 50, 100];
// ColorBrewer "Blues"/"Reds" (9 Stufen, die zwei hellsten weggelassen, damit
// auch die kleinste Klasse über der Hintergrundkarte nicht weiss wirkt)
const DIFF_NEG = [[198, 219, 239], [158, 202, 225], [107, 174, 214], [66, 146, 198],
  [33, 113, 181], [8, 81, 156], [8, 48, 107]];
const DIFF_POS = [[252, 187, 161], [252, 146, 114], [251, 106, 74], [239, 59, 44],
  [203, 24, 29], [165, 15, 21], [103, 0, 13]];
const DIFF_NEUTRAL = [247, 247, 247];   // |Δ| ≤ Schwelle, wenn nicht ausgeblendet

/** Klassenfarbe einer Differenz v (a = |v|). */
function diffColor(v, a) {
  let k = 0;
  while (k < DIFF_BREAKS.length && a > DIFF_BREAKS[k]) k++;
  return k === 0 ? DIFF_NEUTRAL : (v < 0 ? DIFF_NEG : DIFF_POS)[k - 1];
}

const ROLE_NAMES = { R: "R", G: "G", B: "B", N: "NIR", A: "Alpha", Gray: "Wert" };
// Ausgeschrieben für die Werteliste unter dem Mauszeiger (ROLE_NAMES: Kurzform im Infopanel)
const ROLE_LABELS = { R: "Red", G: "Green", B: "Blue", N: "Nir", A: "Alpha", Gray: "Wert" };

async function main() {
  await startThemeSync();
  const params = new URLSearchParams(location.search);
  const src = params.get("src");
  const title = params.get("title") || "Raster";
  if (!src) throw new Error("Kein Asset angegeben (URL-Parameter 'src' fehlt).");
  $("title").textContent = title;
  $("title").title = title;
  document.title = `Raster – ${title}`;

  showMessage("Lese GeoTIFF-Header …");
  const cog = await openCog(new URL(src, location.href).href, title);
  if (cog.float && cog.samples !== 1) throw new Error("Gleitkomma-Raster werden nur einbandig unterstützt");
  const { levels } = cog;
  const coarsest = levels.length - 1;
  const maxValue = cog.bits === 16 ? 65535 : 255;
  const roleIndex = (r) => cog.roles.indexOf(r);

  // ── Art der Darstellung ───────────────────────────────────────────────────
  const kind = cog.float ? "value" : cog.samples === 1 ? "gray" : "color";
  const hasRgb = ["R", "G", "B"].every((r) => roleIndex(r) >= 0);
  const hasNir = hasRgb && roleIndex("N") >= 0;
  const MODES = {
    // 4 Bänder nach Rolle; 3 Bänder wie gespeichert (auch NRG-Komposite)
    rgb: cog.samples >= 4 && hasRgb ? ["R", "G", "B"].map(roleIndex) : [0, 1, 2],
    nrg: hasNir ? ["N", "R", "G"].map(roleIndex) : null,   // Falschfarben-Infrarot (CIR)
    gray: [0, 0, 0],
  };
  const canToggle = kind === "color" && hasNir && cog.bits === 8;
  let mode = kind === "gray" ? "gray" : hasNir && cog.bits === 16 ? "nrg" : "rgb";
  // Differenzmodell nach Produkttyp (Asset-Name), nicht nach den Werten –
  // sonst würde eine Verunreinigung im DSM die Art der Farbskala umschalten
  const diverging = kind === "value" && /(^|[-_])diff([-_.]|$)/i.test(title);
  let hideSmall = diverging;   // |Δ| ≤ DIFF_HIDE_ABS ausblenden (Schalter im Panel)

  // Transparenz: interne Maske, sonst Alpha-Band, sonst NoData-Wert
  const alphaBand = roleIndex("A");
  const transparency = cog.hasMask ? "mask" : alphaBand >= 0 ? "alpha" : cog.nodata != null ? "nodata" : "opaque";

  // ── Canvas, Ansicht, Hintergrundkarte ─────────────────────────────────────
  const canvas = $("view");
  const ctx = canvas.getContext("2d", { alpha: false });
  let dpr = window.devicePixelRatio || 1;
  let themeMode = "dark";
  const [bx0, by0, bx1, by1] = cog.bbox;
  const view = { cx: (bx0 + bx1) / 2, cy: (by0 + by1) / 2, res: 1 };   // res: m je CSS-Pixel
  const minRes = cog.pixelSizeX / MAX_MAGNIFICATION;
  let maxRes = 1;

  let drawPending = false;
  function requestDraw() {
    if (drawPending) return;
    drawPending = true;
    requestAnimationFrame(() => { drawPending = false; draw(); });
  }
  // Differenzmodelle über dem Relief (swissSURFACE3D): neutral grau, die
  // Klassenfarben bleiben lesbar; sonst Landeskarte
  const basemap = new Basemap(requestDraw, diverging ? "swisssurface3d" : "landeskarte");

  function fitView() {
    const w = canvas.clientWidth || window.innerWidth;
    const h = canvas.clientHeight || window.innerHeight;
    return { cx: (bx0 + bx1) / 2, cy: (by0 + by1) / 2, res: Math.max((bx1 - bx0) / w, (by1 - by0) / h) * 1.05 };
  }

  function resize() {
    dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(window.innerWidth * dpr);
    canvas.height = Math.round(window.innerHeight * dpr);
    canvas.style.width = `${window.innerWidth}px`;
    canvas.style.height = `${window.innerHeight}px`;
    maxRes = fitView().res * 8;
    requestDraw();
  }
  window.addEventListener("resize", resize);
  resize();
  Object.assign(view, fitView());
  onThemeChange((m) => { themeMode = m; requestDraw(); });

  // ── Kacheln ───────────────────────────────────────────────────────────────
  const pool = new WorkerPool(new URL("./cog-worker.js", import.meta.url),
    Math.max(1, Math.min(4, (navigator.hardwareConcurrency || 4) - 1)));
  const tiles = new Map();
  let cacheBytes = 0;
  let requests = 0;
  let lastError = "";
  let frame = 0;
  let paintVersion = 0;

  const tileKey = (li, tx, ty) => `${li}/${tx}/${ty}`;

  async function requestTile(li, tx, ty) {
    const level = levels[li];
    const tile = {
      key: tileKey(li, tx, ty), li, tx, ty, state: "loading", lastUsed: frame,
      w: Math.min(level.tileWidth, level.width - tx * level.tileWidth),
      h: Math.min(level.tileHeight, level.height - ty * level.tileHeight),
    };
    tiles.set(tile.key, tile);
    requests++;
    try {
      const index = await loadTileIndex(level);
      const i = ty * level.tilesX + tx;
      const imageSize = index.image.counts[i];
      if (!imageSize) {
        tile.state = "empty";   // keine Daten an dieser Stelle (GDAL: SPARSE_OK)
        return;
      }
      const maskSize = index.mask ? index.mask.counts[i] : 0;
      const r = await pool.run({
        url: cog.url,
        imageOffset: index.image.offsets[i], imageSize,
        maskOffset: index.mask ? index.mask.offsets[i] : 0, maskSize,
        compression: cog.compression, maskCompression: level.maskCompression, jpegTables: cog.jpegTables,
        predictor: cog.predictor, bits: cog.bits, samples: cog.samples,
        tileWidth: level.tileWidth, tileHeight: level.tileHeight, littleEndian: cog.littleEndian,
      });
      tile.samples = r.samples;
      tile.mask = r.mask;
      tile.bytes = r.samples.byteLength + (r.mask?.byteLength ?? 0) + tile.w * tile.h * 4;
      tile.state = "ready";
      cacheBytes += tile.bytes;
    } catch (err) {
      tile.state = "error";
      tile.failedAt = performance.now();
      lastError = err.message;
      setTimeout(requestDraw, RETRY_MS + 50);   // erneuter Versuch ohne Benutzeraktion
      console.warn(`Kachel ${tile.key}: ${err.message}`);
    } finally {
      requests--;
      requestDraw();
    }
  }

  /** Gültig gemäss Datei: Maske, Alpha-Band bzw. NoData. NaN lässt sich
   * nicht einfärben und bleibt transparent (GDAL-Konvention). */
  function isValid(tile, src, p) {
    if (cog.float && Number.isNaN(tile.samples[p])) return false;
    if (transparency === "mask") return !tile.mask || tile.mask[src] === 1;
    if (transparency === "alpha") return tile.samples[p + alphaBand] > 0;
    if (transparency === "nodata") {
      for (let b = 0; b < cog.samples; b++) if (tile.samples[p + b] !== cog.nodata) return true;
      return false;
    }
    return true;
  }

  /** Gültige Werte eines Bandes aus allen geladenen Kacheln der kleinsten Übersicht. */
  function* coarseValues(band) {
    const tw = levels[coarsest].tileWidth;
    for (const tile of tiles.values()) {
      if (tile.li !== coarsest || tile.state !== "ready") continue;
      for (let y = 0; y < tile.h; y++) {
        for (let x = 0; x < tile.w; x++) {
          const src = y * tw + x;
          const p = src * cog.samples;
          if (isValid(tile, src, p)) yield tile.samples[p + band];
        }
      }
    }
  }

  // ── Wertebereiche und Farbtabellen ────────────────────────────────────────
  let ranges = null;     // je Band [lo, hi]
  let luts = null;       // Ganzzahl-Bänder: Wert → 0–255
  let ramp = null;       // Gleitkomma (DSM): 256 Turbo-Farben
  let extent = null;     // Gleitkomma: [Minimum, Maximum] der kleinsten Übersicht
  let implausible = { count: 0, min: Infinity, max: -Infinity };   // in der kleinsten Übersicht

  /** Minimum–Maximum aller gültigen Werte der kleinsten Übersicht – ohne
   * Ausreisser zu kappen: unplausible Werte in den Daten zeigen sich so in
   * der Farbskala und in der Legende. */
  function floatRange() {
    let lo = Infinity, hi = -Infinity;
    implausible = { count: 0, min: Infinity, max: -Infinity };
    for (const v of coarseValues(0)) {
      if (Math.abs(v) > IMPLAUSIBLE_ABS) {
        implausible.count++;
        implausible.min = Math.min(implausible.min, v);
        implausible.max = Math.max(implausible.max, v);
        continue;
      }
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    }
    if (lo > hi) return [0, 1];
    extent = [lo, hi];
    if (diverging) {
      const m = Math.max(-lo, hi);
      [lo, hi] = [-m, m];
    }
    return [lo, hi > lo ? hi : lo + Math.max(1, Math.abs(lo) * 1e-6)];
  }

  function buildColors() {
    if (cog.float) {
      ranges = [floatRange()];
      ramp = new Uint8Array(256 * 3);
      for (let i = 0; i < 256; i++) ramp.set(turboAt(i), i * 3);
    } else {
      // Linear über den vollen Wertebereich des Datentyps, für alle Bänder gleich
      ranges = Array.from({ length: cog.samples }, () => [0, maxValue]);
      const lut = new Uint8ClampedArray(maxValue + 1);
      for (let v = 0; v <= maxValue; v++) lut[v] = (v * 255) / maxValue;
      luts = ranges.map(() => lut);
    }
    paintVersion++;
  }

  // ── Kachel in RGBA umrechnen (nur bei Bedarf, z.B. nach Moduswechsel) ─────
  function paintTile(tile) {
    const tw = levels[tile.li].tileWidth;
    const { w, h, samples: s, mask } = tile;
    const spp = cog.samples;
    const img = new ImageData(w, h);
    const out = img.data;
    // Schnelle Wege, wenn keine weitere Prüfung je Pixel nötig ist
    const opaque = transparency === "opaque";
    const maskOnly = transparency === "mask";
    if (kind === "value") {
      const [lo, hi] = ranges[0];
      const k = 255 / (hi - lo);
      for (let y = 0; y < h; y++) {
        let src = y * tw;
        let o = y * w * 4;
        for (let x = 0; x < w; x++, src++, o += 4) {
          if (!isValid(tile, src, src)) continue;   // bleibt transparent (Alpha 0)
          const v = s[src];
          const a = Math.abs(v);
          if (hideSmall && a <= DIFF_HIDE_ABS) continue;   // "keine Änderung"
          out[o + 3] = 255;
          if (a > IMPLAUSIBLE_ABS) {
            [out[o], out[o + 1], out[o + 2]] = IMPLAUSIBLE_RGB;
            continue;
          }
          if (diverging) {
            const c = diffColor(v, a);
            out[o] = c[0]; out[o + 1] = c[1]; out[o + 2] = c[2];
            continue;
          }
          const i = Math.max(0, Math.min(255, Math.round((v - lo) * k))) * 3;
          out[o] = ramp[i]; out[o + 1] = ramp[i + 1]; out[o + 2] = ramp[i + 2];
        }
      }
    } else {
      const [c0, c1, c2] = MODES[mode];
      const [l0, l1, l2] = [luts[c0], luts[c1], luts[c2]];
      for (let y = 0; y < h; y++) {
        let src = y * tw;
        let o = y * w * 4;
        for (let x = 0; x < w; x++, src++, o += 4) {
          const p = src * spp;
          out[o] = l0[s[p + c0]];
          out[o + 1] = l1[s[p + c1]];
          out[o + 2] = l2[s[p + c2]];
          out[o + 3] = opaque ? 255
            : maskOnly ? (!mask || mask[src] ? 255 : 0)
            : (isValid(tile, src, p) ? 255 : 0);
        }
      }
    }
    tile.canvas ??= new OffscreenCanvas(w, h);
    tile.canvas.getContext("2d").putImageData(img, 0, 0);
    tile.painted = paintVersion;
  }

  // ── Zeichnen ──────────────────────────────────────────────────────────────
  /** Feinste Stufe, die nicht feiner als nötig ist (≤ 1.25 Bildpixel je Gerätepixel). */
  function chooseLevel(resDevice) {
    for (let li = coarsest; li >= 0; li--) {
      if (levels[li].resX <= resDevice * 1.25) return li;
    }
    return 0;
  }

  function tileRange(li, x0, y0, x1, y1) {
    const L = levels[li];
    const tx0 = Math.max(0, Math.floor((x0 - cog.originX) / L.resX / L.tileWidth));
    const tx1 = Math.min(L.tilesX - 1, Math.floor((x1 - cog.originX) / L.resX / L.tileWidth));
    const ty0 = Math.max(0, Math.floor((cog.originY - y1) / L.resY / L.tileHeight));
    const ty1 = Math.min(L.tilesY - 1, Math.floor((cog.originY - y0) / L.resY / L.tileHeight));
    return { tx0, tx1, ty0, ty1 };
  }

  function tileBounds(li, tx, ty, w, h) {
    const L = levels[li];
    const x0 = cog.originX + tx * L.tileWidth * L.resX;
    const y1 = cog.originY - ty * L.tileHeight * L.resY;
    return [x0, y1 - h * L.resY, x0 + w * L.resX, y1];
  }

  function toScreen([x0, y0, x1, y1], f) {
    const sx0 = Math.round((x0 - f.left) / f.resDevice);
    const sx1 = Math.round((x1 - f.left) / f.resDevice);
    const sy0 = Math.round((f.top - y1) / f.resDevice);
    const sy1 = Math.round((f.top - y0) / f.resDevice);
    return [sx0, sy0, sx1 - sx0, sy1 - sy0];
  }

  function drawTile(tile, f) {
    tile.lastUsed = frame;
    if (tile.state !== "ready") return;
    if (tile.painted !== paintVersion) paintTile(tile);
    const [sx, sy, sw, sh] = toScreen(tileBounds(tile.li, tile.tx, tile.ty, tile.w, tile.h), f);
    // Verkleinern glätten, Vergrössern pixelgenau (Bildpixel bleiben sichtbar)
    ctx.imageSmoothingEnabled = sw < tile.w;
    ctx.drawImage(tile.canvas, 0, 0, tile.w, tile.h, sx, sy, sw, sh);
  }

  /** Fehlende Kachel bis zum Eintreffen aus der nächstgröberen vollständig
   * geladenen Stufe ergänzen – beschnitten auf ihre Fläche, damit an
   * geladenen Stellen keine unscharfen Säume der Übersicht sichtbar werden. */
  function drawFallback(bounds, li, f) {
    const [x0, y0, x1, y1] = bounds;
    for (let k = li + 1; k <= coarsest; k++) {
      const r = tileRange(k, x0, y0, x1, y1);
      const cover = [];
      let complete = true;
      for (let ty = r.ty0; ty <= r.ty1 && complete; ty++) {
        for (let tx = r.tx0; tx <= r.tx1; tx++) {
          const t = tiles.get(tileKey(k, tx, ty));
          if (!t || (t.state !== "ready" && t.state !== "empty")) { complete = false; break; }
          cover.push(t);
        }
      }
      if (!complete) continue;
      const [sx, sy, sw, sh] = toScreen(bounds, f);
      ctx.save();
      ctx.beginPath();
      ctx.rect(sx, sy, sw, sh);
      ctx.clip();
      cover.forEach((t) => drawTile(t, f));
      ctx.restore();
      return;
    }
  }

  function draw() {
    frame++;
    const W = canvas.width;
    const H = canvas.height;
    const [top, bottom] = BACKGROUND[themeMode] ?? BACKGROUND.dark;
    const gradient = ctx.createLinearGradient(0, 0, 0, H);
    gradient.addColorStop(0, top);
    gradient.addColorStop(1, bottom);
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, W, H);

    const resDevice = view.res / dpr;
    const f = { resDevice, left: view.cx - (W / 2) * resDevice, top: view.cy + (H / 2) * resDevice };
    basemap.draw(ctx, f, W, H);
    if (!ranges) return;

    const right = f.left + W * resDevice;
    const bottomY = f.top - H * resDevice;
    const li = chooseLevel(resDevice);
    const r = tileRange(li, f.left, bottomY, right, f.top);
    const missing = [];
    for (let ty = r.ty0; ty <= r.ty1; ty++) {
      for (let tx = r.tx0; tx <= r.tx1; tx++) {
        const tile = tiles.get(tileKey(li, tx, ty));
        if (tile?.state === "ready" || tile?.state === "empty") {
          drawTile(tile, f);
        } else {
          const L = levels[li];
          const w = Math.min(L.tileWidth, L.width - tx * L.tileWidth);
          const h = Math.min(L.tileHeight, L.height - ty * L.tileHeight);
          drawFallback(tileBounds(li, tx, ty, w, h), li, f);
          if (!tile) missing.push({ tx, ty, d: (tx - (r.tx0 + r.tx1) / 2) ** 2 + (ty - (r.ty0 + r.ty1) / 2) ** 2 });
          else tile.lastUsed = frame;
        }
      }
    }

    // Fehlende Kacheln von der Bildmitte nach aussen nachladen
    missing.sort((a, b) => a.d - b.d);
    for (const m of missing) {
      if (requests >= MAX_REQUESTS) break;
      requestTile(li, m.tx, m.ty);
    }
    evict();
    updateStats(li);
  }

  /** Am längsten unbenutzte Kacheln freigeben (die kleinste Übersicht bleibt). */
  function evict() {
    if (cacheBytes > CACHE_BYTES) {
      const candidates = [...tiles.values()]
        .filter((t) => t.state === "ready" && t.lastUsed < frame && t.li !== coarsest)
        .sort((a, b) => a.lastUsed - b.lastUsed);
      for (const t of candidates) {
        if (cacheBytes <= CACHE_BYTES) break;
        tiles.delete(t.key);
        cacheBytes -= t.bytes;
      }
    }
    // Fehlgeschlagene Kacheln (z.B. Netzwerkunterbruch) später erneut laden
    const now = performance.now();
    let retry = false;
    for (const t of tiles.values()) {
      if (t.state === "error" && now - t.failedAt > RETRY_MS) { tiles.delete(t.key); retry = true; }
    }
    if (retry) requestDraw();
  }

  const fmtRes = (m) => (m >= 1 ? `${fmtNumber(m, 1)} m` : `${fmtNumber(m * 100, 0)} cm`);

  function updateStats(li) {
    const parts = [li === 0 ? `Volle Auflösung ${fmtRes(levels[0].resX)}` : `Übersicht ${fmtRes(levels[li].resX)}`];
    if (requests) parts.push(`lade ${requests} Kachel${requests === 1 ? "" : "n"} …`);
    const failed = [...tiles.values()].filter((t) => t.state === "error").length;
    if (failed) parts.push(`⚠ ${failed} Kachel${failed === 1 ? "" : "n"} nicht ladbar, neuer Versuch folgt`);
    parts.push(basemap.attribution);
    const stats = $("stats");
    stats.textContent = parts.join(" · ");
    stats.title = failed ? `Letzter Fehler: ${lastError}` : "";
  }

  // ── Werte unter dem Mauszeiger ────────────────────────────────────────────
  const isLv95 = cog.epsg === 2056;
  const [lx, ly] = isLv95 ? ["E", "N"] : ["X", "Y"];

  /** Rohwerte am Kartenpunkt aus der feinsten geladenen Stufe. */
  function valueAt(x, y) {
    for (let li = 0; li <= coarsest; li++) {
      const L = levels[li];
      const px = Math.floor((x - cog.originX) / L.resX);
      const py = Math.floor((cog.originY - y) / L.resY);
      if (px < 0 || py < 0 || px >= L.width || py >= L.height) return null;
      const tile = tiles.get(tileKey(li, Math.floor(px / L.tileWidth), Math.floor(py / L.tileHeight)));
      if (tile?.state !== "ready") continue;
      const src = (py % L.tileHeight) * L.tileWidth + (px % L.tileWidth);
      const p = src * cog.samples;
      if (!isValid(tile, src, p)) return { li, values: null };
      return { li, px, py, values: Array.from(tile.samples.subarray(p, p + cog.samples)) };
    }
    return null;
  }

  function mapPoint(clientX, clientY) {
    const rect = canvas.getBoundingClientRect();
    return [view.cx + (clientX - rect.left - rect.width / 2) * view.res,
            view.cy - (clientY - rect.top - rect.height / 2) * view.res];
  }

  // Sehr grosse Beträge (z.B. −3.4e38 in DSM-Übersichten) in Exponentialschreibweise
  const fmtValue = (v, digits) => (Math.abs(v) >= EXPONENT_FROM ? v.toExponential(4) : fmtNumber(v, digits));

  function formatHeight(value) {
    const flag = Math.abs(value) > IMPLAUSIBLE_ABS ? " (unplausibel)" : "";
    return `${diverging ? "Δ" : "H"} ${fmtValue(value, 2)} m${flag}`;
  }

  /** Bandwerte als Liste in Dateireihenfolge (NRGB: Nir, Red, Green, Blue;
   *  RGBN: Red, Green, Blue, Nir), steht oberhalb der Koordinaten. Werte als
   *  rohe Ganzzahlen ohne Tausendertrennung (8/16 bit, nie Gleitkomma). Inhalt
   *  nur aus festen Namen und Zahlen, daher als HTML unkritisch. */
  function bandList(values, level) {
    const rows = values.map((val, b) =>
      `<span>${ROLE_LABELS[cog.roles[b]] ?? `Band ${b + 1}`}:</span><span class="v">${val}</span>`);
    if (level) rows.push(`<span class="lvl">${level}</span>`);
    return `<div class="bands">${rows.join("")}</div>`;
  }

  let hoverTimer = 0;
  function showCoords(clientX, clientY) {
    const [x, y] = mapPoint(clientX, clientY);
    const v = valueAt(x, y);
    const level = v?.li > 0 ? `Übersicht ${fmtRes(levels[v.li].resX)}` : "";
    let line = `${lx} ${fmtNumber(x, 2)}   ${ly} ${fmtNumber(y, 2)}`;
    let list = "";
    if (v?.values && kind === "value") {
      // DSM: Höhe wie bisher in der Koordinatenzeile
      line += `   ${formatHeight(v.values[0])}${level ? `  (${level})` : ""}`;
    } else if (v?.values) {
      list = bandList(v.values, level);
    } else if (v) {
      line += "   keine Daten";
    }
    $("coords").innerHTML = `${list}<div>${line}</div>`;
  }

  // ── Navigation: ziehen = verschieben, Mausrad = zoomen ────────────────────
  let drag = null;
  canvas.addEventListener("pointerdown", (e) => {
    if (e.button > 2) return;
    e.preventDefault();
    try { canvas.setPointerCapture(e.pointerId); } catch { /* ungültige Pointer-ID */ }
    drag = { id: e.pointerId, x: e.clientX, y: e.clientY };
    canvas.style.cursor = "grabbing";
  });
  canvas.addEventListener("pointermove", (e) => {
    if (drag && e.pointerId === drag.id) {
      view.cx -= (e.clientX - drag.x) * view.res;
      view.cy += (e.clientY - drag.y) * view.res;
      drag.x = e.clientX;
      drag.y = e.clientY;
      requestDraw();
    }
    clearTimeout(hoverTimer);
    hoverTimer = setTimeout(() => showCoords(e.clientX, e.clientY), 30);
  });
  const endDrag = (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    drag = null;
    canvas.style.cursor = "";
  };
  canvas.addEventListener("pointerup", endDrag);
  canvas.addEventListener("pointercancel", endDrag);
  canvas.addEventListener("pointerleave", () => { $("coords").textContent = ""; });
  canvas.addEventListener("contextmenu", (e) => e.preventDefault());
  canvas.addEventListener("mousedown", (e) => { if (e.button === 1) e.preventDefault(); });

  function zoomAt(clientX, clientY, factor) {
    const [x, y] = mapPoint(clientX, clientY);
    const res = Math.min(maxRes, Math.max(minRes, view.res * factor));
    view.cx = x - (x - view.cx) * (res / view.res);
    view.cy = y - (y - view.cy) * (res / view.res);
    view.res = res;
    requestDraw();
    showCoords(clientX, clientY);
  }
  canvas.addEventListener("wheel", (e) => {
    e.preventDefault();
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 400 : 1;
    const delta = Math.max(-400, Math.min(400, e.deltaY * unit));
    if (delta) zoomAt(e.clientX, e.clientY, Math.exp(delta * 0.002));
  }, { passive: false });
  canvas.addEventListener("dblclick", (e) => zoomAt(e.clientX, e.clientY, 0.5));

  // ── Bedienelemente ────────────────────────────────────────────────────────
  const home = $("home");
  home.textContent = cog.samples === 4 ? "⌂ Zoom to COG" : "⌂ Zoom to Asset";
  home.addEventListener("click", () => { Object.assign(view, fitView()); requestDraw(); });

  const modeButtons = { rgb: $("modeRgb"), nrg: $("modeNrg") };
  function setMode(m) {
    if (!MODES[m]) return;
    mode = m;
    for (const [k, btn] of Object.entries(modeButtons)) btn.classList.toggle("active", k === m);
    paintVersion++;
    requestDraw();
  }
  if (canToggle) {
    // 8-bit RGBN: Echtfarben oder Falschfarben-Infrarot
    $("modeRow").hidden = false;
    modeButtons.rgb.addEventListener("click", () => setMode("rgb"));
    modeButtons.nrg.addEventListener("click", () => setMode("nrg"));
    modeButtons.nrg.title = "Falschfarben-Infrarot: NIR → Rot, Rot → Grün, Grün → Blau";
    setMode("rgb");
  } else if (mode === "nrg") {
    // 16-bit NRGB: immer Falschfarben-Infrarot, ohne Umschalter
    $("modeRow").hidden = false;
    $("modeToggle").hidden = true;
    $("modeFixed").hidden = false;
    $("modeFixed").textContent = "NRG (Falschfarben)";
    $("modeFixed").title = "Falschfarben-Infrarot: NIR → Rot, Rot → Grün, Grün → Blau";
  }

  if (diverging) {
    // Differenzmodell: kleine Änderungen ein-/ausblenden (Werte bleiben abfragbar)
    $("diffRow").hidden = false;
    $("diffLabel").textContent = `|Δ| ≤ ${fmtNumber(DIFF_HIDE_ABS, 0)} m ausblenden`;
    const box = $("hideSmall");
    box.checked = hideSmall;
    box.addEventListener("change", () => {
      hideSmall = box.checked;
      paintVersion++;
      if (ranges) updateLegend();   // vor dem Laden der Übersicht noch keine Legende
      requestDraw();
    });
  }

  const crs = cog.epsg ? `EPSG:${cog.epsg}${cog.crsName ? ` · ${cog.crsName}` : ""}`
    : "Koordinatensystem: in der Datei nicht angegeben";
  const bands = kind === "value" ? "Gleitkomma 32 bit"
    : `${cog.samples} ${cog.samples === 1 ? "Band" : "Bänder"}${cog.samples > 1
      ? ` (${cog.roles.map((r, b) => ROLE_NAMES[r] ?? `B${b + 1}`).join(" ")})` : ""} · ${cog.bits} bit`;
  $("meta").textContent = [
    `${fmtNumber(cog.width)} × ${fmtNumber(cog.height)} px · ${fmtRes(cog.pixelSizeX)}`,
    `${bands} · ${COMPRESSION_NAMES[cog.compression] ?? cog.compression}`,
    crs,
  ].join("\n");

  function updateLegend() {
    if (kind !== "value") return;
    let html;
    if (diverging) {
      // Klassentabelle: Spalten Δ < 0 | Δ > 0 | Betrag
      const sw = (c, outline) => `<i style="background:rgb(${c.join(",")})${
        outline ? "; outline:1px solid var(--fg-dim)" : ""}"></i>`;
      const rows = DIFF_BREAKS.map((b, k) => `${sw(DIFF_NEG[k])}${sw(DIFF_POS[k])}<span>${
        k < DIFF_BREAKS.length - 1 ? `${b} – ${DIFF_BREAKS[k + 1]}` : `&gt; ${b}`} m</span>`);
      const small = hideSmall
        ? `<span></span><span></span><span>≤ ${DIFF_HIDE_ABS} m transparent</span>`
        : `${sw(DIFF_NEUTRAL, true)}${sw(DIFF_NEUTRAL, true)}<span>≤ ${DIFF_HIDE_ABS} m</span>`;
      const signed = (v) => `${v > 0 ? "+" : ""}${fmtValue(v, 2)}`;
      html = `<div class="classes"><span class="hd">−</span><span class="hd">+</span><span class="hd">|Δ|</span>
        ${small}${rows.join("")}</div>`;
      if (extent) html += `<div class="note">Daten: ${signed(extent[0])} … ${signed(extent[1])} m (Übersicht)</div>`;
    } else {
      const [lo, hi] = ranges[0];
      html = `<div class="bar" style="background:${GRADIENT_CSS}"></div>
        <div class="ticks"><span>${fmtValue(lo, 0)} m</span><span>${fmtValue(hi, 0)} m</span></div>`;
    }
    if (implausible.count) {
      const [r, g, b] = IMPLAUSIBLE_RGB;
      html += `<div class="cls"><i style="background:rgb(${r},${g},${b}); outline:1px solid var(--fg-dim)"></i>unplausible Werte
        (Betrag &gt; 1 Mio. m)</div>
        <div class="note">${fmtNumber(implausible.count)} Pixel in der kleinsten Übersicht, Werte
        ${fmtValue(implausible.min, 0)} … ${fmtValue(implausible.max, 0)} m – NoData beim Rechnen
        der Übersichten mitgerechnet? In Originalauflösung prüfen.</div>`;
    }
    $("legend").innerHTML = html;
  }

  // ── Start: kleinste Übersicht vollständig laden → Wertebereiche → Ansicht ─
  requestDraw();   // Hintergrundkarte schon während des Ladens
  showMessage("Lade Übersicht …");
  const L = levels[coarsest];
  const firstTiles = [];
  for (let ty = 0; ty < L.tilesY; ty++) for (let tx = 0; tx < L.tilesX; tx++) firstTiles.push(requestTile(coarsest, tx, ty));
  await Promise.all(firstTiles);
  if (![...tiles.values()].some((t) => t.li === coarsest && t.state === "ready")) {
    throw new Error(lastError || "Die Übersicht der GeoTIFF enthält keine Daten");
  }
  hideMessage();
  buildColors();
  updateLegend();
  requestDraw();

  // Für Fehlersuche in den DevTools (F12): window.viewer
  window.viewer = {
    cog, view, tiles, valueAt, setMode, requestDraw, basemap,
    get mode() { return mode; },
    get kind() { return kind; },
    get busy() { return requests > 0 || basemap.loading > 0; },
    ranges: () => ranges,
  };
}

main().catch((err) => {
  console.error(err);
  showMessage(`Raster konnte nicht geladen werden:\n${err.message}`, { error: true });
});
