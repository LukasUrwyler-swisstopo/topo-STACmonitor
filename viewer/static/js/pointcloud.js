// pointcloud.js – COPC-Punktwolke mit Detailstufen (LOD), Punkt-Material und
// Farbtabellen.
//
// LOD-Verfahren wie in Potree (Schütz 2016, "Potree: Rendering Large Point
// Clouds in Web Browsers", TU Wien): Oktree-Knoten werden nach ihrer
// projizierten Grösse auf dem Bildschirm priorisiert und so lange verfeinert,
// bis das Punktbudget erreicht ist oder die Knoten kleiner als
// minNodePixelSize werden. COPC-Knoten sind additiv: Eltern- und
// Kinderpunkte ergeben zusammen die volle Dichte.

import * as THREE from "three";
import { loadHierarchyPage } from "./copc.js";
import { WorkerPool, turboAt } from "./common.js";

export const COLOR_MODES = { elevation: 0, intensity: 1, classification: 2, rgb: 3 };

// ── Farbtabellen ─────────────────────────────────────────────────────────────

// Standardklassen nach ASPRS LAS 1.4 R15, Tabelle 17
export const CLASS_NAMES = {
  0: "Nie klassifiziert", 1: "Unklassifiziert", 2: "Boden", 3: "Niedrige Vegetation",
  4: "Mittlere Vegetation", 5: "Hohe Vegetation", 6: "Gebäude", 7: "Tiefpunkt (Rauschen)",
  8: "Reserviert", 9: "Wasser", 10: "Bahn", 11: "Strassenoberfläche", 12: "Reserviert",
  13: "Leitungsschutz", 14: "Leiterseil", 15: "Mast", 16: "Leitungsverbinder",
  17: "Brückenoberfläche", 18: "Rauschen (hoch)",
};

const CLASS_COLORS = {
  0: [130, 130, 130], 1: [200, 200, 200], 2: [176, 125, 70], 3: [150, 225, 110],
  4: [70, 185, 80], 5: [25, 120, 45], 6: [235, 85, 55], 7: [255, 0, 255],
  8: [255, 215, 0], 9: [45, 125, 245], 10: [160, 105, 190], 11: [110, 110, 110],
  12: [255, 170, 0], 13: [255, 255, 140], 14: [255, 240, 0], 15: [210, 200, 40],
  16: [240, 160, 120], 17: [110, 205, 235], 18: [255, 60, 200],
};

/** Farbe einer Klasse (0–255); nicht genormte Klassen erhalten eine feste Zufallsfarbe. */
export function classColor(cls) {
  if (CLASS_COLORS[cls]) return CLASS_COLORS[cls];
  const c = new THREE.Color().setHSL(((cls * 137.508) % 360) / 360, 0.65, 0.55);
  return [Math.round(c.r * 255), Math.round(c.g * 255), Math.round(c.b * 255)];
}

function makeLutTexture(colorAt) {
  const data = new Uint8Array(256 * 4);
  for (let i = 0; i < 256; i++) {
    const [r, g, b] = colorAt(i);
    data.set([r, g, b, 255], i * 4);
  }
  const tex = new THREE.DataTexture(data, 256, 1, THREE.RGBAFormat);
  tex.needsUpdate = true;
  return tex;
}

// ── Punkt-Material ───────────────────────────────────────────────────────────

const POINT_VS = /* glsl */ `
attribute float intensity;
attribute float classification;
#ifdef HAS_RGB
attribute vec3 rgb;
#endif
uniform float uPointSize;
uniform int uColorMode;
uniform vec2 uZRange;
uniform vec2 uIntensityRange;
uniform float uRgbScale;
uniform sampler2D uGradient;
uniform sampler2D uClassLut;
uniform float uThinning;   // Anteil dargestellter Punkte (1 = alle)

varying vec3 vColor;
varying float vLogDepth;

// Ganzzahl-Hash "lowbias32" (C. Wellons, 2018): zufällige, aber pro Punkt
// feste Auswahl für die Ausdünnung – unabhängig von der Punktreihenfolge im
// Datenblock (eine feste Schrittweite gäbe bei scanliniensortierten Daten
// Streifen) und ohne Flackern beim Navigieren.
uint hashId(uint x) {
  x ^= x >> 16;
  x *= 0x7feb352dU;
  x ^= x >> 15;
  x *= 0x846ca68bU;
  x ^= x >> 16;
  return x;
}

void main() {
  if (uThinning < 1.0 && float(hashId(uint(gl_VertexID)) >> 8) / 16777216.0 >= uThinning) {
    // Ausgedünnt: ausserhalb des Sichtvolumens ablegen, wird verworfen
    gl_Position = vec4(2.0, 2.0, 2.0, 1.0);
    gl_PointSize = 0.0;
    vColor = vec3(0.0);
    vLogDepth = 0.0;
    return;
  }
  vec4 mvPosition = modelViewMatrix * vec4(position, 1.0);
  gl_Position = projectionMatrix * mvPosition;
  gl_PointSize = uPointSize;
  vLogDepth = log2(max(-mvPosition.z, 1e-6));

  if (uColorMode == 1) {
    // Linear, ohne Streckung (Bereich: voller 16-bit-Umfang, siehe main.js)
    float t = clamp((intensity - uIntensityRange.x) / max(uIntensityRange.y - uIntensityRange.x, 1.0), 0.0, 1.0);
    vColor = vec3(t);
  } else if (uColorMode == 2) {
    vColor = texture2D(uClassLut, vec2((classification + 0.5) / 256.0, 0.5)).rgb;
#ifdef HAS_RGB
  } else if (uColorMode == 3) {
    vColor = rgb / uRgbScale;
#endif
  } else {
    float t = clamp((position.z - uZRange.x) / max(uZRange.y - uZRange.x, 1e-3), 0.0, 1.0);
    vColor = texture2D(uGradient, vec2((t * 255.0 + 0.5) / 256.0, 0.5)).rgb;
  }
}`;

