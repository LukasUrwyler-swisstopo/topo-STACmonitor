// compositor.js – Zweistufiges Rendering mit Eye-Dome-Lighting (EDL).
//
// 1. Die Punkte werden in ein Float-Render-Target gezeichnet; im Alpha-Kanal
//    steht log2(Sichtdistanz) + 64 (0 = Hintergrund).
// 2. Ein Vollbild-Pass schattiert jedes Pixel anhand der Tiefendifferenz zu
//    seinen 8 Nachbarn (nur mit eingeschaltetem Shadow) und legt den
//    Hintergrund darunter. Lücken zwischen den Punkten bleiben sichtbar.
//
// EDL nach Boucheny (2009), "Interactive Scientific Visualization of Large
// Datasets", Thèse Univ. Grenoble; Umsetzung analog zu Potree/CloudCompare.
// Ohne Normalen gibt EDL Punktwolken ohne RGB eine räumliche Wirkung.
//
// Dasselbe Render-Target dient der Punktabfrage unter dem Mauszeiger
// (main.js: pickPoint), daher wird es auch bei ausgeschaltetem EDL genutzt.

import * as THREE from "three";

// Hintergrundverlauf (oben/unten) je GUI-Modus. outline: dunkle EDL-Kontur
// auf Hintergrundpixeln neben Punkten (1 = voll). Auf hellem Grund würde sie
// dünn besetzte Bereiche mit schwarzen Ringen um jeden Punkt übersäen.
const BACKGROUNDS = {
  dark: { top: 0x1b2436, bottom: 0x07090f, outline: 1 },
  light: { top: 0xfafafa, bottom: 0xd9dadc, outline: 0 },
};

// Vector3 statt THREE.Color: Color rechnet in den linearen Farbraum um, der
// Shader gibt die Werte aber unverändert (sRGB) aus.
const hexToVec3 = (hex, target) =>
  target.set((hex >> 16) & 255, (hex >> 8) & 255, hex & 255).divideScalar(255);

const FULLSCREEN_VS = /* glsl */ `
varying vec2 vUv;
void main() {
  vUv = uv;
  gl_Position = vec4(position.xy, 0.0, 1.0);
}`;

const COMPOSITE_FS = /* glsl */ `
uniform sampler2D tColor;
uniform vec2 uTexel;
uniform float uEdl;
uniform float uStrength;
uniform float uRadius;
uniform vec3 uBgTop;
uniform vec3 uBgBottom;
uniform float uBgOutline;
varying vec2 vUv;

const vec2 DIRS[8] = vec2[8](
  vec2(1.0, 0.0), vec2(0.7071, 0.7071), vec2(0.0, 1.0), vec2(-0.7071, 0.7071),
  vec2(-1.0, 0.0), vec2(-0.7071, -0.7071), vec2(0.0, -1.0), vec2(0.7071, -0.7071));

void main() {
  vec4 c = texture2D(tColor, vUv);
  float depth = c.a;
  vec3 base = depth > 0.0 ? c.rgb : mix(uBgBottom, uBgTop, vUv.y);
  if (uEdl < 0.5) {
    gl_FragColor = vec4(base, 1.0);
    return;
  }
  float sum = 0.0;
  for (int i = 0; i < 8; i++) {
    float n = texture2D(tColor, vUv + DIRS[i] * uRadius * uTexel).a;
    if (n > 0.0) {
      // Hintergrundpixel neben Punkten ergeben die dunkle Kontur
      sum += depth > 0.0 ? max(0.0, depth - n) : 100.0;
    }
  }
  float shade = exp(-(sum / 8.0) * 300.0 * uStrength);
  if (depth == 0.0) shade = mix(1.0, shade, uBgOutline);
  gl_FragColor = vec4(base * shade, 1.0);
}`;

export class Compositor {
  constructor(renderer) {
    this.renderer = renderer;
    // Float-Render-Targets brauchen EXT_color_buffer_float (in Chrome/Edge
    // mit WebGL2 praktisch immer vorhanden, auch beim Software-Renderer).
    this.supported = renderer.extensions.has("EXT_color_buffer_float");
    this.target = new THREE.WebGLRenderTarget(1, 1, {
      type: this.supported ? THREE.FloatType : THREE.UnsignedByteType,
      format: THREE.RGBAFormat,
      minFilter: THREE.NearestFilter,
      magFilter: THREE.NearestFilter,
      depthBuffer: true,
    });
    this.material = new THREE.ShaderMaterial({
      uniforms: {
        tColor: { value: this.target.texture },
        uTexel: { value: new THREE.Vector2(1, 1) },
        uEdl: { value: this.supported ? 1 : 0 },
        uStrength: { value: 0.6 },
        uRadius: { value: 1.4 },
        uBgTop: { value: new THREE.Vector3() },
        uBgBottom: { value: new THREE.Vector3() },
        uBgOutline: { value: 1 },
      },
      vertexShader: FULLSCREEN_VS,
      fragmentShader: COMPOSITE_FS,
      depthTest: false,
      depthWrite: false,
    });
    this.scene = new THREE.Scene();
    this.scene.add(new THREE.Mesh(new THREE.PlaneGeometry(2, 2), this.material));
    this.camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1);
    this.setBackground("dark");
  }

  /** Hintergrund passend zum GUI-Modus ("dark" | "light"). */
  setBackground(mode) {
    const bg = BACKGROUNDS[mode] ?? BACKGROUNDS.dark;
    hexToVec3(bg.top, this.material.uniforms.uBgTop.value);
    hexToVec3(bg.bottom, this.material.uniforms.uBgBottom.value);
    this.material.uniforms.uBgOutline.value = bg.outline;
  }

  get width() { return this.target.width; }
  get height() { return this.target.height; }

  set edl(on) { this.material.uniforms.uEdl.value = on && this.supported ? 1 : 0; }

  get edl() { return this.material.uniforms.uEdl.value > 0.5; }

  /** Grösse in Gerätepixeln (Drawing Buffer), nicht CSS-Pixeln. */
  setSize(width, height) {
    this.target.setSize(width, height);
    this.material.uniforms.uTexel.value.set(1 / width, 1 / height);
  }

  render(scene, camera) {
    const r = this.renderer;
    r.setRenderTarget(this.target);
    r.setClearColor(0x000000, 0);
    r.clear();
    r.render(scene, camera);
    r.setRenderTarget(null);
    r.render(this.scene, this.camera);
  }

  dispose() {
    this.target.dispose();
    this.material.dispose();
  }
}
