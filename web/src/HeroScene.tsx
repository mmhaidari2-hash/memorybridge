import { useEffect, useRef, useState } from "react";
import * as THREE from "three";

/**
 * HeroScene — the owner's mockup hero, in WebGL (three.js).
 *
 * Round 9: the owner compared round 8 with his boxed sample and was
 * right — our scene was too small and sparse. This version closes the
 * gap: a BIG layered MemoryBank vault (largest object in the frame),
 * a THICK curved glass bridge slab with a "MemoryBridge" deck label,
 * FIVE glowing agent nodes, four visible packet-flow paths, a
 * starfield, sprite glows and a ground-glow floor so the canvas
 * actually fills its frame instead of floating in empty dark space.
 *
 * Round 10: denser light-trail field — more packets per path, a fourth
 * upper arc path, more floating data chips, stronger flow-line/glow
 * opacity — the owner still found round 9 "cleaner" than his sample.
 * Counts stay small (58 packets total); perf guards unchanged.
 *
 * Round 11: crisper deck wordmark — 2048px texture, dark glass pill
 * behind the text, sRGB + max anisotropy, larger plane clear of the
 * vault glow; crisp edge lines on every bridge segment, brighter rails,
 * stronger vault mid edges. DPR cap stays at 2 (perf guard).
 *
 * Perf guards (mandatory):
 * - devicePixelRatio capped at 2
 * - rendering pauses when the canvas is offscreen (IntersectionObserver)
 *   and when document.hidden
 * - prefers-reduced-motion renders one static frame only
 * - no postprocessing chain; glow comes from additive sprites
 * - everything disposed on unmount; if WebGL fails, a CSS 3D fallback
 *   renders instead (never a blank hero).
 */

const GLASS = new THREE.Color("#7dd3fc");
const INDIGO = new THREE.Color("#6366f1");
const CYAN = new THREE.Color("#38bdf8");

function glassMaterial(color: THREE.Color, opacity: number): THREE.MeshPhysicalMaterial {
  return new THREE.MeshPhysicalMaterial({
    color,
    transparent: true,
    opacity,
    roughness: 0.12,
    metalness: 0.05,
    clearcoat: 1,
    clearcoatRoughness: 0.15,
    side: THREE.DoubleSide,
    depthWrite: false,
  });
}

function edgeLines(geo: THREE.BufferGeometry, color: number, opacity = 0.9): THREE.LineSegments {
  const edges = new THREE.EdgesGeometry(geo);
  const mat = new THREE.LineBasicMaterial({ color, transparent: true, opacity });
  return new THREE.LineSegments(edges, mat);
}

/** Soft white radial gradient — tinted per use via sprite/plane colour. */
function makeGlowTexture(): THREE.CanvasTexture {
  const c = document.createElement("canvas");
  c.width = 256;
  c.height = 256;
  const ctx = c.getContext("2d");
  if (ctx) {
    const g = ctx.createRadialGradient(128, 128, 0, 128, 128, 128);
    g.addColorStop(0, "rgba(255,255,255,1)");
    g.addColorStop(0.35, "rgba(255,255,255,0.45)");
    g.addColorStop(1, "rgba(255,255,255,0)");
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 256, 256);
  }
  return new THREE.CanvasTexture(c);
}

/** The "MemoryBridge" wordmark painted on the bridge deck, sample-style.
    Round 10 refactor: bigger, crisper canvas (1280px) and a larger plane,
    centred on the deck apex and clear of the vault glow so the wordmark is
    fully legible, never clipped by the vault's light.
    Round 11: 2048px canvas, 200px extra-bold type, a dark glass pill
    painted behind the text so it stays high-contrast on the bright deck,
    sRGB colour space + the GPU's maximum anisotropy — crisp on high-DPI
    screens instead of a soft white blur. */