// Im Alpha-Kanal steht log2(Sichtdistanz) + 64 (0 = kein Punkt). Daraus
// berechnen Eye-Dome-Lighting und Punktabfrage unter dem Mauszeiger die Tiefe
// (siehe compositor.js / main.js).
const POINT_FS = /* glsl */ `
varying vec3 vColor;
varying float vLogDepth;

void main() {
  vec2 c = gl_PointCoord - vec2(0.5);
  if (dot(c, c) > 0.25) discard;
#ifdef OUTPUT_DEPTH
  gl_FragColor = vec4(vColor, vLogDepth + 64.0);
#else
  gl_FragColor = vec4(vColor, 1.0);
#endif
}`;

export function createPointMaterial({ hasRgb, outputDepth }) {
  const defines = {};
  if (hasRgb) defines.HAS_RGB = 1;
  if (outputDepth) defines.OUTPUT_DEPTH = 1;
  return new THREE.ShaderMaterial({
    defines,
    uniforms: {
      uPointSize: { value: 1 },   // Gerätepixel; main.js setzt 1 CSS-Pixel
      uThinning: { value: 1 },
      uColorMode: { value: COLOR_MODES.elevation },
      uZRange: { value: new THREE.Vector2(0, 1) },
      uIntensityRange: { value: new THREE.Vector2(0, 65535) },
      uRgbScale: { value: 65535 },
      uGradient: { value: makeLutTexture(turboAt) },
      uClassLut: { value: makeLutTexture(classColor) },
    },
    vertexShader: POINT_VS,
    fragmentShader: POINT_FS,
  });
}

// ── Hilfsklassen ─────────────────────────────────────────────────────────────

/** Binärer Max-Heap für die Knotenpriorisierung. */
class MaxHeap {
  constructor() { this.items = []; }
  get size() { return this.items.length; }

  push(node, weight) {
    const a = this.items;
    a.push({ node, weight });
    let i = a.length - 1;
    while (i > 0) {
      const parent = (i - 1) >> 1;
      if (a[parent].weight >= a[i].weight) break;
      [a[parent], a[i]] = [a[i], a[parent]];
      i = parent;
    }
  }

  pop() {
    const a = this.items;
    const top = a[0];
    const last = a.pop();
    if (a.length > 0) {
      a[0] = last;
      let i = 0;
      for (;;) {
        const l = 2 * i + 1, r = l + 1;
        let m = i;
        if (l < a.length && a[l].weight > a[m].weight) m = l;
        if (r < a.length && a[r].weight > a[m].weight) m = r;
        if (m === i) break;
        [a[m], a[i]] = [a[i], a[m]];
        i = m;
      }
    }
    return top;
  }
}

const ROOT_KEY = "0-0-0-0";
const keyOf = (d, x, y, z) => `${d}-${x}-${y}-${z}`;
const _frustum = new THREE.Frustum();
const _projScreen = new THREE.Matrix4();

// ── Punktwolke ───────────────────────────────────────────────────────────────

