// cog-worker.js – Web Worker: lädt eine COG-Kachel (und ihre Maskenkachel)
// per Range-Request und dekomprimiert sie. Läuft ausserhalb des UI-Threads.
//
// Unterstützt: unkomprimiert, LZW (TIFF 6.0, Abschnitt 13), Deflate (zlib,
// über den eingebauten DecompressionStream des Browsers), JPEG (TIFF
// Technical Note 2, über den eingebauten JPEG-Decoder), Prädiktor 2
// (horizontale Differenzen, TIFF 6.0 Abschnitt 14) und 3 (Gleitkomma,
// Adobe Technical Note 3), 8/16 bit sowie 32-bit-Gleitkomma, 1-bit-Masken.

self.onmessage = async (event) => {
  const job = event.data;
  try {
    const { image, mask } = await fetchTile(job);
    const samples = await decodeImage(image, job);
    const valid = mask ? await decodeMask(mask, job) : null;
    const transfer = [samples.buffer];
    if (valid) transfer.push(valid.buffer);
    self.postMessage({ id: job.id, samples, mask: valid }, transfer);
  } catch (err) {
    self.postMessage({ id: job.id, error: String(err?.message ?? err) });
  }
};

// Range-Request ohne Browser-Cache, mit Wiederholung bei Netzwerkfehler/5xx
// (wie fetchRange in common.js; klassischer Worker, daher hier eigenständig)
async function fetchBytes(url, begin, end) {
  for (let attempt = 0; ; attempt++) {
    try {
      const res = await fetch(url, { headers: { Range: `bytes=${begin}-${end - 1}` }, cache: "no-store" });
      if (res.status >= 500 && attempt < 2) throw new TypeError(`HTTP ${res.status}`);
      if (res.status !== 206) throw new Error(`HTTP ${res.status} beim Laden einer Kachel`);
      const buf = new Uint8Array(await res.arrayBuffer());
      if (buf.byteLength !== end - begin) throw new Error("Kachel unvollständig geladen");
      return buf;
    } catch (err) {
      if (!(err instanceof TypeError) || attempt >= 2) throw err;
      await new Promise((r) => setTimeout(r, 300 * 3 ** attempt));
    }
  }
}

// GDAL-COGs legen die Maskenkachel direkt hinter die Bildkachel
// (MASK_INTERLEAVED_WITH_IMAGERY, nur 4-Byte-Trailer/Leader dazwischen):
// dann beide mit einem einzigen Request holen.
async function fetchTile(job) {
  const imgEnd = job.imageOffset + job.imageSize;
  if (job.maskSize > 0) {
    const gap = job.maskOffset - imgEnd;
    if (gap >= 0 && gap <= 64) {
      const all = await fetchBytes(job.url, job.imageOffset, job.maskOffset + job.maskSize);
      const m = job.maskOffset - job.imageOffset;
      return { image: all.subarray(0, job.imageSize), mask: all.subarray(m, m + job.maskSize) };
    }
    const [image, mask] = await Promise.all([
      fetchBytes(job.url, job.imageOffset, imgEnd),
      fetchBytes(job.url, job.maskOffset, job.maskOffset + job.maskSize),
    ]);
    return { image, mask };
  }
  return { image: await fetchBytes(job.url, job.imageOffset, imgEnd), mask: null };
}

async function decompress(bytes, compression, size) {
  let out;
  if (compression === 1) {
    out = bytes.slice();
  } else if (compression === 5) {
    out = lzwDecode(bytes, size);
  } else if (compression === 8 || compression === 32946) {
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("deflate"));
    out = new Uint8Array(await new Response(stream).arrayBuffer());
  } else {
    throw new Error(`Kompression ${compression} wird nicht unterstützt`);
  }
  if (out.byteLength === size) return out;
  const padded = new Uint8Array(size);   // kürzere Kachel: Rest bleibt 0
  padded.set(out.subarray(0, size));
  return padded;
}

async function decodeImage(bytes, job) {
  const { tileWidth: w, tileHeight: h, samples: spp, bits } = job;
  if (job.compression === 7) return decodeJpeg(bytes, job);
  const bytesPerSample = bits / 8;
  const raw = await decompress(bytes, job.compression, w * h * spp * bytesPerSample);
  if (job.predictor === 3) return floatPredictor(raw, w, h, spp, bytesPerSample);
  let data = raw;
  if (bits > 8) {
    if (!job.littleEndian) {
      for (let i = 0; i < raw.length; i += bytesPerSample) raw.subarray(i, i + bytesPerSample).reverse();
    }
    data = bits === 16 ? new Uint16Array(raw.buffer, raw.byteOffset, raw.byteLength / 2)
      : new Float32Array(raw.buffer, raw.byteOffset, raw.byteLength / 4);
  }
  if (job.predictor === 2) {
    // Horizontale Differenzen je Zeile und Band zurückrechnen; Typed Arrays
    // rechnen dabei modulo 2^8 bzw. 2^16, wie es der Prädiktor verlangt.
    const row = w * spp;
    for (let y = 0; y < h; y++) {
      const base = y * row;
      for (let i = spp; i < row; i++) data[base + i] += data[base + i - spp];
    }
  }
  return data;
}

/**
 * JPEG-Kachel über den eingebauten Decoder des Browsers. Bei gemeinsamen
 * Tabellen (Tag JPEGTables) werden Tabellen und Kachel zu einem gültigen
 * JPEG-Strom zusammengesetzt (Tabellen ohne EOI + Kachel ohne SOI). YCbCr
 * rechnet der Decoder selbst nach RGB um. Ohne Farbraum-Umrechnung, damit die
 * Werte denen der Datei entsprechen.
 */
