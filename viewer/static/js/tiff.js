// tiff.js – Header einer Cloud-Optimized GeoTIFF lesen (TIFF und BigTIFF):
// Auflösungsstufen (Bild + Übersichten), interne Masken, Kachelindex,
// Georeferenz, Koordinatensystem und Bandzuordnung.
//
// Quellen: TIFF 6.0 (Adobe 1992), BigTIFF-Format (Aware Systems), OGC GeoTIFF
// 1.1 (19-008r4), GDAL COG-Treiber (Masken als eigene IFDs, NewSubfileType 4).
// Gelesen wird nur der Header; die Kachelindizes einer Stufe erst, wenn die
// Stufe gebraucht wird (bei 110 000 × 60 000 px sind das 25 000 Kacheln).

import { fetchRange } from "./common.js";

const HEADER_PROBE = 65536;   // GDAL-COGs legen alle IFDs an den Dateianfang

const T = {
  NewSubfileType: 254, ImageWidth: 256, ImageLength: 257, BitsPerSample: 258,
  Compression: 259, Photometric: 262, SamplesPerPixel: 277, PlanarConfig: 284,
  Predictor: 317, TileWidth: 322, TileLength: 323, TileOffsets: 324,
  TileByteCounts: 325, ExtraSamples: 338, SampleFormat: 339, JpegTables: 347,
  ModelPixelScale: 33550, ModelTiepoint: 33922, ModelTransformation: 34264,
  GeoKeyDirectory: 34735, GeoDoubleParams: 34736, GeoAsciiParams: 34737,
  GdalMetadata: 42112, GdalNodata: 42113,
};

// Feldtyp → Bytes je Wert (TIFF 6.0 Abschnitt 2, BigTIFF: 16–18)
const TYPE_SIZE = { 1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 16: 8, 17: 8, 18: 8 };

export const COMPRESSION_NAMES = { 1: "unkomprimiert", 5: "LZW", 7: "JPEG", 8: "Deflate", 32946: "Deflate", 50000: "ZSTD" };
export const SUPPORTED_COMPRESSIONS = [1, 5, 7, 8, 32946];

/** Byte-Quelle: Header-Puffer, bei Bedarf weitere Range-Requests. */
class Source {
  constructor(url, buffer, littleEndian) {
    this.url = url;
    this.buffer = buffer;
    this.le = littleEndian;
  }

  async view(offset, length) {
    if (offset + length <= this.buffer.byteLength) return new DataView(this.buffer, offset, length);
    return new DataView(await fetchRange(this.url, offset, offset + length));
  }
}

function readValues(dv, type, count, le) {
  const size = TYPE_SIZE[type];
  const out = new Array(count);
  for (let i = 0; i < count; i++) {
    const p = i * size;
    switch (type) {
      case 1: case 6: case 7: case 2: out[i] = dv.getUint8(p); break;
      case 3: out[i] = dv.getUint16(p, le); break;
      case 8: out[i] = dv.getInt16(p, le); break;
      case 4: out[i] = dv.getUint32(p, le); break;
      case 9: out[i] = dv.getInt32(p, le); break;
      case 11: out[i] = dv.getFloat32(p, le); break;
      case 12: out[i] = dv.getFloat64(p, le); break;
      case 16: case 18: out[i] = Number(dv.getBigUint64(p, le)); break;
      case 17: out[i] = Number(dv.getBigInt64(p, le)); break;
      case 5: out[i] = dv.getUint32(p, le) / dv.getUint32(p + 4, le); break;
      case 10: out[i] = dv.getInt32(p, le) / dv.getInt32(p + 4, le); break;
      default: throw new Error(`TIFF-Feldtyp ${type} nicht unterstützt`);
    }
  }
  return out;
}

/** Ein IFD: Tag-Einträge, Werte werden erst beim Zugriff gelesen. */
class Ifd {
  constructor(source, entries) {
    this.source = source;
    this.entries = entries;   // tag → { type, count, inline: DataView | null, offset }
  }

  has(tag) {
    return this.entries.has(tag);
  }

  async values(tag) {
    const e = this.entries.get(tag);
    if (!e) return null;
    const dv = e.inline ?? await this.source.view(e.offset, e.count * TYPE_SIZE[e.type]);
    if (e.type === 2) {
      const bytes = new Uint8Array(dv.buffer, dv.byteOffset, e.count);
      return new TextDecoder("latin1").decode(bytes).replace(/\0+$/, "");
    }
    return readValues(dv, e.type, e.count, this.source.le);
  }