export class CopcPointCloud {
  /**
   * @param copc       Ergebnis von openCopc()
   * @param material   gemeinsames Punkt-Material aller Knoten
   * @param onChange   wird aufgerufen, sobald neu gezeichnet werden muss
   */
  constructor(copc, { material, workerUrl, workerCount, onChange, onError }) {
    this.copc = copc;
    this.material = material;
    this.onChange = onChange;
    this.onError = onError;
    this.group = new THREE.Group();
    this.group.matrixAutoUpdate = false;

    // Lokaler Ursprung = Würfelmitte des Oktrees; alle Positionen relativ dazu
    this.origin = copc.info.center.slice();
    const { min, max } = copc.header;
    const o = this.origin;
    this.box = new THREE.Box3(
      new THREE.Vector3(min[0] - o[0], min[1] - o[1], min[2] - o[2]),
      new THREE.Vector3(max[0] - o[0], max[1] - o[1], max[2] - o[2]),
    );
    this._clipBox = this.box.clone().expandByScalar(1);

    this.pointBudget = 2_000_000;
    this.minNodePixelSize = 120;
    this.maxRequests = 6;

    this.nodes = new Map();
    this.loaded = new Set();
    this.frame = 0;
    this.requests = 0;
    this.loadedPoints = 0;
    this.visiblePoints = 0;
    this.visibleNodes = 0;
    this.failedNodes = 0;
    this.classCounts = new Float64Array(256);
    // Höchste Intensität/RGB der bisher geladenen Punkte (nur für Hinweise
    // in der Legende, z.B. RGB nur 8 bit statt 16 bit gespeichert)
    this.intensityMax = 0;
    this.rgbMax = 0;
    this.root = null;

    this.pool = new WorkerPool(workerUrl, workerCount);
  }

  get busy() {
    return this.requests > 0;
  }

  async init() {
    const { rootHierOffset, rootHierSize } = this.copc.info;
    this._addEntries(await loadHierarchyPage(this.copc.url, rootHierOffset, rootHierSize));
    this.root = this.nodes.get(ROOT_KEY);
    if (!this.root) throw new Error("Wurzelknoten fehlt in der COPC-Hierarchie");
  }

  _node(d, x, y, z) {
    const key = keyOf(d, x, y, z);
    let node = this.nodes.get(key);
    if (!node) {
      const { center, halfSize } = this.copc.info;
      const size = (2 * halfSize) / 2 ** d;
      const o = this.origin;
      const min = new THREE.Vector3(
        center[0] - halfSize + x * size - o[0],
        center[1] - halfSize + y * size - o[1],
        center[2] - halfSize + z * size - o[2],
      );
      const cube = new THREE.Box3(min, min.clone().addScalar(size));
      // Würfel auf die tatsächliche Ausdehnung (Header-Bbox) beschneiden:
      // engere Boxen ergeben genaueres Culling und bessere Priorisierung.
      const box = cube.clone().intersect(this._clipBox);
      node = {
        key, d, x, y, z,
        box: box.isEmpty() ? cube : box,
        sphere: new THREE.Sphere(),
        pointCount: 0, offset: 0, byteSize: 0,
        page: null, pageState: "none",
        state: "idle", points: null, lastUsed: -1,
      };
      node.box.getBoundingSphere(node.sphere);
      this.nodes.set(key, node);
    }
    return node;
  }

  _addEntries(entries) {
    for (const e of entries) {
      const node = this._node(e.d, e.x, e.y, e.z);
      if (e.pointCount === -1) {
        // Knoten steht in einer weiteren Hierarchie-Seite (wird bei Bedarf geladen)
        if (node.pageState !== "loaded") node.page = { offset: e.offset, byteSize: e.byteSize };
      } else {
        node.pointCount = e.pointCount;
        node.offset = e.offset;
        node.byteSize = e.byteSize;
        node.page = null;
        node.pageState = "loaded";
      }
    }
  }

  _loadPage(node) {
    if (node.pageState !== "none") return;
    node.pageState = "loading";
    loadHierarchyPage(this.copc.url, node.page.offset, node.page.byteSize)
      .then((entries) => {
        this._addEntries(entries);
        if (node.page) node.pageState = "error";   // Seite enthielt den Knoten selbst nicht
        this.onChange();
      })
      .catch((err) => {
        node.pageState = "error";
        this.onError?.(`Hierarchie-Seite ${node.key}: ${err.message}`);
      });
  }

  /** Bestimmt die sichtbaren Knoten für die aktuelle Kamera und lädt fehlende nach. */
  update(camera, viewportHeight) {
    if (!this.root) return;
    this.frame++;
    camera.updateMatrixWorld();
    _projScreen.multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse);
    _frustum.setFromProjectionMatrix(_projScreen);
    const camPos = camera.position;
    const projFactor = (0.5 * viewportHeight) / Math.tan(THREE.MathUtils.degToRad(camera.fov) / 2);

    const heap = new MaxHeap();
    heap.push(this.root, Number.MAX_VALUE);
    const wanted = [];
    let points = 0;
    let nodes = 0;

