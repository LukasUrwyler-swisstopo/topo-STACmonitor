// copc.js – Lesen von LAS-1.4-Header, COPC-Info-VLR und Hierarchie-Seiten.
//
// Quellen: COPC 1.0 Specification (https://copc.io), ASPRS LAS 1.4 R15.
// Alle Zugriffe laufen über HTTP-Range-Requests – gelesen wird nur, was der
// Viewer gerade braucht, nie die ganze Datei.

import { fetchRange } from "./common.js";

const LAS_HEADER_PROBE = 65536;   // Header + VLRs passen praktisch immer hinein

function readString(buffer, offset, length) {
  const bytes = new Uint8Array(buffer, offset, length);
  const end = bytes.indexOf(0);
  return new TextDecoder("utf-8").decode(end >= 0 ? bytes.subarray(0, end) : bytes).trim();
}

/**
 * Öffnet eine COPC-Datei: LAS-Header, copc-info-VLR und (falls vorhanden)
 * das WKT des Koordinatensystems.
 */
export async function openCopc(url) {
  let buf = await fetchRange(url, 0, LAS_HEADER_PROBE);
  let dv = new DataView(buf);
  if (buf.byteLength < 375 || readString(buf, 0, 4) !== "LASF") {
    throw new Error("Keine LAS/LAZ-Datei (Signatur 'LASF' fehlt)");
  }
  const major = dv.getUint8(24);
  const minor = dv.getUint8(25);
  if (major !== 1 || minor < 4) {
    throw new Error(`LAS ${major}.${minor} – COPC setzt LAS 1.4 voraus`);
  }
  const headerSize = dv.getUint16(94, true);
  const offsetToPointData = dv.getUint32(96, true);
  if (offsetToPointData > buf.byteLength) {
    buf = await fetchRange(url, 0, offsetToPointData);
    dv = new DataView(buf);
  }
  const f64 = (o) => dv.getFloat64(o, true);
  const u64 = (o) => Number(dv.getBigUint64(o, true));

  const header = {
    // Bits 6/7 des Formatbytes markieren die LAZ-Kompression
    pointFormat: dv.getUint8(104) & 0x3f,
    pointLength: dv.getUint16(105, true),
    scale: [f64(131), f64(139), f64(147)],
    offset: [f64(155), f64(163), f64(171)],
    max: [f64(179), f64(195), f64(211)],
    min: [f64(187), f64(203), f64(219)],
    pointCount: u64(247),
  };
  if (header.pointFormat < 6 || header.pointFormat > 8) {
    throw new Error(`Punktformat ${header.pointFormat} – COPC erlaubt nur die Formate 6, 7 und 8`);
  }

  let info = null;
  let wkt = "";
  let pos = headerSize;
  const numVlrs = dv.getUint32(100, true);
  for (let i = 0; i < numVlrs && pos + 54 <= buf.byteLength; i++) {
    const userId = readString(buf, pos + 2, 16);
    const recordId = dv.getUint16(pos + 18, true);
    const length = dv.getUint16(pos + 20, true);
    const data = pos + 54;
    if (userId === "copc" && recordId === 1) {
      info = {
        center: [f64(data), f64(data + 8), f64(data + 16)],
        halfSize: f64(data + 24),
        spacing: f64(data + 32),
        rootHierOffset: u64(data + 40),
        rootHierSize: u64(data + 48),
      };
    } else if (userId === "LASF_Projection" && recordId === 2112) {
      wkt = readString(buf, data, Math.min(length, buf.byteLength - data));
    }
    pos = data + length;
  }
  if (!info) throw new Error("Keine COPC-Datei: copc-info-VLR fehlt");
  return { url, header, info, wkt };
}

/** Kurzbezeichnung des Koordinatensystems aus dem WKT (horizontal + Höhe). */
export function describeCrs(wkt) {
  if (!wkt) return "";
  const horiz = /(?:PROJCS|PROJCRS)\["([^"]+)"/.exec(wkt) ?? /(?:GEOGCS|GEOGCRS)\["([^"]+)"/.exec(wkt);
  const vert = /(?:VERT_CS|VERTCRS)\["([^"]+)"/.exec(wkt);
  return [horiz?.[1], vert?.[1]].filter(Boolean).join(" + ");
}

/**
 * Liest eine Hierarchie-Seite: Einträge zu 32 Byte (VoxelKey d/x/y/z,
 * Offset, Byte-Grösse, Punktanzahl). pointCount −1 verweist auf eine
 * weitere Hierarchie-Seite, 0 auf einen leeren Knoten mit Kindern.
 */
export async function loadHierarchyPage(url, offset, size) {
  const buf = await fetchRange(url, offset, offset + size);
  const dv = new DataView(buf);
  const entries = [];
  for (let p = 0; p + 32 <= buf.byteLength; p += 32) {
    entries.push({
      d: dv.getInt32(p, true),
      x: dv.getInt32(p + 4, true),
      y: dv.getInt32(p + 8, true),
      z: dv.getInt32(p + 12, true),
      offset: Number(dv.getBigUint64(p + 16, true)),
      byteSize: dv.getInt32(p + 24, true),
      pointCount: dv.getInt32(p + 28, true),
    });
  }
  return entries;
}