  async value(tag, fallback = null) {
    const v = await this.values(tag);
    return v == null ? fallback : v[0];
  }
}

async function readIfds(source, firstOffset, bigTiff) {
  const ifds = [];
  const seen = new Set();
  let offset = firstOffset;
  while (offset && !seen.has(offset) && ifds.length < 200) {
    seen.add(offset);
    const countSize = bigTiff ? 8 : 2;
    const entrySize = bigTiff ? 20 : 12;
    const head = await source.view(offset, countSize);
    const n = bigTiff ? Number(head.getBigUint64(0, source.le)) : head.getUint16(0, source.le);
    const dv = await source.view(offset + countSize, n * entrySize + (bigTiff ? 8 : 4));
    const entries = new Map();
    for (let i = 0; i < n; i++) {
      const p = i * entrySize;
      const tag = dv.getUint16(p, source.le);
      const type = dv.getUint16(p + 2, source.le);
      if (!TYPE_SIZE[type]) continue;
      const count = bigTiff ? Number(dv.getBigUint64(p + 4, source.le)) : dv.getUint32(p + 4, source.le);
      const valuePos = p + (bigTiff ? 12 : 8);
      const inlineSize = bigTiff ? 8 : 4;
      const fits = count * TYPE_SIZE[type] <= inlineSize;
      entries.set(tag, {
        type, count,
        inline: fits ? new DataView(dv.buffer, dv.byteOffset + valuePos, inlineSize) : null,
        offset: fits ? 0 : (bigTiff ? Number(dv.getBigUint64(valuePos, source.le)) : dv.getUint32(valuePos, source.le)),
      });
    }
    ifds.push(new Ifd(source, entries));
    const nextPos = n * entrySize;
    offset = bigTiff ? Number(dv.getBigUint64(nextPos, source.le)) : dv.getUint32(nextPos, source.le);
  }
  return ifds;
}

/** GeoKey-Verzeichnis (GeoTIFF 1.1, Abschnitt 7.1) → Map keyId → Wert. */
async function readGeoKeys(ifd) {
  const dir = await ifd.values(T.GeoKeyDirectory);
  const keys = new Map();
  if (!dir) return keys;
  const ascii = (await ifd.values(T.GeoAsciiParams)) ?? "";
  const doubles = (await ifd.values(T.GeoDoubleParams)) ?? [];
  for (let i = 4; i + 3 < dir.length && (i - 4) / 4 < dir[3]; i += 4) {
    const [id, location, count, valueOffset] = dir.slice(i, i + 4);
    if (location === 0) keys.set(id, valueOffset);
    else if (location === T.GeoAsciiParams) keys.set(id, ascii.slice(valueOffset, valueOffset + count).replace(/\|$/, ""));
    else if (location === T.GeoDoubleParams) keys.set(id, doubles[valueOffset]);
  }
  return keys;
}

const ROLE_BY_COLORINTERP = { red: "R", green: "G", blue: "B", alpha: "A", gray: "Gray" };

/**
 * Bandrollen (R, G, B, N = Nahes Infrarot, A = Alpha) in Dateireihenfolge.
 * 1. GDAL-Metadaten (COLORINTERP je Band), 2. Photometric RGB für die ersten
 * drei Bänder, 3. ExtraSamples 1/2 = Alpha, 4. ein verbleibendes Band neben
 * R, G und B gilt als NIR, 5. Ersatz: Bandfolge aus dem Dateinamen.
 */
function bandRoles({ samples, photometric, extraSamples, gdalMetadata, nameHint }) {
  const roles = new Array(samples).fill(null);
  const re = /<Item name="COLORINTERP" sample="(\d+)"[^>]*>([^<]*)<\/Item>/g;
  for (const m of (gdalMetadata ?? "").matchAll(re)) {
    const i = Number(m[1]);
    if (i < samples) roles[i] = ROLE_BY_COLORINTERP[m[2].trim().toLowerCase()] ?? null;
  }
  const rgbLike = photometric === 2 || photometric === 6;   // RGB oder YCbCr (JPEG → RGB)
  if (rgbLike && samples === 3 && /(^|[-_])nrg([-_.]|$)/i.test(nameHint ?? "")) {
    return ["N", "R", "G"];   // Falschfarben-Komposit, als RGB gespeichert (z.B. qdop-nrg)
  }
  if (rgbLike && samples >= 3 && roles.slice(0, 3).every((r) => r === null)) {
    roles[0] = "R"; roles[1] = "G"; roles[2] = "B";
  }
  const base = rgbLike ? 3 : 1;
  (extraSamples ?? []).forEach((v, k) => {
    if ((v === 1 || v === 2) && roles[base + k] === null) roles[base + k] = "A";
  });
  const hasRgb = ["R", "G", "B"].every((r) => roles.includes(r));
  const free = roles.map((r, i) => (r === null ? i : -1)).filter((i) => i >= 0);
  if (hasRgb && free.length === 1) roles[free[0]] = "N";
  if (!hasRgb && samples === 4 && nameHint) {
    const order = /nrgb/i.test(nameHint) ? "NRGB" : /rgbn/i.test(nameHint) ? "RGBN" : null;
    if (order) return [...order];
  }
  if (samples === 1 && roles[0] === null) roles[0] = "Gray";
  return roles;
}

