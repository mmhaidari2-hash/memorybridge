import { useEffect, useRef, useState } from "react";
import * as THREE from "three";

/**
 * HeroScene — the owner's mockup hero, in WebGL (three.js).
 *
 * Holographic AI-agent node cubes on the left send luminous encrypted
 * packets across a translucent crystalline glass bridge into a glowing
 * layered MemoryBank vault cube (padlock glow) on the right.
 *
 * Perf guards (mandatory):
 * - devicePixelRatio capped at 2
 * - rendering pauses when the canvas is offscreen (IntersectionObserver)
 *   and when document.hidden
 * - prefers-reduced-motion renders one static frame only
 * - few dozen meshes max, no postprocessing chain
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
    const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 100);
    camera.position.set(0, 1.6, 11.5);
    camera.lookAt(0.6, 0.1, 0);

    const world = new THREE.Group();
    scene.add(world);

    scene.add(new THREE.AmbientLight(0x8fb8ff, 0.55));
    const key = new THREE.DirectionalLight(0xffffff, 1.1);
    key.position.set(-4, 6, 6);
    scene.add(key);
    const vaultLight = new THREE.PointLight(0x38bdf8, 30, 12, 1.8);
    vaultLight.position.set(3.4, 0.4, 1.2);
    scene.add(vaultLight);
    const agentLight = new THREE.PointLight(0x6366f1, 14, 10, 1.8);
    agentLight.position.set(-3.4, 0.6, 1.2);
    scene.add(agentLight);

    // --- agent nodes: three small holographic glass cubes, left ---
    const nodeGeo = new THREE.BoxGeometry(0.85, 0.85, 0.85);
    const nodePositions: Array<[number, number, number]> = [
      [-3.6, 0.9, -0.4],
      [-3.0, -0.7, 0.5],
      [-4.1, -0.1, 0.9],
    ];
    const nodes: THREE.Group[] = [];
    nodePositions.forEach(([x, y, z], i) => {
      const g = new THREE.Group();
      const core = new THREE.Mesh(
        new THREE.BoxGeometry(0.5, 0.5, 0.5),
        new THREE.MeshBasicMaterial({ color: i === 1 ? INDIGO : CYAN, transparent: true, opacity: 0.85 }),
      );
      const shell = new THREE.Mesh(nodeGeo, glassMaterial(GLASS, 0.28));
      const edges = edgeLines(nodeGeo, 0x7dd3fc, 0.95);
      const base = new THREE.Mesh(
        new THREE.BoxGeometry(1.05, 0.08, 1.05),
        new THREE.MeshBasicMaterial({ color: 0x1e293b, transparent: true, opacity: 0.9 }),
      );
      base.position.y = -0.55;
      g.add(core, shell, edges, base);
      g.position.set(x, y, z);
      g.userData.phase = i * 2.1;
      world.add(g);
      nodes.push(g);
    });

    // --- the glass bridge: an arched translucent slab, agents -> vault ---
    const bridge = new THREE.Group();
    const deckMat = glassMaterial(new THREE.Color("#a5f3fc"), 0.4);
    const rampGeo = new THREE.BoxGeometry(2.6, 0.16, 1.15);
    const leftRamp = new THREE.Mesh(rampGeo, deckMat);
    leftRamp.position.set(-1.35, -0.35, 0);
    leftRamp.rotation.z = 0.42;
    const deck = new THREE.Mesh(new THREE.BoxGeometry(2.4, 0.16, 1.15), deckMat);
    deck.position.set(0.55, 0.62, 0);
    const rightRamp = new THREE.Mesh(rampGeo, deckMat);
    rightRamp.position.set(2.3, -0.1, 0);
    rightRamp.rotation.z = -0.5;
    const deckEdge = edgeLines(new THREE.BoxGeometry(2.4, 0.16, 1.15), 0x67e8f9, 0.7);
    deckEdge.position.copy(deck.position);
    const railMat = new THREE.MeshBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.5 });
    const rail = new THREE.Mesh(new THREE.BoxGeometry(6.4, 0.03, 0.03), railMat);
    rail.position.set(0.45, 0.78, -0.55);
    bridge.add(leftRamp, deck, rightRamp, deckEdge, rail);
    world.add(bridge);

    // --- MemoryBank vault: layered glass cube + glowing core + padlock ---
    const vault = new THREE.Group();
    const outerGeo = new THREE.BoxGeometry(2.1, 2.1, 2.1);
    const outer = new THREE.Mesh(outerGeo, glassMaterial(new THREE.Color("#c7d2fe"), 0.22));
    const outerEdges = edgeLines(outerGeo, 0x38bdf8, 1);
    const midGeo = new THREE.BoxGeometry(1.55, 1.55, 1.55);
    const mid = new THREE.Mesh(midGeo, glassMaterial(INDIGO, 0.3));
    const core = new THREE.Mesh(
      new THREE.BoxGeometry(0.95, 0.95, 0.95),
      new THREE.MeshBasicMaterial({ color: 0x22d3ee, transparent: true, opacity: 0.9 }),
    );
    // padlock glow on the vault face: shackle (torus) + body (box)
    const lock = new THREE.Group();
    const shackle = new THREE.Mesh(
      new THREE.TorusGeometry(0.22, 0.055, 10, 24, Math.PI),
      new THREE.MeshBasicMaterial({ color: 0xe0f2fe }),
    );
    shackle.position.y = 0.18;
    const lockBody = new THREE.Mesh(
      new THREE.BoxGeometry(0.42, 0.36, 0.1),
      new THREE.MeshBasicMaterial({ color: 0xe0f2fe, transparent: true, opacity: 0.95 }),
    );
    const keyhole = new THREE.Mesh(
      new THREE.CircleGeometry(0.045, 16),
      new THREE.MeshBasicMaterial({ color: 0x060913 }),
    );
    keyhole.position.set(0, -0.02, 0.06);
    lock.add(shackle, lockBody, keyhole);
    lock.position.set(0, 0.05, 1.12);
    vault.add(outer, outerEdges, mid, core, lock);
    vault.position.set(3.6, 0.35, 0);
    world.add(vault);

    // --- encrypted packets: luminous dots flowing agents -> vault ---
    const path = new THREE.CatmullRomCurve3([
      new THREE.Vector3(-3.4, 0.5, 0.6),
      new THREE.Vector3(-1.8, -0.1, 0.3),
      new THREE.Vector3(0.2, 0.72, 0),
      new THREE.Vector3(1.9, 0.45, -0.2),
      new THREE.Vector3(2.9, 0.35, 0.4),
    ]);
    const packetGeo = new THREE.SphereGeometry(0.07, 10, 10);
    const packetMat = new THREE.MeshBasicMaterial({ color: 0x67e8f9 });
    const packets: THREE.Mesh[] = [];
    for (let i = 0; i < 9; i += 1) {
      const p = new THREE.Mesh(packetGeo, packetMat);
      p.userData.offset = i / 9;
      world.add(p);
      packets.push(p);
    }
    // faint flow line along the path
    const flowLine = new THREE.Line(
      new THREE.BufferGeometry().setFromPoints(path.getPoints(60)),
      new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.35 }),
    );
    world.add(flowLine);

    // --- faint architectural grid floor ---
    const grid = new THREE.GridHelper(14, 28, 0x1e3a5f, 0x0f1e33);
    (grid.material as THREE.Material).transparent = true;
    (grid.material as THREE.Material).opacity = 0.35;
    grid.position.y = -1.7;
    world.add(grid);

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
        n.position.y += Math.sin(t * 0.9 + n.userData.phase as number) * 0.0012;
        n.rotation.y = t * 0.25 + i;
      });
      vault.rotation.y = Math.sin(t * 0.2) * 0.08;
      core.scale.setScalar(1 + Math.sin(t * 1.6) * 0.05);
      vaultLight.intensity = 28 + Math.sin(t * 1.6) * 5;
      packets.forEach((p) => {
        const u = ((t * 0.09 + (p.userData.offset as number)) % 1 + 1) % 1;
        const pos = path.getPointAt(u);
        p.position.copy(pos);
        const s = 0.7 + 0.6 * Math.sin(u * Math.PI);
        p.scale.setScalar(s);
      });
      renderer.render(scene, camera);
    }

    function loop() {
      if (disposed) return;
      if (!visible || document.hidden) return; // paused; restarted by observer/visibility
      renderFrame();
      raf = requestAnimationFrame(loop);
    }

    function start() {
      if (raf) return;
      raf = requestAnimationFrame(loop);
    }
    function stop() {
      if (raf) cancelAnimationFrame(raf);
      raf = 0;
    }

    function resize() {
      const w = container.clientWidth || 1;
      const h = container.clientHeight || 1;
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h, false);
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
        if (obj instanceof THREE.Mesh || obj instanceof THREE.Line || obj instanceof THREE.LineSegments) {
          obj.geometry.dispose();
          const mat = obj.material as THREE.Material | THREE.Material[];
          (Array.isArray(mat) ? mat : [mat]).forEach((m) => m.dispose());
        }
      });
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
