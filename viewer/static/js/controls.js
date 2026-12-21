// controls.js – Mausnavigation für den Punktwolken-Viewer.
//
//   Linke Maustaste ziehen        verschieben (der gegriffene Punkt bleibt unter dem Zeiger)
//   Mausrad drehen                zoomen zum Punkt unter dem Zeiger
//   Mausrad gedrückt / rechte
//   Maustaste / Shift+links ziehen  3D-Drehung um den angeklickten Punkt
//   Doppelklick                   heranfliegen an den Punkt
//   rotateToNorth (Nordpfeil)     einnorden: Drehung um die Bildmitte auf Kurs 0
//
// Die Kamera wird über Kurs (yaw, im Uhrzeigersinn ab Nord) und Neigung
// (pitch, −90° = senkrecht nach unten) geführt, Z zeigt nach oben. Anders als
// bei einer lookAt-Kamera ist so auch die exakte Draufsicht ohne
// Gimbal-Problem möglich, und Norden bleibt dort oben.

import * as THREE from "three";

const AXIS_X = new THREE.Vector3(1, 0, 0);
const AXIS_Z = new THREE.Vector3(0, 0, 1);
const _v = new THREE.Vector3();
const _axis = new THREE.Vector3();
const _qYaw = new THREE.Quaternion();
const _qPitch = new THREE.Quaternion();

const MIN_PITCH = -Math.PI / 2;
const MAX_PITCH = THREE.MathUtils.degToRad(30);

const wrapAngle = (a) => THREE.MathUtils.euclideanModulo(a + Math.PI, 2 * Math.PI) - Math.PI;
const smoothstep = (t) => t * t * (3 - 2 * t);

export class NavigationControls {
  /**
   * @param pick     (clientX, clientY) → Vector3 – Punkt unter dem Zeiger
   *                 (bei leerem Hintergrund ein Ersatzpunkt auf dem Sichtstrahl)
   * @param onChange wird nach jeder Kameraänderung aufgerufen
   * @param onPivot  (Vector3|null) – Drehpunkt während einer Drehung
   */
  constructor(camera, element, { pick, onChange, onPivot }) {
    this.camera = camera;
    this.element = element;
    this.pick = pick;
    this.onChange = onChange;
    this.onPivot = onPivot;
    this.yaw = 0;
    this.pitch = MIN_PITCH;
    this.minDistance = 0.2;
    this.maxDistance = Infinity;
    this._drag = null;
    this._anim = null;

    element.addEventListener("pointerdown", (e) => this._onPointerDown(e));
    element.addEventListener("pointermove", (e) => this._onPointerMove(e));
    element.addEventListener("pointerup", (e) => this._onPointerUp(e));
    element.addEventListener("pointercancel", (e) => this._onPointerUp(e));
    element.addEventListener("wheel", (e) => this._onWheel(e), { passive: false });
    element.addEventListener("dblclick", (e) => this._onDoubleClick(e));
    element.addEventListener("contextmenu", (e) => e.preventDefault());
    // Mittlere Maustaste: Chrome-Autoscroll unterdrücken
    element.addEventListener("mousedown", (e) => { if (e.button === 1) e.preventDefault(); });
    this._applyOrientation();
  }

  get dragging() {
    return this._drag !== null;
  }

  setView({ position, yaw, pitch }) {
    this._anim = null;
    this.camera.position.copy(position);
    this.yaw = yaw;
    this.pitch = pitch;
    this._applyOrientation();
    this.onChange();
  }

  /** Weicher Übergang zu einer Ansicht; Fortschritt über update(). */
  animateTo({ position, yaw, pitch }, durationMs = 600) {
    this._anim = {
      fromPos: this.camera.position.clone(), fromYaw: this.yaw, fromPitch: this.pitch,
      toPos: position.clone(), toYaw: yaw, toPitch: pitch,
      start: performance.now(), duration: durationMs,
    };
    this.onChange();
  }

  /**
   * Weiche Drehung um die Hochachse durch pivot, bis Norden oben ist
   * (Kurs 0). Neigung und Distanz zum Drehpunkt bleiben gleich.
   */
  rotateToNorth(pivot, durationMs = 500) {
    if (Math.abs(this.yaw) < 1e-6) return;
    this._anim = {
      kind: "north", pivot: pivot.clone(), offset: this.camera.position.clone().sub(pivot),
      fromYaw: this.yaw, start: performance.now(), duration: durationMs,
    };
    this.onChange();
  }

  /** Pro Frame aufrufen; true, solange eine Animation läuft. */
  update(now) {
    const a = this._anim;
    if (!a) return false;
    const t = Math.min(1, (now - a.start) / a.duration);
    const k = smoothstep(t);
    if (a.kind === "north") {
      // Kurs kürzestwegs auf 0 (yaw liegt in [-π, π)); Position kreist mit
      const yaw = a.fromYaw * (1 - k);
      _v.copy(a.offset).applyAxisAngle(AXIS_Z, -(yaw - a.fromYaw));
      this.camera.position.copy(a.pivot).add(_v);
      this.yaw = yaw;
    } else {
      this.camera.position.lerpVectors(a.fromPos, a.toPos, k);
      this.yaw = a.fromYaw + wrapAngle(a.toYaw - a.fromYaw) * k;
      this.pitch = a.fromPitch + (a.toPitch - a.fromPitch) * k;
    }
    this._applyOrientation();
    if (t >= 1) this._anim = null;
    return true;
  }