async function decodeJpeg(bytes, job) {
  const { tileWidth: w, tileHeight: h, samples: spp } = job;
  let stream = bytes;
  const t = job.jpegTables;
  if (t && t.length > 4) {
    stream = new Uint8Array(t.length - 2 + bytes.length - 2);
    stream.set(t.subarray(0, t.length - 2));
    stream.set(bytes.subarray(2), t.length - 2);
  }
  const bitmap = await createImageBitmap(new Blob([stream], { type: "image/jpeg" }),
    { colorSpaceConversion: "none", premultiplyAlpha: "none" });
  const canvas = new OffscreenCanvas(w, h);
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  ctx.drawImage(bitmap, 0, 0);
  bitmap.close();
  const rgba = ctx.getImageData(0, 0, w, h).data;
  const out = new Uint8Array(w * h * spp);
  for (let i = 0, o = 0; i < w * h; i++, o += spp) {
    for (let c = 0; c < spp; c++) out[o + c] = rgba[i * 4 + c];
  }
  return out;
}

/**
 * Gleitkomma-Prädiktor (Adobe TIFF Technical Note 3, libtiff fpAcc): je
 * Zeile Byte-Differenzen zurückrechnen, dann die nach Byte-Ebenen (höchstes
 * Byte zuerst) abgelegten Werte wieder zu Gleitkommazahlen zusammensetzen.
 */
function floatPredictor(raw, w, h, spp, bytesPerSample) {
  if (bytesPerSample !== 4) throw new Error("Prädiktor 3 nur für 32-bit-Gleitkomma");
  const n = w * spp;
  const rowBytes = n * 4;
  const out = new Uint8Array(raw.length);
  for (let y = 0; y < h; y++) {
    const row = raw.subarray(y * rowBytes, (y + 1) * rowBytes);
    for (let i = spp; i < rowBytes; i++) row[i] += row[i - spp];
    const base = y * rowBytes;
    for (let k = 0; k < n; k++) {
      // Ebene 0 = höchstwertiges Byte; Ausgabe little-endian (wie Float32Array)
      out[base + k * 4] = row[3 * n + k];
      out[base + k * 4 + 1] = row[2 * n + k];
      out[base + k * 4 + 2] = row[n + k];
      out[base + k * 4 + 3] = row[k];
    }
  }
  return new Float32Array(out.buffer);
}

async function decodeMask(bytes, job) {
  const { tileWidth: w, tileHeight: h } = job;
  const rowBytes = (w + 7) >> 3;
  const packed = await decompress(bytes, job.maskCompression, rowBytes * h);
  const valid = new Uint8Array(w * h);
  for (let y = 0; y < h; y++) {
    const r = y * rowBytes;
    for (let x = 0; x < w; x++) valid[y * w + x] = (packed[r + (x >> 3)] >> (7 - (x & 7))) & 1;
  }
  return valid;
}

/**
 * TIFF-LZW: Codes MSB-first, 9–12 bit, ClearCode 256, EndOfInformation 257,
 * Codelänge wächst eine Stelle früher ("early change", wie libtiff).
 */
function lzwDecode(input, outSize) {
  const out = new Uint8Array(outSize);
  const prefix = new Int32Array(4096);
  const suffix = new Uint8Array(4096);
  const first = new Uint8Array(4096);
  const length = new Uint16Array(4096);
  for (let i = 0; i < 256; i++) {
    prefix[i] = -1; suffix[i] = i; first[i] = i; length[i] = 1;
  }
  const totalBits = input.length * 8;
  let bitPos = 0;
  let codeLen = 9;
  let next = 258;
  let old = -1;
  let op = 0;

  const write = (code) => {
    let c = code;
    let end = op + length[code];
    while (end > outSize) { c = prefix[c]; end--; }   // Überlänge abschneiden
    for (let k = end - 1; k >= op; k--) { out[k] = suffix[c]; c = prefix[c]; }
    op = end;
  };

  while (bitPos + codeLen <= totalBits && op < outSize) {
    const p = bitPos >>> 3;
    const chunk = (input[p] << 16) | ((input[p + 1] ?? 0) << 8) | (input[p + 2] ?? 0);
    const code = (chunk >>> (24 - (bitPos & 7) - codeLen)) & ((1 << codeLen) - 1);
    bitPos += codeLen;

    if (code === 257) break;
    if (code === 256) {
      codeLen = 9; next = 258; old = -1;
      continue;
    }
    if (old === -1) {
      if (code > 255) throw new Error("LZW-Daten beschädigt (Startcode)");
      write(code);
      old = code;
      continue;
    }
    if (code < next) {
      write(code);
      if (next < 4096) {
        prefix[next] = old; suffix[next] = first[code]; first[next] = first[old];
        length[next] = length[old] + 1; next++;
      }
    } else if (code === next) {
      // Code noch nicht im Wörterbuch (Muster KwKwK): alter Eintrag + sein erstes Byte
      prefix[next] = old; suffix[next] = first[old]; first[next] = first[old];
      length[next] = length[old] + 1; next++;
      write(code);
    } else {
      throw new Error("LZW-Daten beschädigt (unbekannter Code)");
    }
    old = code;
    if (next + 1 >= (1 << codeLen) && codeLen < 12) codeLen++;
  }
  return out;
}
