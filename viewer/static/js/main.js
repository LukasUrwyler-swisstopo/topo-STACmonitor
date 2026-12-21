// main.js – Punktwolken-Viewer für COPC-Assets (Einstieg von pointcloud.html).
//
// URL-Parameter: src   = Pfad/URL der .copc.laz-Datei (Range-Requests nötig)
//                title = Anzeigename (z.B. Asset-Key)

import * as THREE from "three";
import { openCopc, describeCrs } from "./copc.js";
import {
  CopcPointCloud, createPointMaterial, COLOR_MODES, CLASS_NAMES, classColor,
} from "./pointcloud.js";
import { Compositor } from "./compositor.js";
import { NavigationControls } from "./controls.js";
import {
  $, fmtNumber, showMessage, hideMessage, startThemeSync, onThemeChange, GRADIENT_CSS,
} from "./common.js";

const fmtPoints = (n) => (n >= 1e6 ? `${fmtNumber(n / 1e6, 1)} Mio.` : fmtNumber(n));

const POINT_SIZE = 1;   // CSS-Pixel
// Höchstzahl gleichzeitig dargestellter Punkte (begrenzt Nachladen und
// Grafikspeicher); ohne GPU (Software-Rendering, z.B. auf VDIs) kleiner
const POINT_BUDGET = 8_000_000;
const POINT_BUDGET_SOFTWARE = 2_000_000;

function rendererInfo(renderer) {
  const gl = renderer.getContext();
  const ext = gl.getExtension("WEBGL_debug_renderer_info");
  const name = String(ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER));
  return { name, software: /swiftshader|llvmpipe|software|basic render/i.test(name) };
}