function makeTextTexture(text: string, maxAnisotropy: number): THREE.CanvasTexture {
  const c = document.createElement("canvas");
  c.width = 2048;
  c.height = 360;
  const ctx = c.getContext("2d");
  if (ctx) {
    ctx.clearRect(0, 0, c.width, c.height);
    ctx.font = "800 200px Inter, 'Segoe UI', system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    const tw = ctx.measureText(text).width;
    // dark glass pill behind the wordmark — the contrast anchor
    const padX = 110;
    const pillW = Math.min(tw + padX * 2, c.width - 40);
    const pillH = 280;
    const pillX = (c.width - pillW) / 2;
    const pillY = (c.height - pillH) / 2;
    const r = 70;
    ctx.beginPath();
    ctx.moveTo(pillX + r, pillY);
    ctx.arcTo(pillX + pillW, pillY, pillX + pillW, pillY + pillH, r);
    ctx.arcTo(pillX + pillW, pillY + pillH, pillX, pillY + pillH, r);
    ctx.arcTo(pillX, pillY + pillH, pillX, pillY, r);
    ctx.arcTo(pillX, pillY, pillX + pillW, pillY, r);
    ctx.closePath();
    ctx.fillStyle = "rgba(6, 9, 19, 0.62)";
    ctx.fill();
    ctx.strokeStyle = "rgba(125, 211, 252, 0.5)";
    ctx.lineWidth = 4;
    ctx.stroke();
    ctx.fillStyle = "#ffffff";
    // dark halo so white text stays legible on the bright glass deck
    ctx.shadowColor = "rgba(6, 9, 19, 0.9)";
    ctx.shadowBlur = 14;
    ctx.fillText(text, c.width / 2, c.height / 2 + 8);
  }
  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.anisotropy = Math.max(8, maxAnisotropy);
  return tex;
}

function CssFallback() {
  return (
    <div className="hero-css3d" aria-label="MemoryBridge: agent nodes send encrypted packets across a glass bridge into the MemoryBank vault">
      <div className="css3d-nodes">
        <span className="css3d-cube c1" />
        <span className="css3d-cube c2" />
        <span className="css3d-cube c3" />
      </div>
      <div className="css3d-bridge">
        <span className="css3d-packet p1" />
        <span className="css3d-packet p2" />
        <span className="css3d-packet p3" />
        <span className="css3d-brand">MemoryBridge</span>
      </div>
      <div className="css3d-vault">
        <span className="css3d-lock" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="34" height="34" fill="none" stroke="#e0f2fe" strokeWidth="1.8" strokeLinecap="round">
            <rect x="5" y="11" width="14" height="9" rx="2" />
            <path d="M8 11V8a4 4 0 0 1 8 0v3" />
          </svg>
        </span>
      </div>
    </div>
  );
}