/**
 * Öffnet eine COG: liest Header und IFDs, ordnet Bild- und Maskenstufen zu.
 * nameHint: Dateiname, nur als Ersatz für die Bandfolge (nrgb/rgbn).
 */
export async function openCog(url, nameHint = "") {
  const buffer = await fetchRange(url, 0, HEADER_PROBE);
  const head = new DataView(buffer);
  const order = String.fromCharCode(head.getUint8(0), head.getUint8(1));
  if (order !== "II" && order !== "MM") throw new Error("Keine TIFF-Datei (Byte-Reihenfolge fehlt)");
  const le = order === "II";
  const magic = head.getUint16(2, le);
  if (magic !== 42 && magic !== 43) throw new Error(`Keine TIFF-Datei (Kennung ${magic})`);
  const bigTiff = magic === 43;
  const first = bigTiff ? Number(head.getBigUint64(8, le)) : head.getUint32(4, le);
  const source = new Source(url, buffer, le);
  const ifds = await readIfds(source, first, bigTiff);
  if (!ifds.length) throw new Error("TIFF ohne Bilddaten (kein IFD)");

  const info = async (ifd) => ({
    ifd,
    subfile: await ifd.value(T.NewSubfileType, 0),
    width: await ifd.value(T.ImageWidth),
    height: await ifd.value(T.ImageLength),
    tileWidth: await ifd.value(T.TileWidth),
    tileHeight: await ifd.value(T.TileLength),
  });
  const all = await Promise.all(ifds.map(info));
  const main = ifds[0];
  if (!all[0].tileWidth) throw new Error("GeoTIFF ist nicht gekachelt – keine Cloud-Optimized GeoTIFF");

  const samples = await main.value(T.SamplesPerPixel, 1);
  const bitsList = (await main.values(T.BitsPerSample)) ?? [1];
  const bits = bitsList[0];
  const compression = await main.value(T.Compression, 1);
  const photometric = await main.value(T.Photometric, 1);
  const header = {
    url, bigTiff, littleEndian: le, samples, bits,
    sampleFormat: await main.value(T.SampleFormat, 1),
    compression,
    predictor: await main.value(T.Predictor, 1),
    planar: await main.value(T.PlanarConfig, 1),
    photometric,
    extraSamples: await main.values(T.ExtraSamples),
    width: all[0].width, height: all[0].height,
    tileWidth: all[0].tileWidth, tileHeight: all[0].tileHeight,
  };
  header.float = header.sampleFormat === 3;
  if (bitsList.some((b) => b !== bits)) throw new Error("Bänder mit unterschiedlicher Bittiefe werden nicht unterstützt");
  if (header.float ? bits !== 32 : (header.sampleFormat !== 1 || (bits !== 8 && bits !== 16))) {
    throw new Error(`${bits}-bit-${header.float ? "Gleitkomma" : "Ganzzahl"}-Werte werden nicht unterstützt `
      + "(nur 8/16 bit vorzeichenlos oder 32 bit Gleitkomma)");
  }
  if (header.planar !== 1) throw new Error("Nur pixelweise verschachtelte Bänder (PlanarConfiguration 1)");
  if (!SUPPORTED_COMPRESSIONS.includes(compression)) {
    throw new Error(`Kompression ${COMPRESSION_NAMES[compression] ?? compression} wird nicht unterstützt`);
  }
  if (compression === 7 && (bits !== 8 || ![1, 3].includes(samples))) {
    throw new Error("JPEG wird nur für 8 bit mit 1 oder 3 Bändern unterstützt");
  }
  if (photometric === 6 && compression !== 7) throw new Error("YCbCr wird nur JPEG-komprimiert unterstützt");
  // Prädiktor 2 (horizontal) gilt für Ganzzahlen, 3 (Gleitkomma) für Float
  const pred = header.predictor;
  if (!(pred === 1 || (pred === 2 && !header.float) || (pred === 3 && header.float))) {
    throw new Error(`Prädiktor ${pred} wird für diesen Datentyp nicht unterstützt`);
  }
  // JPEG: gemeinsame Quantisierungs-/Huffman-Tabellen aller Kacheln
  const tables = compression === 7 ? await main.values(T.JpegTables) : null;
  header.jpegTables = tables ? Uint8Array.from(tables) : null;

  // Georeferenz: Pixelgrösse + Verknüpfungspunkt (oder Transformationsmatrix)
  const scale = await main.values(T.ModelPixelScale);
  const tie = await main.values(T.ModelTiepoint);
  const matrix = await main.values(T.ModelTransformation);
  let sx, sy, ox, oy;
  if (scale && tie) {
    [sx, sy] = scale;
    ox = tie[3] - tie[0] * sx;
    oy = tie[4] + tie[1] * sy;
  } else if (matrix) {
    if (matrix[1] !== 0 || matrix[4] !== 0) throw new Error("Gedrehte Georeferenzierung wird nicht unterstützt");
    [sx, , , ox] = matrix;
    sy = -matrix[5];
    oy = matrix[7];
  } else {
    throw new Error("Keine Georeferenzierung (ModelPixelScale/ModelTiepoint fehlen)");
  }
  const geoKeys = await readGeoKeys(main);
  if (geoKeys.get(1025) === 2) {   // GTRasterTypeGeoKey = PixelIsPoint → Pixelmitte
    ox -= sx / 2;
    oy += sy / 2;
  }
  const epsg = geoKeys.get(3072) ?? geoKeys.get(2048) ?? null;   // Projected-/GeographicType
  const crsName = geoKeys.get(1026) ?? geoKeys.get(3073) ?? "";

  // Auflösungsstufen: Bild-IFDs (ohne Masken-Bit), fein → grob, je mit Maske gleicher Grösse
  const masks = all.filter((x) => x.subfile & 4);
  const images = all.filter((x) => !(x.subfile & 4) && x.tileWidth);
  images.sort((a, b) => b.width - a.width);
  const levels = images.map((img) => {
    const mask = masks.find((m) => m.width === img.width && m.height === img.height && m.tileWidth === img.tileWidth);
    const factor = header.width / img.width;
    return {
      ifd: img.ifd, maskIfd: mask?.ifd ?? null,
      width: img.width, height: img.height,
      tileWidth: img.tileWidth, tileHeight: img.tileHeight,
      tilesX: Math.ceil(img.width / img.tileWidth),
      tilesY: Math.ceil(img.height / img.tileHeight),
      resX: sx * factor, resY: sy * (header.height / img.height),
      index: null,   // Kachelindex, wird bei Bedarf geladen (loadTileIndex)
    };
  });

  for (const level of levels) {
    level.maskCompression = level.maskIfd ? await level.maskIfd.value(T.Compression, 1) : null;
  }

  const gdalMetadata = await main.values(T.GdalMetadata);
  const nodataText = await main.values(T.GdalNodata);
  const nodata = nodataText != null && nodataText.trim() !== "" ? Number(nodataText) : null;
  return {
    ...header,
    levels,
    originX: ox, originY: oy, pixelSizeX: sx, pixelSizeY: sy,
    bbox: [ox, oy - header.height * sy, ox + header.width * sx, oy],
    epsg, crsName,
    roles: bandRoles({ samples, photometric, extraSamples: header.extraSamples, gdalMetadata, nameHint }),
    nodata: Number.isFinite(nodata) ? nodata : null,
    hasMask: levels.some((l) => l.maskIfd),
  };
}

async function tileArrays(ifd) {
  const [offsets, counts] = await Promise.all([ifd.values(T.TileOffsets), ifd.values(T.TileByteCounts)]);
  if (!offsets || !counts) throw new Error("Kachelindex fehlt (TileOffsets/TileByteCounts)");
  return { offsets, counts };
}

/** Kachelindex (Offsets/Grössen) einer Stufe laden; nur einmal je Stufe. */
export function loadTileIndex(level) {
  level.index ??= (async () => ({
    image: await tileArrays(level.ifd),
    mask: level.maskIfd ? await tileArrays(level.maskIfd) : null,
  }))().catch((err) => {
    level.index = null;   // beim nächsten Bedarf erneut versuchen
    throw err;
  });
  return level.index;
}
