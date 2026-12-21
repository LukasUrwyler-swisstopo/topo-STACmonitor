// common.js – Gemeinsame Bausteine der Browser-Viewer (Punktwolke, Raster):
// Range-Requests, Worker-Pool, GUI-Farbschema, Meldungen, Zahlenformat.

export const $ = (id) => document.getElementById(id);

export const fmtNumber = (v, digits = 0) =>
  v.toLocaleString("de-CH", { minimumFractionDigits: digits, maximumFractionDigits: digits });

export function showMessage(text, { error = false } = {}) {
  const el = $("message");
  el.textContent = text;
  el.classList.toggle("error", error);
  el.hidden = false;
}

export function hideMessage() {
  $("message").hidden = true;
}

// ── Farbskala für Höhen (Punktwolke "Höhe", DSM im Raster-Viewer) ─────────────
// Turbo-Farbverlauf (Mikhailov 2019, Google AI Blog), 15 Stützstellen
export const TURBO = [
  [48, 18, 59], [65, 69, 171], [70, 117, 237], [57, 162, 252], [27, 207, 212],
  [36, 236, 166], [97, 252, 108], [164, 252, 59], [209, 232, 52], [243, 198, 58],
  [254, 155, 45], [243, 99, 21], [217, 56, 6], [177, 25, 1], [122, 4, 3],
];

export const GRADIENT_CSS = `linear-gradient(to right, ${TURBO
  .map((c, i) => `rgb(${c.join(",")}) ${((i / (TURBO.length - 1)) * 100).toFixed(1)}%`)
  .join(", ")})`;

/** Turbo-Farbe für Index 0–255 als [r, g, b]. */
export function turboAt(i) {
  const t = (i / 255) * (TURBO.length - 1);
  const k = Math.min(Math.floor(t), TURBO.length - 2);
  const f = t - k;
  return TURBO[k].map((v, j) => Math.round(v + (TURBO[k + 1][j] - v) * f));
}

const RANGE_RETRIES = 2;   // Wiederholungen bei Netzwerkfehler oder HTTP 5xx

/** Liest die Bytes [begin, end) einer Datei per Range-Request. Ohne
 * Browser-Cache (siehe viewer/server.py) und mit kurzen Wiederholungen bei
 * vorübergehenden Netzwerkfehlern. */
export async function fetchRange(url, begin, end) {
  for (let attempt = 0; ; attempt++) {
    let res;
    try {
      res = await fetch(url, { headers: { Range: `bytes=${begin}-${end - 1}` }, cache: "no-store" });
      if (res.status >= 500 && attempt < RANGE_RETRIES) throw new TypeError(`HTTP ${res.status}`);
      if (!res.ok) {
        throw new Error(`HTTP ${res.status} beim Lesen der Bytes ${begin}–${end - 1}${await errorDetail(res)}`);
      }
      if (res.status !== 206) {
        // Ohne Range-Unterstützung käme die ganze (ggf. mehrere GB grosse) Datei
        res.body?.cancel();
        throw new Error("Der Server unterstützt keine HTTP-Range-Requests");
      }
      return await res.arrayBuffer();
    } catch (err) {
      // fetch() meldet Netzwerkfehler als TypeError; eigene Fehler nicht wiederholen
      if (!(err instanceof TypeError) || attempt >= RANGE_RETRIES) throw err;
      await new Promise((r) => setTimeout(r, 300 * 3 ** attempt));
    }
  }
}

/** Fehlerdetail aus der Fehlerseite des lokalen Viewer-Servers (http.server). */
async function errorDetail(res) {
  try {
    const m = /explanation:\s*\d+\s*-\s*([^<]*)/.exec(await res.text());
    return m ? ` – ${m[1].replace(/\.\s*$/, "")}` : "";
  } catch {
    return "";
  }
}

/** Verteilt Dekodier-Aufträge reihum auf mehrere Web Worker. */
export class WorkerPool {
  constructor(url, size) {
    this.pending = new Map();
    this.seq = 0;
    this.next = 0;
    this.workers = Array.from({ length: size }, () => {
      const worker = new Worker(url);
      worker.onmessage = (e) => this._settle(e.data.id, e.data);
      worker.onerror = (e) => {
        e.preventDefault();
        // Skript/WASM nicht ladbar: alle offenen Aufträge dieses Workers abbrechen
        for (const [id, job] of this.pending) {
          if (job.worker === worker) this._settle(id, { error: `Worker-Fehler: ${e.message || "unbekannt"}` });
        }
      };
      return worker;
    });
  }

  run(job) {
    const id = ++this.seq;
    const worker = this.workers[this.next++ % this.workers.length];
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject, worker });
      worker.postMessage({ ...job, id });
    });
  }

  _settle(id, data) {
    const job = this.pending.get(id);
    if (!job) return;
    this.pending.delete(id);
    if (data.error) job.reject(new Error(data.error));
    else job.resolve(data);
  }

  dispose() {
    this.workers.forEach((w) => w.terminate());
  }
}

// ── Farben der GUI (Dark/Hell) ───────────────────────────────────────────────
// Die GUI meldet ihre aktuelle Palette an den lokalen Viewer-Server
// (/api/theme). Der Viewer übernimmt sie und fragt laufend nach, damit ein
// Umschalten in der GUI auch bei offenem Viewer greift.
const THEME_VARS = {
  "--panel": "panel", "--input": "input", "--btn": "btn", "--btn-hover": "btn_hover",
  "--border": "sep", "--fg": "fg", "--fg-dim": "fg_dim", "--accent": "accent", "--err": "err",
};
const HEX_COLOR = /^#[0-9a-f]{6}$/i;
let appliedTheme = "";
let themeMode = "dark";
let onThemeMode = null;

function applyTheme(theme) {
  const key = JSON.stringify(theme);
  if (key === appliedTheme) return;
  appliedTheme = key;
  const root = document.documentElement;
  for (const [cssVar, name] of Object.entries(THEME_VARS)) {
    const color = theme.colors?.[name];
    if (!HEX_COLOR.test(color ?? "")) continue;
    // Panels leicht transparent über der Ansicht
    root.style.setProperty(cssVar, cssVar === "--panel" ? `${color}f0` : color);
  }
  themeMode = theme.mode === "light" ? "light" : "dark";
  root.style.colorScheme = themeMode;
  root.dataset.theme = themeMode;
  onThemeMode?.(themeMode);
}

async function syncTheme() {
  try {
    const res = await fetch("/api/theme", { cache: "no-store", signal: AbortSignal.timeout(1000) });
    if (res.ok) applyTheme(await res.json());
  } catch {
    // Ohne GUI-Server (z.B. Seite einzeln geöffnet): Standardfarben behalten
  }
}

/** Farbschema der GUI übernehmen und laufend nachführen (alle 2 s). */
export async function startThemeSync() {
  await syncTheme();
  document.documentElement.classList.remove("theme-pending");
  setInterval(syncTheme, 2000);
}

/** callback(mode) jetzt und bei jedem Wechsel Dark/Hell aufrufen. */
export function onThemeChange(callback) {
  onThemeMode = callback;
  callback(themeMode);
}