    while (heap.size > 0) {
      const { node, weight } = heap.pop();
      if (!_frustum.intersectsBox(node.box)) continue;
      if (node.page) {
        this._loadPage(node);
        continue;
      }
      if (node.pointCount > 0) {
        if (points + node.pointCount > this.pointBudget && nodes > 0) break;
        points += node.pointCount;
        nodes++;
        node.lastUsed = this.frame;
        if (node.state !== "loaded") {
          if (node.state === "idle") wanted.push({ node, weight });
          continue;   // erst verfeinern, wenn der Knoten selbst geladen ist
        }
      }
      for (let i = 0; i < 8; i++) {
        const child = this._child(node, i);
        if (!child) continue;
        const distance = child.sphere.center.distanceTo(camPos);
        const radius = child.sphere.radius;
        let w = Number.MAX_VALUE;   // Kamera innerhalb des Knotens
        if (distance > radius) {
          w = (radius * projFactor) / distance;
          if (w < this.minNodePixelSize) continue;
        }
        heap.push(child, w);
      }
    }

    let visiblePoints = 0;
    let visibleNodes = 0;
    for (const node of this.loaded) {
      const visible = node.lastUsed === this.frame;
      node.points.visible = visible;
      if (visible) {
        visiblePoints += node.pointCount;
        visibleNodes++;
      }
    }
    this.visiblePoints = visiblePoints;
    this.visibleNodes = visibleNodes;

    wanted.sort((a, b) => b.weight - a.weight);
    for (const { node } of wanted) {
      if (this.requests >= this.maxRequests) break;
      this._loadNode(node);
    }
    this._evict();
  }

  _child(node, i) {
    return this.nodes.get(keyOf(node.d + 1, 2 * node.x + (i & 1),
      2 * node.y + ((i >> 1) & 1), 2 * node.z + ((i >> 2) & 1)));
  }

  _loadNode(node) {
    node.state = "loading";
    this.requests++;
    const { header } = this.copc;
    this.pool.run({
      url: this.copc.url,
      chunkOffset: node.offset,
      chunkSize: node.byteSize,
      pointCount: node.pointCount,
      pointFormat: header.pointFormat,
      pointLength: header.pointLength,
      scale: header.scale,
      lasOffset: header.offset,
      origin: this.origin,
    }).then((result) => {
      this._addPoints(node, result);
    }).catch((err) => {
      node.state = "error";
      this.failedNodes++;
      this.onError?.(`Knoten ${node.key}: ${err.message}`);
    }).finally(() => {
      this.requests--;
      this.onChange();
    });
  }

  _addPoints(node, r) {
    const geometry = new THREE.BufferGeometry();
    const attr = (array, size) => new THREE.BufferAttribute(array, size).onUpload(releaseArray);
    geometry.setAttribute("position", attr(r.positions, 3));
    geometry.setAttribute("intensity", attr(r.intensity, 1));
    geometry.setAttribute("classification", attr(r.classification, 1));
    if (r.rgb) geometry.setAttribute("rgb", attr(r.rgb, 3));
    geometry.boundingBox = node.box.clone();
    geometry.boundingSphere = node.sphere.clone();

    const points = new THREE.Points(geometry, this.material);
    points.frustumCulled = false;   // Culling erfolgt bereits pro Knoten in update()
    points.matrixAutoUpdate = false;
    points.visible = false;
    this.group.add(points);

    node.points = points;
    node.state = "loaded";
    this.loaded.add(node);
    this.loadedPoints += node.pointCount;
    for (let i = 0; i < 256; i++) this.classCounts[i] += r.classCounts[i];
    this.rgbMax = Math.max(this.rgbMax, r.rgbMax);
    this.intensityMax = Math.max(this.intensityMax, r.intensityMax);
  }

  /** Gibt die am längsten unbenutzten Knoten frei, wenn der Cache voll ist. */
  _evict() {
    const limit = this.pointBudget * 1.5;   // Zwischenspeicher für Rück-Navigation
    if (this.loadedPoints <= limit) return;
    const candidates = [...this.loaded]
      .filter((n) => n.lastUsed !== this.frame && n !== this.root)
      .sort((a, b) => a.lastUsed - b.lastUsed);
    for (const node of candidates) {
      if (this.loadedPoints <= limit) break;
      this.group.remove(node.points);
      node.points.geometry.dispose();
      node.points = null;
      node.state = "idle";
      this.loaded.delete(node);
      this.loadedPoints -= node.pointCount;
    }
  }

  dispose() {
    this.pool.dispose();
    for (const node of this.loaded) node.points.geometry.dispose();
    this.loaded.clear();
  }
}

// Nach dem Hochladen auf die GPU wird die CPU-Kopie nicht mehr gebraucht
function releaseArray() {
  this.array = null;
}