export default function HeroScene() {
  const mountRef = useRef<HTMLDivElement>(null);
  const [webglFailed, setWebglFailed] = useState(false);
  const pointerRef = useRef({ x: 0, y: 0 });

  useEffect(() => {
    const mount = mountRef.current;
    if (!mount) return;
    const container = mount; // narrowed non-null capture for closures below

    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    let renderer: THREE.WebGLRenderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: "low-power" });
    } catch {
      setWebglFailed(true);
      return;
    }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.setClearColor(0x000000, 0);
    mount.appendChild(renderer.domElement);
    renderer.domElement.setAttribute("aria-hidden", "true");

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(44, 1, 0.1, 100);
    const textures: THREE.Texture[] = [];
    const glowTex = makeGlowTexture();
    textures.push(glowTex);
    const textTex = makeTextTexture("MemoryBridge", renderer.capabilities.getMaxAnisotropy());
    textures.push(textTex);

    const world = new THREE.Group();
    scene.add(world);

    scene.add(new THREE.AmbientLight(0x8fb8ff, 0.7));
    const key = new THREE.DirectionalLight(0xffffff, 1.2);
    key.position.set(-4, 6, 6);
    scene.add(key);
    const vaultLight = new THREE.PointLight(0x38bdf8, 42, 15, 1.8);
    vaultLight.position.set(3.7, 0.9, 1.6);
    scene.add(vaultLight);
    const agentLight = new THREE.PointLight(0x6366f1, 22, 12, 1.8);
    agentLight.position.set(-4.3, 0.9, 1.6);
    scene.add(agentLight);
    const bridgeLight = new THREE.PointLight(0x22d3ee, 14, 10, 1.8);
    bridgeLight.position.set(0, 1.4, 1.4);
    scene.add(bridgeLight);

    // --- glow sprite helper (additive halo, no postprocessing) ---
    function glowSprite(color: number, scale: number, opacity: number, x: number, y: number, z: number): THREE.Sprite {
      const mat = new THREE.SpriteMaterial({
        map: glowTex,
        color,
        transparent: true,
        opacity,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
      });
      const s = new THREE.Sprite(mat);
      s.scale.set(scale, scale, 1);
      s.position.set(x, y, z);
      return s;
    }

    // --- agent nodes: FIVE glowing holographic glass cubes, left ---
    const nodeGeo = new THREE.BoxGeometry(0.85, 0.85, 0.85);
    const nodeSpecs: Array<{ pos: [number, number, number]; size: number; core: THREE.Color }> = [
      { pos: [-4.9, 1.6, -0.2], size: 1.15, core: CYAN },
      { pos: [-4.3, -0.7, 0.7], size: 1.05, core: INDIGO },
      { pos: [-5.1, 0.2, 0.9], size: 0.95, core: CYAN },
      { pos: [-3.3, 2.2, 0.3], size: 0.85, core: INDIGO },
      { pos: [-3.6, -1.5, -0.4], size: 0.9, core: CYAN },
    ];
    const nodes: Array<{ g: THREE.Group; baseY: number; phase: number }> = [];
    nodeSpecs.forEach((spec, i) => {
      const g = new THREE.Group();
      const core = new THREE.Mesh(
        new THREE.BoxGeometry(0.5, 0.5, 0.5),
        new THREE.MeshBasicMaterial({ color: spec.core, transparent: true, opacity: 0.9 }),
      );
      const shell = new THREE.Mesh(nodeGeo, glassMaterial(GLASS, 0.3));
      const edges = edgeLines(nodeGeo, 0x7dd3fc, 0.95);
      const base = new THREE.Mesh(
        new THREE.BoxGeometry(1.05, 0.08, 1.05),
        new THREE.MeshBasicMaterial({ color: 0x1e293b, transparent: true, opacity: 0.9 }),
      );
      base.position.y = -0.55;
      const halo = glowSprite(spec.core === CYAN ? 0x38bdf8 : 0x6366f1, 2.4, 0.4, 0, 0, -0.5);
      g.add(core, shell, edges, base, halo);
      g.position.set(spec.pos[0], spec.pos[1], spec.pos[2]);
      g.scale.setScalar(spec.size);
      world.add(g);
      nodes.push({ g, baseY: spec.pos[1], phase: i * 2.1 });
    });

    // --- the glass bridge: a THICK arched slab, agents -> vault ---
    const bridgeCurve = new THREE.CatmullRomCurve3([
      new THREE.Vector3(-2.6, -0.55, 0),
      new THREE.Vector3(-1.6, 0.15, 0),
      new THREE.Vector3(-0.5, 0.85, 0),
      new THREE.Vector3(0.6, 1.02, 0),
      new THREE.Vector3(1.6, 0.72, 0),
      new THREE.Vector3(2.35, 0.45, 0),
    ]);
    const bridge = new THREE.Group();
    const deckMat = glassMaterial(new THREE.Color("#a5f3fc"), 0.42);
    // Round 12: ONE continuous extruded slab instead of 12 box segments —
    // no visible joints/steps on the arch. The curve lies in the XY plane,
    // so ExtrudeGeometry's Frenet frames map shape-X to the in-plane
    // normal (0.3 slab thickness) and shape-Y to the binormal (1.75 deck
    // width along world Z). A single EdgesGeometry with a 25° threshold
    // keeps only the long rim edges crisp; the 64-step tessellation
    // (~1° per step) stays invisible, so the arch reads as one sleek
    // translucent curve.
    const deckShape = new THREE.Shape();
    deckShape.moveTo(-0.15, -0.875);
    deckShape.lineTo(0.15, -0.875);
    deckShape.lineTo(0.15, 0.875);
    deckShape.lineTo(-0.15, 0.875);
    deckShape.closePath();
    const deckGeo = new THREE.ExtrudeGeometry(deckShape, {
      extrudePath: bridgeCurve,
      steps: 64,
      bevelEnabled: false,
    });
    const deck = new THREE.Mesh(deckGeo, deckMat);
    const deckEdges = new THREE.LineSegments(
      new THREE.EdgesGeometry(deckGeo, 25),
      new THREE.LineBasicMaterial({ color: 0x7dd3fc, transparent: true, opacity: 0.75 }),
    );
    bridge.add(deck, deckEdges);
    // luminous rails along both deck edges
    const railMat = new THREE.MeshBasicMaterial({ color: 0x67e8f9, transparent: true, opacity: 0.85 });
    [-0.82, 0.82].forEach((zOff) => {
      const railCurve = new THREE.CatmullRomCurve3(
        bridgeCurve.points.map((p) => new THREE.Vector3(p.x, p.y + 0.17, p.z + zOff)),
      );
      const rail = new THREE.Mesh(new THREE.TubeGeometry(railCurve, 40, 0.035, 6, false), railMat);
      bridge.add(rail);
    });
    // "MemoryBridge" wordmark painted on the deck at the apex.
    // DoubleSide: the camera sits slightly below the label's height, so a
    // front-only plane would be backface-culled and invisible (round 9 bug).
    // Round 11: larger plane (2048px texture aspect), shifted left of the
    // vault glow so the pill-backed wordmark is crisp and fully unclipped.
    // Round 12: plane aspect EXACTLY matches the 2048×360 texture aspect
    // (4.4 × 360/2048 = 0.7734) — scaleX(1): the wordmark maps 1:1 with
    // zero horizontal stretch.
    // Round 14 — ROOT CAUSE of the stretch the owner still saw: the 1:1
    // mapping above is UV stretch, but the stretch in the render is
    // PERSPECTIVE. The plane lay almost flat (rotation.x = -PI/2 + 0.3,
    // ~17° above horizontal) while the camera looks almost horizontally
    // (y 1.15, lookAt y 0.3, dist ~12 → ~4° below horizontal), so the
    // text-height axis pointed mostly AWAY from the camera: foreshortening
    // compressed letter height to ~sin(21°) ≈ 0.36 of true size while the
    // width stayed ~100%, i.e. letters ~2.8× too wide. Fix: lean the
    // label UP to face the camera (rotation.x = -0.47 rad, ~27° off
    // vertical): the height axis now makes ~67° with the view direction,
    // sin ≈ 0.92, so letters read ~1.09× wide — normal proportions.
    // Re-centred so the bottom edge rests on the deck apex like a leaning
    // sign (bottom edge ≈ y 1.05, z 0.30, deck top ≈ y 1.08 at x -0.15).
    const deckLabel = new THREE.Mesh(
      new THREE.PlaneGeometry(4.4, (4.4 * 360) / 2048),
      new THREE.MeshBasicMaterial({ map: textTex, transparent: true, opacity: 0.98, depthWrite: false, side: THREE.DoubleSide }),
    );
    deckLabel.position.set(-0.15, 1.39, 0.13);
    deckLabel.rotation.set(-0.47, 0, -0.06);
    deckLabel.renderOrder = 3;
    bridge.add(deckLabel);
    // plinth grounding the bridge's agent-side end (it floated in round 8)
    const bridgeBase = new THREE.Mesh(
      new THREE.BoxGeometry(1.7, 0.28, 2.1),
      new THREE.MeshBasicMaterial({ color: 0x0f172a, transparent: true, opacity: 0.95 }),
    );
    bridgeBase.position.set(-2.7, -1.78, 0);
    const bridgeBaseEdges = edgeLines(new THREE.BoxGeometry(1.7, 0.28, 2.1), 0x38bdf8, 0.5);
    bridgeBaseEdges.position.copy(bridgeBase.position);
    bridge.add(bridgeBase, bridgeBaseEdges);
    world.add(bridge);

    // --- MemoryBank vault: the LARGEST object — layered glass cube + padlock ---
    const vault = new THREE.Group();
    const vaultHalo = glowSprite(0x38bdf8, 6.5, 0.5, 0, 0.1, -1.1);
    vault.add(vaultHalo);
    const outerGeo = new THREE.BoxGeometry(3.0, 3.0, 3.0);
    const outer = new THREE.Mesh(outerGeo, glassMaterial(new THREE.Color("#c7d2fe"), 0.22));
    const outerEdges = edgeLines(outerGeo, 0x38bdf8, 1);
    const midGeo = new THREE.BoxGeometry(2.35, 2.35, 2.35);
    const mid = new THREE.Mesh(midGeo, glassMaterial(INDIGO, 0.3));
    const midEdges = edgeLines(midGeo, 0x818cf8, 0.75); /* Round 11: crisper vault edges */
    const core = new THREE.Mesh(
      new THREE.BoxGeometry(1.25, 1.25, 1.25),
      new THREE.MeshBasicMaterial({ color: 0x22d3ee, transparent: true, opacity: 0.8 }),
    );
    // glowing ring on the vault face, sample-style
    const ring = new THREE.Mesh(
      new THREE.TorusGeometry(0.72, 0.05, 12, 48),
      new THREE.MeshBasicMaterial({ color: 0x67e8f9 }),
    );
    ring.position.set(0, 0.05, 1.53);
    // padlock glow on the vault face: shackle (torus) + body (box)
    const lock = new THREE.Group();
    const shackle = new THREE.Mesh(
      new THREE.TorusGeometry(0.34, 0.07, 10, 24, Math.PI),
      new THREE.MeshBasicMaterial({ color: 0xe0f2fe }),
    );
    shackle.position.y = 0.3;
    const lockBody = new THREE.Mesh(
      new THREE.BoxGeometry(0.66, 0.55, 0.12),
      new THREE.MeshBasicMaterial({ color: 0xe0f2fe, transparent: true, opacity: 0.95 }),
    );
    const keyhole = new THREE.Mesh(
      new THREE.CircleGeometry(0.07, 16),
      new THREE.MeshBasicMaterial({ color: 0x060913 }),
    );
    keyhole.position.set(0, -0.02, 0.07);
    lock.add(shackle, lockBody, keyhole);
    lock.position.set(0, 0.05, 1.56);
    // dark plinth under the vault, sample-style
    const plinth = new THREE.Mesh(
      new THREE.BoxGeometry(3.4, 0.22, 3.4),
      new THREE.MeshBasicMaterial({ color: 0x0f172a, transparent: true, opacity: 0.95 }),
    );
    plinth.position.y = -1.62;
    const plinthEdges = edgeLines(new THREE.BoxGeometry(3.4, 0.22, 3.4), 0x38bdf8, 0.6);
    plinthEdges.position.y = -1.62;
    vault.add(outer, outerEdges, mid, midEdges, core, ring, lock, plinth, plinthEdges);
    vault.position.set(3.7, 0.6, 0);
    world.add(vault);

    // --- encrypted packets: luminous dots + glow, on four flow paths ---
    const packetGeo = new THREE.SphereGeometry(0.075, 10, 10);
    const packetMatCyan = new THREE.MeshBasicMaterial({ color: 0x67e8f9 });
    const packetMatIndigo = new THREE.MeshBasicMaterial({ color: 0xa5b4fc });
    const glowMatCyan = new THREE.SpriteMaterial({
      map: glowTex, color: 0x38bdf8, transparent: true, opacity: 0.9,
      blending: THREE.AdditiveBlending, depthWrite: false,
    });
    const glowMatIndigo = new THREE.SpriteMaterial({
      map: glowTex, color: 0x818cf8, transparent: true, opacity: 0.9,
      blending: THREE.AdditiveBlending, depthWrite: false,
    });
    const paths: Array<{ curve: THREE.CatmullRomCurve3; count: number; mat: THREE.MeshBasicMaterial; glow: THREE.SpriteMaterial; speed: number }> = [
      {
        curve: new THREE.CatmullRomCurve3([
          new THREE.Vector3(-4.7, 1.35, 0.2),
          new THREE.Vector3(-3.2, 0.5, 0.3),
          new THREE.Vector3(-1.4, 0.6, 0.1),
          new THREE.Vector3(0, 1.12, 0),
          new THREE.Vector3(1.5, 0.85, -0.1),
          new THREE.Vector3(2.25, 0.6, 0.15),
        ]),
        count: 26, mat: packetMatCyan, glow: glowMatCyan, speed: 0.09,
      },
      {
        curve: new THREE.CatmullRomCurve3([
          new THREE.Vector3(-4.1, -1.15, 0.5),
          new THREE.Vector3(-2.2, -0.95, 0.4),
          new THREE.Vector3(-0.2, -0.55, 0.2),
          new THREE.Vector3(1.4, -0.2, 0.1),
          new THREE.Vector3(2.2, 0.0, 0.2),
        ]),
        count: 14, mat: packetMatIndigo, glow: glowMatIndigo, speed: 0.07,
      },
      {
        curve: new THREE.CatmullRomCurve3([
          new THREE.Vector3(-5.0, 0.35, 0.6),
          new THREE.Vector3(-4.0, 0.45, 0.4),
          new THREE.Vector3(-3.2, 0.5, 0.3),
        ]),
        count: 8, mat: packetMatIndigo, glow: glowMatIndigo, speed: 0.08,
      },
      {
        // Round 10: second upper arc — a parallel trail from the top node
        // to the vault face, for depth and a denser trail field.
        curve: new THREE.CatmullRomCurve3([
          new THREE.Vector3(-3.4, 2.15, 0.5),
          new THREE.Vector3(-1.6, 2.25, 0.3),
          new THREE.Vector3(0.4, 1.95, 0.1),
          new THREE.Vector3(1.6, 1.45, 0.1),
          new THREE.Vector3(2.3, 1.05, 0.15),
        ]),
        count: 10, mat: packetMatCyan, glow: glowMatCyan, speed: 0.08,
      },
    ];
    const packets: Array<{ mesh: THREE.Mesh; sprite: THREE.Sprite; path: (typeof paths)[number]; offset: number }> = [];
    paths.forEach((path) => {
      const flowLine = new THREE.Line(
        new THREE.BufferGeometry().setFromPoints(path.curve.getPoints(60)),
        new THREE.LineBasicMaterial({ color: path.mat === packetMatCyan ? 0x38bdf8 : 0x6366f1, transparent: true, opacity: 0.5 }),
      );
      world.add(flowLine);
      for (let i = 0; i < path.count; i += 1) {
        const mesh = new THREE.Mesh(packetGeo, path.mat);
        const sprite = new THREE.Sprite(path.glow);
        sprite.scale.set(0.62, 0.62, 1);
        world.add(mesh, sprite);
        packets.push({ mesh, sprite, path, offset: i / path.count });
      }
    });

    // --- floating data chips along the bridge, sample-style ---
    const chipGeo = new THREE.BoxGeometry(0.13, 0.13, 0.13);
    const chipMat = new THREE.MeshBasicMaterial({ color: 0x67e8f9, transparent: true, opacity: 0.85 });
    const chips: Array<{ m: THREE.Mesh; base: THREE.Vector3; phase: number }> = [];
    const mainCurve = paths[0].curve;
    for (let i = 0; i < 16; i += 1) {
      const u = (i + 0.5) / 16;
      const p = mainCurve.getPointAt(u);
      const chip = new THREE.Mesh(chipGeo, chipMat);
      const base = new THREE.Vector3(
        p.x + (Math.sin(i * 7.3) * 0.35),
        p.y + 0.45 + Math.cos(i * 5.1) * 0.25,
        p.z + (i % 2 === 0 ? 0.55 : -0.55),
      );
      chip.position.copy(base);
      chip.rotation.set(i, i * 0.7, 0);
      world.add(chip);
      chips.push({ m: chip, base, phase: i * 1.3 });
    }

    // --- starfield: dense faint points so the frame never reads empty ---
    const starCount = 600;
    const starPos = new Float32Array(starCount * 3);
    for (let i = 0; i < starCount; i += 1) {
      starPos[i * 3] = -9 + Math.random() * 18;
      starPos[i * 3 + 1] = -3 + Math.random() * 8;
      starPos[i * 3 + 2] = -5 + Math.random() * 6;
    }
    const starGeo = new THREE.BufferGeometry();
    starGeo.setAttribute("position", new THREE.BufferAttribute(starPos, 3));
    const stars = new THREE.Points(starGeo, new THREE.PointsMaterial({
      color: 0x93c5fd, size: 0.07, transparent: true, opacity: 0.75,
      blending: THREE.AdditiveBlending, depthWrite: false, sizeAttenuation: true,
    }));
    world.add(stars);

    // --- faint architectural grid floor + ground glows ---
    const grid = new THREE.GridHelper(18, 36, 0x2a5a8f, 0x102a4a);
    (grid.material as THREE.Material).transparent = true;
    (grid.material as THREE.Material).opacity = 0.5;
    grid.position.y = -1.9;
    world.add(grid);
    function groundGlow(color: number, w: number, d: number, opacity: number, x: number, z: number): THREE.Mesh {
      const m = new THREE.Mesh(
        new THREE.PlaneGeometry(w, d),
        new THREE.MeshBasicMaterial({
          map: glowTex, color, transparent: true, opacity,
          blending: THREE.AdditiveBlending, depthWrite: false,
        }),
      );
      m.rotation.x = -Math.PI / 2;
      m.position.set(x, -1.88, z);
      return m;
    }
    world.add(groundGlow(0x38bdf8, 8, 4.5, 0.4, 3.2, 0));
    world.add(groundGlow(0x6366f1, 6, 3.5, 0.3, -4.2, 0));

    const clock = new THREE.Clock();
    let raf = 0;
    let visible = true;
    let disposed = false;
    let targetRX = 0;
    let targetRY = 0;

    function renderFrame() {
      const t = clock.getElapsedTime();
      const scroll = window.scrollY || 0;
      const scrollTilt = Math.min(scroll / 900, 1) * 0.35;

      world.rotation.y += (targetRY + Math.sin(t * 0.12) * 0.12 + scrollTilt * 0.4 - world.rotation.y) * 0.06;
      world.rotation.x += (targetRX - scrollTilt * 0.25 - world.rotation.x) * 0.06;
      nodes.forEach((n, i) => {
        n.g.position.y = n.baseY + Math.sin(t * 0.9 + n.phase) * 0.07;
        n.g.rotation.y = t * 0.25 + i;
      });
      vault.rotation.y = Math.sin(t * 0.2) * 0.08;
      core.scale.setScalar(1 + Math.sin(t * 1.6) * 0.05);
      vaultLight.intensity = 40 + Math.sin(t * 1.6) * 6;
      stars.rotation.y = t * 0.008;
      chips.forEach((c) => {
        c.m.position.y = c.base.y + Math.sin(t * 0.8 + c.phase) * 0.08;
        c.m.rotation.y += 0.004;
        c.m.rotation.x += 0.002;
      });
      packets.forEach((p) => {
        const u = ((t * p.path.speed + p.offset) % 1 + 1) % 1;
        const pos = p.path.curve.getPointAt(u);
        p.mesh.position.copy(pos);
        p.sprite.position.copy(pos);
        const s = 0.7 + 0.6 * Math.sin(u * Math.PI);
        p.mesh.scale.setScalar(s);
      });
      renderer.render(scene, camera);
    }

    function loop() {
      if (disposed) return;
      if (!visible || document.hidden) {
        // Paused; restarted by observer/visibility. Clear raf first:
        // this callback has already fired, so leaving its id in `raf`
        // would make start() believe a frame is still pending and
        // never restart the loop.
        raf = 0;
        return;
      }
      renderFrame();
      raf = requestAnimationFrame(loop);
    }

    function start() {
      // Reduced motion means one static frame, full stop: the
      // observer/visibility handlers call start() on every scroll or
      // tab switch, and without this guard they would start the
      // animation loop for exactly the users who asked not to have it.
      if (raf || disposed || reduced) return;
      raf = requestAnimationFrame(loop);
    }
    function stop() {
      if (raf) cancelAnimationFrame(raf);
      raf = 0;
    }

    // Fit the whole scene (x -5.7..5.3, y -2.2..2.9) into the frame at any aspect.
    function resize() {
      const w = container.clientWidth || 1;
      const h = container.clientHeight || 1;
      const aspect = w / h;
      camera.aspect = aspect;
      const halfFov = THREE.MathUtils.degToRad(camera.fov / 2);
      const dist =
        Math.max(2.6 / Math.tan(halfFov), 5.5 / (Math.tan(halfFov) * aspect)) * 1.03;
      camera.position.set(-0.2, 1.15, dist);
      camera.lookAt(0, 0.3, 0);
      camera.updateProjectionMatrix();
      renderer.setSize(w, h, false);
      // setSize clears the canvas; in reduced-motion mode there is no
      // loop to repaint it, so redraw the one static frame.
      if (reduced) renderFrame();
    }

    function onPointer(e: PointerEvent) {
      const rect = container.getBoundingClientRect();
      const px = (e.clientX - rect.left) / rect.width - 0.5;
      const py = (e.clientY - rect.top) / rect.height - 0.5;
      targetRY = px * 0.35;
      targetRX = -py * 0.18;
      pointerRef.current = { x: px, y: py };
    }
    function onPointerLeave() {
      targetRY = 0;
      targetRX = 0;
    }
    function onVisibility() {
      if (document.hidden) stop();
      else if (visible) start();
    }

    const io = new IntersectionObserver(
      ([entry]) => {
        visible = entry.isIntersecting;
        if (visible && !document.hidden) start();
        else stop();
      },
      { threshold: 0.02 },
    );
    io.observe(mount);
    const ro = new ResizeObserver(resize);
    ro.observe(mount);
    document.addEventListener("visibilitychange", onVisibility);
    mount.addEventListener("pointermove", onPointer);
    mount.addEventListener("pointerleave", onPointerLeave);
    resize();

    if (reduced) {
      // One static frame only — no animation loop.
      renderFrame();
    } else {
      start();
    }

    return () => {
      disposed = true;
      stop();
      io.disconnect();
      ro.disconnect();
      document.removeEventListener("visibilitychange", onVisibility);
      mount.removeEventListener("pointermove", onPointer);
      mount.removeEventListener("pointerleave", onPointerLeave);
      scene.traverse((obj) => {
        if (obj instanceof THREE.Mesh || obj instanceof THREE.Line || obj instanceof THREE.LineSegments || obj instanceof THREE.Points || obj instanceof THREE.Sprite) {
          obj.geometry.dispose();
          const mat = obj.material as THREE.Material | THREE.Material[];
          (Array.isArray(mat) ? mat : [mat]).forEach((m) => m.dispose());
        }
      });
      textures.forEach((tx) => tx.dispose());
      renderer.dispose();
      if (renderer.domElement.parentElement === container) container.removeChild(renderer.domElement);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <div ref={mountRef} className="hero-canvas" role="img" aria-label="AI agent nodes send encrypted packets across a glass bridge into the glowing MemoryBank vault">
      {webglFailed ? <CssFallback /> : null}
    </div>
  );
}