async function main() {
  await startThemeSync();

  const params = new URLSearchParams(location.search);
  const src = params.get("src");
  const title = params.get("title") || "Punktwolke";
  if (!src) throw new Error("Kein Asset angegeben (URL-Parameter 'src' fehlt).");
  $("title").textContent = title;
  $("title").title = title;
  document.title = `Punktwolke – ${title}`;

  const canvas = $("view");
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({ canvas, antialias: false, powerPreference: "high-performance" });
  } catch {
    throw new Error("WebGL ist in diesem Browser nicht verfügbar (Hardwarebeschleunigung deaktiviert?).");
  }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  const gpu = rendererInfo(renderer);

  showMessage("Lese COPC-Header …");
  const copc = await openCopc(new URL(src, location.href).href);
  const { header } = copc;
  const hasRgb = header.pointFormat === 7 || header.pointFormat === 8;

  const compositor = new Compositor(renderer);
  const material = createPointMaterial({ hasRgb, outputDepth: compositor.supported });

  let needsRender = true;
  const requestRender = () => { needsRender = true; };
  onThemeChange((mode) => {
    compositor.setBackground(mode);
    requestRender();
  });
  let firstError = "";

  const pc = new CopcPointCloud(copc, {
    material,
    workerUrl: new URL("./copc-worker.js", import.meta.url),
    workerCount: Math.max(1, Math.min(4, (navigator.hardwareConcurrency || 4) - 1)),
    onChange: requestRender,
    onError: (msg) => {
      console.warn(msg);
      firstError ||= msg;
      if (pc.root?.state === "error") {
        showMessage(`Punktwolke konnte nicht geladen werden:\n${msg}`, { error: true });
      }
      requestRender();
    },
  });
  pc.pointBudget = gpu.software ? POINT_BUDGET_SOFTWARE : POINT_BUDGET;
  showMessage("Lese Oktree-Hierarchie …");
  await pc.init();
  hideMessage();

  const scene = new THREE.Scene();
  scene.add(pc.group);
  const camera = new THREE.PerspectiveCamera(55, 1, 0.1, 1e6);
  const box = pc.box;
  const boxCenter = box.getCenter(new THREE.Vector3());
  const boxSize = box.getSize(new THREE.Vector3());
  const origin = pc.origin;

  // ── Punktabfrage unter dem Mauszeiger ─────────────────────────────────────
  // Liest die Tiefe aus dem Render-Target des letzten Frames (Alpha-Kanal,
  // siehe compositor.js) in einem kleinen Fenster um den Zeiger und
  // rekonstruiert daraus den 3D-Punkt – mit der Kamera dieses Frames, damit
  // Bild und Geometrie zusammenpassen.
  let lastRender = null;
  const _ndc = new THREE.Vector3();

  function pickPoint(clientX, clientY) {
    if (!lastRender || !compositor.supported) return null;
    const rect = canvas.getBoundingClientRect();
    const W = compositor.width;
    const H = compositor.height;
    const px = Math.floor(((clientX - rect.left) / rect.width) * W);
    const py = Math.floor(((rect.bottom - clientY) / rect.height) * H);
    const r = Math.max(2, Math.round(3 * renderer.getPixelRatio()));
    const x0 = Math.max(0, px - r), y0 = Math.max(0, py - r);
    const x1 = Math.min(W - 1, px + r), y1 = Math.min(H - 1, py + r);
    const w = x1 - x0 + 1, h = y1 - y0 + 1;
    if (w <= 0 || h <= 0) return null;
    const buf = new Float32Array(w * h * 4);
    renderer.readRenderTargetPixels(compositor.target, x0, y0, w, h, buf);
    let best = Infinity;
    let bestIndex = -1;
    for (let i = 0; i < w * h; i++) {
      const a = buf[4 * i + 3];
      if (a > 0 && a < best) { best = a; bestIndex = i; }
    }
    if (bestIndex < 0) return null;
    const depth = 2 ** (best - 64);
    const ix = x0 + (bestIndex % w) + 0.5;
    const iy = y0 + Math.floor(bestIndex / w) + 0.5;
    _ndc.set((2 * ix) / W - 1, (2 * iy) / H - 1, -1).applyMatrix4(lastRender.projectionInverse);
    _ndc.multiplyScalar(depth / -_ndc.z);
    return _ndc.clone().applyMatrix4(lastRender.matrixWorld);
  }

  // Ersatzpunkt über leerem Hintergrund: Schnitt des Sichtstrahls mit der
  // mittleren Geländehöhe, sonst ein Punkt auf dem Strahl in Distanz zur Mitte.
  const raycaster = new THREE.Raycaster();
  const midPlane = new THREE.Plane(new THREE.Vector3(0, 0, 1), -boxCenter.z);
  function pickOrFallback(clientX, clientY) {
    const hit = pickPoint(clientX, clientY);
    if (hit) return hit;
    const rect = canvas.getBoundingClientRect();
    const ndc = new THREE.Vector2(
      ((clientX - rect.left) / rect.width) * 2 - 1,
      -((clientY - rect.top) / rect.height) * 2 + 1);
    raycaster.setFromCamera(ndc, camera);
    const distCenter = Math.max(camera.position.distanceTo(boxCenter), 1);
    const onPlane = raycaster.ray.intersectPlane(midPlane, new THREE.Vector3());
    if (onPlane && onPlane.distanceTo(camera.position) < 3 * distCenter) return onPlane;
    return raycaster.ray.at(distCenter, new THREE.Vector3());
  }

  // ── Navigation ────────────────────────────────────────────────────────────
  let pivot = null;
  const controls = new NavigationControls(camera, canvas, {
    pick: pickOrFallback,
    onChange: requestRender,
    onPivot: (p) => { pivot = p; requestRender(); },
  });
  controls.maxDistance = boxSize.length() * 10;

  /** Draufsicht (Norden oben), in der die ganze Punktwolke Platz hat. */
  function homeView() {
    const tanV = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
    const tanH = tanV * camera.aspect;
    const dist = Math.max(boxSize.x / 2 / tanH, boxSize.y / 2 / tanV, 1) * 1.08;
    return {
      position: new THREE.Vector3(boxCenter.x, boxCenter.y, box.max.z + dist),
      yaw: 0,
      pitch: -Math.PI / 2,
    };
  }

  // Nahe/ferne Clipping-Ebene laufend an die Distanz zur Punktwolke anpassen
  const _corner = new THREE.Vector3();
  function updateClipPlanes() {
    let far = 0;
    for (let i = 0; i < 8; i++) {
      _corner.set(i & 1 ? box.max.x : box.min.x, i & 2 ? box.max.y : box.min.y, i & 4 ? box.max.z : box.min.z);
      far = Math.max(far, _corner.distanceTo(camera.position));
    }
    far = far * 1.05 + 1;
    camera.near = Math.max(box.distanceToPoint(camera.position) * 0.5, far * 1e-5, 0.01);
    camera.far = far;
    camera.updateProjectionMatrix();
  }

  function resize() {
    const w = Math.max(window.innerWidth, 1);
    const h = Math.max(window.innerHeight, 1);
    renderer.setSize(w, h);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    const size = renderer.getDrawingBufferSize(new THREE.Vector2());
    compositor.setSize(size.x, size.y);
    material.uniforms.uPointSize.value = POINT_SIZE * renderer.getPixelRatio();
    requestRender();
  }
  window.addEventListener("resize", resize);
  resize();
  controls.setView(homeView());

  // ── Bedienelemente ────────────────────────────────────────────────────────
  const colorSelect = $("colorMode");
  if (hasRgb) {
    $("rgbOption").hidden = false;
    colorSelect.value = "rgb";
  }
  material.uniforms.uColorMode.value = COLOR_MODES[colorSelect.value];

  $("home").addEventListener("click", () => controls.animateTo(homeView(), 700));
  // Nordpfeil: um die Bildmitte drehen, bis Norden oben ist
  $("north").addEventListener("click", () => {
    const r = canvas.getBoundingClientRect();
    controls.rotateToNorth(pickOrFallback(r.left + r.width / 2, r.top + r.height / 2));
  });
  const thinningSelect = $("thinning");
  thinningSelect.addEventListener("change", () => {
    material.uniforms.uThinning.value = Number(thinningSelect.value);
    requestRender();
  });
  colorSelect.addEventListener("change", () => {
    material.uniforms.uColorMode.value = COLOR_MODES[colorSelect.value];
    updateLegend();
    requestRender();
  });
  const edlBox = $("edl");
  edlBox.disabled = !compositor.supported;
  edlBox.checked = compositor.edl;
  edlBox.addEventListener("change", () => {
    compositor.edl = edlBox.checked;
    requestRender();
  });

  const crs = describeCrs(copc.wkt);
  const isLv95 = /LV95|2056/i.test(copc.wkt);
  $("meta").textContent = [
    `${fmtPoints(header.pointCount)} Punkte · ${fmtNumber(boxSize.x / 1000, 1)} × ${fmtNumber(boxSize.y / 1000, 1)} km`,
    crs ? `${crs}` : "Koordinatensystem: im Header nicht angegeben",
  ].join("\n");

  // Farbskalen ohne Korrekturen: Höhe über Minimum–Maximum aus dem LAS-Header
  // (Ausreisser wie Vögel oder Rauschen stauchen die Farben sichtbar),
  // Intensität und RGB linear über den vollen 16-bit-Bereich, auf den LAS 1.4
  // beide normiert verlangt. Zu dunkle Werte sind so ein sichtbarer Befund.
  const zRangeAbs = [header.min[2], header.max[2]];
  const intensityRange = [0, 65535];
  material.uniforms.uZRange.value.set(box.min.z, box.max.z);
  material.uniforms.uIntensityRange.value.set(intensityRange[0], intensityRange[1]);
  material.uniforms.uRgbScale.value = 65535;

  // Legende; Hinweise beschreiben auffällige Daten, ohne sie zu korrigieren
  let legendHtml = "";
  const note = (text) => `<div class="note">${text}</div>`;
  function updateLegend() {
    const mode = colorSelect.value;
    const anyLoaded = pc.loaded.size > 0;
    let html = "";
    if (mode === "elevation" || mode === "intensity") {
      const [lo, hi] = mode === "elevation" ? zRangeAbs : intensityRange;
      const unit = mode === "elevation" ? " m" : "";
      const bg = mode === "elevation" ? GRADIENT_CSS : "linear-gradient(to right, #000, #fff)";
      html = `<div class="bar" style="background:${bg}"></div>
        <div class="ticks"><span>${fmtNumber(lo)}${unit}</span><span>${fmtNumber(hi)}${unit}</span></div>`;
      if (mode === "intensity" && anyLoaded && pc.intensityMax === 0) {
        html += note("Alle bisher geladenen Punkte haben Intensität 0.");
      }
    } else if (mode === "classification") {
      const present = [];
      pc.classCounts.forEach((count, cls) => { if (count > 0) present.push(cls); });
      html = present.map((cls) => {
        const [r, g, b] = classColor(cls);
        const name = CLASS_NAMES[cls] ?? "Benutzerdefiniert";
        return `<div class="cls"><i style="background:rgb(${r},${g},${b})"></i>${cls} – ${name}</div>`;
      }).join("") || "<div class=\"cls\">–</div>";
    } else if (mode === "rgb" && anyLoaded) {
      if (pc.rgbMax === 0) html = note("Alle bisher geladenen Punkte haben RGB 0 / 0 / 0.");
      else if (pc.rgbMax <= 255) {
        html = note(`RGB-Werte nur bis ${pc.rgbMax} gespeichert – LAS 1.4 verlangt 16 bit `
          + "(bis 65 535), daher erscheint die Punktwolke dunkel.");
      }
    }
    if (html !== legendHtml) {
      $("legend").innerHTML = html;
      legendHtml = html;
    }
  }
  updateLegend();

  function updateOverlay() {
    const shown = Math.round(pc.visiblePoints * material.uniforms.uThinning.value);
    const parts = [`Sichtbar ${fmtPoints(shown)} von ${fmtPoints(header.pointCount)} Punkten`];
    if (pc.busy) parts.push(`lade ${pc.requests} ${pc.requests === 1 ? "Block" : "Blöcke"} …`);
    if (pc.failedNodes) parts.push(`⚠ ${pc.failedNodes} ${pc.failedNodes === 1 ? "Block" : "Blöcke"} nicht ladbar`);
    const stats = $("stats");
    stats.textContent = parts.join(" · ");
    stats.title = firstError ? `Erster Fehler: ${firstError}` : `Grafik: ${gpu.name}`;
    $("north").style.transform = `rotate(${-controls.yaw}rad)`;
    const marker = $("pivot");
    if (pivot) {
      const p = pivot.clone().project(camera);
      marker.style.left = `${((p.x + 1) / 2) * window.innerWidth}px`;
      marker.style.top = `${((1 - p.y) / 2) * window.innerHeight}px`;
    }
    marker.hidden = !pivot;
    updateLegend();   // Klassen und Hinweise ändern sich mit den geladenen Punkten
  }

  // ── Koordinatenanzeige (gedrosselt, da jede Abfrage die GPU synchronisiert) ─
  const hover = { x: 0, y: 0, pending: false, time: 0 };
  canvas.addEventListener("pointermove", (e) => {
    hover.x = e.clientX;
    hover.y = e.clientY;
    hover.pending = true;
  });
  canvas.addEventListener("pointerleave", () => { $("coords").textContent = ""; hover.pending = false; });
  const [lx, ly, lz] = isLv95 ? ["E", "N", "H"] : ["X", "Y", "Z"];
  function updateCoords() {
    if (controls.dragging) return;
    const p = pickPoint(hover.x, hover.y);
    $("coords").textContent = p
      ? `${lx} ${fmtNumber(p.x + origin[0], 2)}   ${ly} ${fmtNumber(p.y + origin[1], 2)}   ${lz} ${fmtNumber(p.z + origin[2], 2)} m`
      : "";
  }

  canvas.addEventListener("webglcontextlost", (e) => {
    e.preventDefault();
    showMessage("Der Grafikkontext ging verloren (Grafiktreiber/Speicher). Bitte den Viewer neu öffnen.", { error: true });
  });

  // ── Render-Schleife: zeichnet nur, wenn sich etwas geändert hat ──────────
  function frame(now) {
    requestAnimationFrame(frame);
    if (controls.update(now)) needsRender = true;
    if (needsRender) {
      needsRender = false;
      updateClipPlanes();
      pc.update(camera, canvas.clientHeight);
      compositor.render(scene, camera);
      lastRender = {
        matrixWorld: camera.matrixWorld.clone(),
        projectionInverse: camera.projectionMatrixInverse.clone(),
      };
      updateOverlay();
    }
    if (hover.pending && now - hover.time > 80) {
      hover.pending = false;
      hover.time = now;
      updateCoords();
    }
  }
  requestAnimationFrame(frame);

  // Für Fehlersuche in den DevTools (F12): window.viewer
  window.viewer = {
    camera, controls, pointcloud: pc, renderer, compositor, material, gpu,
    homeView, pickPoint,
    snapshot() {
      updateClipPlanes();
      compositor.render(scene, camera);
      return canvas.toDataURL("image/png");
    },
  };
}

main().catch((err) => {
  console.error(err);
  showMessage(`Punktwolke konnte nicht geladen werden:\n${err.message}`, { error: true });
});
