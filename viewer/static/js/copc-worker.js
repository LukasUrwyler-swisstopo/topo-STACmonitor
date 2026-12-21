// copc-worker.js – Web Worker: lädt einen COPC-Datenblock (einen Oktree-
// Knoten) per Range-Request und dekomprimiert ihn mit laz-perf (WASM).
// Läuft ausserhalb des UI-Threads, damit Navigation flüssig bleibt.
//
// Klassischer Worker (kein Modul), weil der laz-perf-Worker-Build als
// importScripts-Skript vorliegt.

importScripts("../vendor/laz-perf.js");

const lazPerfReady = createLazPerf({
  locateFile: (file) => new URL(`../vendor/${file}`, self.location.href).href,
});

self.onmessage = async (event) => {
  const job = event.data;
  try {
    const compressed = await fetchChunk(job.url, job.chunkOffset, job.chunkSize);
    const lazPerf = await lazPerfReady;
    const result = decodeChunk(lazPerf, compressed, job);
    const transfer = [result.positions.buffer, result.intensity.buffer,
                      result.classification.buffer, result.classCounts.buffer];
    if (result.rgb) transfer.push(result.rgb.buffer);
    self.postMessage({ id: job.id, ...result }, transfer);
  } catch (err) {
    self.postMessage({ id: job.id, error: String(err?.message ?? err) });
  }
};

// Range-Request ohne Browser-Cache, mit Wiederholung bei Netzwerkfehler/5xx
// (wie fetchRange in common.js; klassischer Worker, daher hier eigenständig)
async function fetchChunk(url, offset, size) {
  for (let attempt = 0; ; attempt++) {
    try {
      const res = await fetch(url, { headers: { Range: `bytes=${offset}-${offset + size - 1}` }, cache: "no-store" });
      if (res.status >= 500 && attempt < 2) throw new TypeError(`HTTP ${res.status}`);
      if (res.status !== 206) throw new Error(`HTTP ${res.status} beim Laden eines Datenblocks`);
      const buf = await res.arrayBuffer();
      if (buf.byteLength !== size) {
        throw new Error(`Datenblock unvollständig (${buf.byteLength} von ${size} Bytes)`);
      }
      return new Uint8Array(buf);
    } catch (err) {
      if (!(err instanceof TypeError) || attempt >= 2) throw err;
      await new Promise((r) => setTimeout(r, 300 * 3 ** attempt));
    }
  }
}

// Byte-Offsets im LAS-1.4-Punktdatensatz der Formate 6–8 (ASPRS LAS 1.4 R15,
// Tabelle 7 ff.): X/Y/Z int32, Intensity uint16, Klassifikation uint8 (Offset
// 16), RGB uint16 ab Offset 30 (nur Format 7/8).
function decodeChunk(lazPerf, compressed, job) {
  const { pointCount: n, pointFormat, pointLength, scale, lasOffset, origin } = job;
  const hasRgb = pointFormat === 7 || pointFormat === 8;

  const positions = new Float32Array(n * 3);
  const intensity = new Uint16Array(n);
  const classification = new Uint8Array(n);
  const rgb = hasRgb ? new Uint16Array(n * 3) : null;
  const classCounts = new Uint32Array(256);
  let rgbMax = 0;
  let intensityMax = 0;

  // Verschiebung auf den lokalen Ursprung in Doppelpräzision, erst danach
  // Float32: LV95-Koordinaten (7 Vorkommastellen) wären in Float32 nur auf
  // ca. 0.25 m genau, relativ zum Ursprung im Millimeterbereich.
  const ox = lasOffset[0] - origin[0];
  const oy = lasOffset[1] - origin[1];
  const oz = lasOffset[2] - origin[2];
  const [sx, sy, sz] = scale;

  const dataPtr = lazPerf._malloc(compressed.byteLength);
  const pointPtr = lazPerf._malloc(pointLength);
  const decoder = new lazPerf.ChunkDecoder();
  try {
    lazPerf.HEAPU8.set(compressed, dataPtr);
    decoder.open(pointFormat, pointLength, dataPtr);
    let heap = new DataView(lazPerf.HEAPU8.buffer);
    for (let i = 0; i < n; i++) {
      decoder.getPoint(pointPtr);
      // Wächst der WASM-Speicher, wird der ArrayBuffer ersetzt
      if (heap.buffer !== lazPerf.HEAPU8.buffer) heap = new DataView(lazPerf.HEAPU8.buffer);
      const p = pointPtr;
      positions[3 * i] = heap.getInt32(p, true) * sx + ox;
      positions[3 * i + 1] = heap.getInt32(p + 4, true) * sy + oy;
      positions[3 * i + 2] = heap.getInt32(p + 8, true) * sz + oz;
      const it = heap.getUint16(p + 12, true);
      intensity[i] = it;
      if (it > intensityMax) intensityMax = it;
      const cls = heap.getUint8(p + 16);
      classification[i] = cls;
      classCounts[cls]++;
      if (hasRgb) {
        const r = heap.getUint16(p + 30, true);
        const g = heap.getUint16(p + 32, true);
        const b = heap.getUint16(p + 34, true);
        rgb[3 * i] = r;
        rgb[3 * i + 1] = g;
        rgb[3 * i + 2] = b;
        rgbMax = Math.max(rgbMax, r, g, b);
      }
    }
  } finally {
    decoder.delete();
    lazPerf._free(pointPtr);
    lazPerf._free(dataPtr);
  }
  return { positions, intensity, classification, rgb, classCounts, rgbMax, intensityMax };
}