  _applyOrientation() {
    // Erst neigen (lokale X-Achse), dann um die Hochachse drehen
    _qYaw.setFromAxisAngle(AXIS_Z, -this.yaw);
    _qPitch.setFromAxisAngle(AXIS_X, this.pitch + Math.PI / 2);
    this.camera.quaternion.copy(_qYaw).multiply(_qPitch);
    this.camera.updateMatrixWorld();
  }

  _onPointerDown(e) {
    if (this._drag) return;
    let mode = null;
    if (e.button === 0) mode = e.shiftKey || e.ctrlKey ? "orbit" : "pan";
    else if (e.button === 1 || e.button === 2) mode = "orbit";
    if (!mode) return;
    e.preventDefault();
    this._anim = null;
    try {
      this.element.setPointerCapture(e.pointerId);   // Ziehen auch ausserhalb des Fensters
    } catch {
      // ungültige/abgelaufene Pointer-ID: Ziehen funktioniert trotzdem im Fenster
    }

    const anchor = this.pick(e.clientX, e.clientY);
    // Tiefe des gegriffenen Punktes entlang der Blickrichtung (für das Verschieben)
    const forward = _v.set(0, 0, -1).applyQuaternion(this.camera.quaternion);
    const depth = Math.max(anchor.clone().sub(this.camera.position).dot(forward), 0.01);
    this._drag = { mode, id: e.pointerId, x: e.clientX, y: e.clientY, anchor, depth };
    this.element.style.cursor = mode === "pan" ? "grabbing" : "move";
    if (mode === "orbit") this.onPivot?.(anchor);
  }

  _onPointerMove(e) {
    const d = this._drag;
    if (!d || e.pointerId !== d.id) return;
    const dx = e.clientX - d.x;
    const dy = e.clientY - d.y;
    d.x = e.clientX;
    d.y = e.clientY;
    if (dx === 0 && dy === 0) return;

    if (d.mode === "pan") {
      // Verschiebung parallel zur Bildebene in der Tiefe des gegriffenen
      // Punktes: Meter pro Bildschirmpixel in dieser Distanz
      const fovRad = THREE.MathUtils.degToRad(this.camera.fov);
      const metersPerPixel = (2 * d.depth * Math.tan(fovRad / 2)) / this.element.clientHeight;
      const m = this.camera.matrixWorld;
      this.camera.position
        .addScaledVector(_axis.setFromMatrixColumn(m, 0), -dx * metersPerPixel)
        .addScaledVector(_v.setFromMatrixColumn(m, 1), dy * metersPerPixel);
      this.camera.updateMatrixWorld();
    } else {
      const speed = (2 * Math.PI) / Math.max(this.element.clientWidth, 1);
      this._orbit(d.anchor, dx * speed, -dy * speed);
    }
    this.onChange();
  }

  _onPointerUp(e) {
    const d = this._drag;
    if (!d || e.pointerId !== d.id) return;
    if (this.element.hasPointerCapture(e.pointerId)) this.element.releasePointerCapture(e.pointerId);
    this._drag = null;
    this.element.style.cursor = "";
    this.onPivot?.(null);
  }

  /**
   * Dreht die Kamera um den Drehpunkt: Kurs um die Hochachse, Neigung um die
   * horizontale Kamera-Querachse. Position und Blickrichtung werden gemeinsam
   * gedreht, so bleibt der Drehpunkt an derselben Bildschirmstelle.
   */
  _orbit(pivot, dYaw, dPitch) {
    const pitch = THREE.MathUtils.clamp(this.pitch + dPitch, MIN_PITCH, MAX_PITCH);
    dPitch = pitch - this.pitch;
    const offset = this.camera.position.clone().sub(pivot);
    offset.applyAxisAngle(AXIS_Z, -dYaw);
    this.yaw = wrapAngle(this.yaw + dYaw);
    _axis.set(Math.cos(this.yaw), -Math.sin(this.yaw), 0);   // Querachse nach rechts
    offset.applyAxisAngle(_axis, dPitch);
    this.pitch = pitch;
    this.camera.position.copy(pivot).add(offset);
    this._applyOrientation();
  }

  _onWheel(e) {
    e.preventDefault();
    this._anim = null;
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 400 : 1;
    const delta = THREE.MathUtils.clamp(e.deltaY * unit, -400, 400);
    if (delta === 0) return;
    const target = this.pick(e.clientX, e.clientY);
    this._zoomTowards(target, Math.exp(delta * 0.002));
    this.onChange();
  }

  /** Distanz zum Zielpunkt mit factor skalieren (< 1 = heranzoomen). */
  _zoomTowards(target, factor) {
    const offset = this.camera.position.clone().sub(target);
    const distance = offset.length();
    if (distance < 1e-6) return;
    const next = THREE.MathUtils.clamp(distance * factor, this.minDistance, this.maxDistance);
    this.camera.position.copy(target).addScaledVector(offset, next / distance);
    this.camera.updateMatrixWorld();
  }

  _onDoubleClick(e) {
    if (e.button !== 0) return;
    const target = this.pick(e.clientX, e.clientY);
    const offset = this.camera.position.clone().sub(target);
    const position = target.clone().addScaledVector(offset, 0.3);
    this.animateTo({ position, yaw: this.yaw, pitch: this.pitch }, 400);
  }
}
