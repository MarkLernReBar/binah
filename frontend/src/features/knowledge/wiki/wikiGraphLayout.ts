/**
 * Wiki graph layout engine, ported from the demo's ForceGraph (demo:2546-2573).
 *
 * A seeded start, repulsion between every pair, springs along links, a weak pull
 * to the centre, damping, and an alpha that decays by 0.982 per tick. Seeding by
 * node id keeps the layout identical on every load; the simulation never calls
 * `Math.random` or the clock. The view maths (fit, cursor-anchored zoom) live
 * here too so the component only wires pointers.
 */

export const ALPHA_REST = 0.004;
export const ZOOM_MIN = 0.3;
export const ZOOM_MAX = 3.5;

const ALPHA_DECAY = 0.982;
const ALPHA_WARM = 0.08;
const REPEL_REACH_SQ = 250_000;
/**
 * The farthest a node moves in one tick, in world units. The springs and the repulsion are
 * an explicit integrator, and an explicit integrator that is handed one very large force
 * does not recover: it overshoots, the overshoot is the next force, and the layout runs off
 * to coordinates no view can reach. This is a ceiling, not a tuning knob. An ordinary graph
 * stays well under it (a star of forty pages peaks near half of it); a library with one very
 * large hub reaches it only in its first hot ticks, which is the moment it exists for.
 */
export const MAX_STEP = 60;

export type SimNode = {
  id: string;
  x: number;
  y: number;
  vx: number;
  vy: number;
  r: number;
  deg: number;
  /** Set on a folded-population node: the true population its area stands for. */
  count?: number;
};

/**
 * A spring between two nodes. `pullSource` and `pullTarget` are the shares of one spring
 * correction each end takes, see `springShares`.
 */
export type SimLink = {
  source: SimNode;
  target: SimNode;
  pullSource: number;
  pullTarget: number;
  /** Rows this edge stands for, when the payload aggregates a population's links. */
  weight?: number;
};

export type Simulation = {
  nodes: SimNode[];
  links: SimLink[];
  byId: Map<string, SimNode>;
  adjacency: Map<string, Set<string>>;
  alpha: number;
  small: boolean;
  /** Node id held by the pointer; it is never integrated while pinned. */
  pinned: string | null;
  random: () => number;
};

export type View = { x: number; y: number; s: number };

/** FNV-1a seed into a small 32-bit generator (demo:2546). */
export function seededRandom(seed: string): () => number {
  let h = 2166136261;
  for (let index = 0; index < seed.length; index += 1) {
    h ^= seed.charCodeAt(index);
    h = Math.imul(h, 16777619);
  }
  return () => {
    h += 0x6d2b79f5;
    let t = h;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** Disc radius grows with the square root of the link degree (demo:2550). */
export function nodeRadius(degree: number, small: boolean): number {
  return (small ? 2.4 : 2.8) + Math.sqrt(degree) * (small ? 0.9 : 1.25);
}
/**
 * The area a folded-population node stands for, from its true count.
 *
 * A group is one node for thousands of pages, so a degree-sized disc would make it look
 * like an ordinary page and a count-proportional area would swallow the canvas. The area
 * grows with the square root of the count and is clamped, so 120 pages and 20 000 pages are
 * visibly different without either becoming the whole picture.
 */
export function groupNodeArea(count: number): number {
  const clamped = Math.max(1, Math.min(count, 20_000));
  return 220 + Math.sqrt(clamped) * 26;
}

/** The disc radius whose area is `groupNodeArea`. */
export function groupNodeRadius(count: number): number {
  return Math.sqrt(groupNodeArea(count) / Math.PI);
}

/**
 * An edge's stroke width from the rows it stands for. One row is today's width; an
 * aggregated edge grows with the base-10 logarithm of its weight and is capped so a bulk
 * population's edge stays a line rather than a band.
 */
export function edgeWeightWidth(weight: number | undefined): number {
  if (weight === undefined || weight <= 1) return 1;
  return Math.min(1 + Math.log10(weight), 6);
}

/**
 * How a spring's correction is shared between its two ends, from their link degrees.
 *
 * Every spring used to pull both of its ends with its whole force, so a node's stiffness
 * was its degree times the spring constant. The integrator is stable only while that
 * stiffness stays below about 5 (damping 0.62 per tick, constant 0.045), which is a node
 * of ~115 links at full heat. A page that more than a hundred pages link to is routine in
 * a real library: one concept page described 483 organizations, and its 495 springs threw
 * it to coordinates near 1e38 within forty ticks, with every neighbour following, so the
 * canvas drew nothing at all.
 *
 * The end with the fewer links takes the larger share, and the shares always sum to 2, so
 * two nodes of equal degree split a spring evenly and keep exactly the pull they always
 * had. A page that many small pages link to then moves by only a small fraction of each
 * spring, so the stiffness it feels no longer grows with its own degree but with its
 * neighbours'. A mesh of equally busy pages is unchanged by this, and `MAX_STEP` is what
 * guards it.
 */
export function springShares(sourceDegree: number, targetDegree: number): [number, number] {
  const total = sourceDegree + targetDegree;
  return total > 0 ? [(2 * targetDegree) / total, (2 * sourceDegree) / total] : [1, 1];
}

export function createSimulation(
  nodes: ReadonlyArray<{ id: string; count?: number }>,
  links: ReadonlyArray<readonly [string, string, number?]>,
  options: { small?: boolean; cached?: ReadonlyMap<string, { x: number; y: number }> } = {}
): Simulation {
  const small = options.small ?? false;
  const cached = options.cached;
  const warm =
    nodes.length > 0 &&
    nodes.every(node => {
      const at = cached?.get(node.id);
      return at !== undefined && Number.isFinite(at.x) && Number.isFinite(at.y);
    });

  const simNodes: SimNode[] = nodes.map(node => {
    const random = seededRandom(node.id);
    const angle = random() * Math.PI * 2;
    const reach = 40 + random() * 220;
    const cachedAt = cached?.get(node.id);
    // A cached position that is not a finite point is no position: seed the node afresh.
    const known = cachedAt && Number.isFinite(cachedAt.x) && Number.isFinite(cachedAt.y);
    return {
      id: node.id,
      x: known ? cachedAt.x : Math.cos(angle) * reach,
      y: known ? cachedAt.y : Math.sin(angle) * reach,
      vx: 0,
      vy: 0,
      r: node.count !== undefined ? groupNodeRadius(node.count) : nodeRadius(0, small),
      deg: 0,
      ...(node.count !== undefined ? { count: node.count } : {}),
    };
  });
  const byId = new Map(simNodes.map(node => [node.id, node]));

  const simLinks: SimLink[] = [];
  const adjacency = new Map<string, Set<string>>();
  const seen = new Set<string>();
  for (const [from, to, weight] of links) {
    const source = byId.get(from);
    const target = byId.get(to);
    if (!source || !target || source === target) continue;
    const pair = from < to ? `${from}\u0000${to}` : `${to}\u0000${from}`;
    if (seen.has(pair)) continue;
    seen.add(pair);
    simLinks.push({ source, target, pullSource: 1, pullTarget: 1, ...(weight ? { weight } : {}) });
    source.deg += 1;
    target.deg += 1;
    adjacency.set(from, (adjacency.get(from) ?? new Set()).add(to));
    adjacency.set(to, (adjacency.get(to) ?? new Set()).add(from));
  }
  // A group's area stands for its population, so its own degree does not size it.
  for (const node of simNodes)
    node.r = node.count !== undefined ? groupNodeRadius(node.count) : nodeRadius(node.deg, small);
  for (const link of simLinks) {
    [link.pullSource, link.pullTarget] = springShares(link.source.deg, link.target.deg);
  }

  return {
    nodes: simNodes,
    links: simLinks,
    byId,
    adjacency,
    alpha: warm ? ALPHA_WARM : 1,
    small,
    pinned: null,
    random: seededRandom('wiki-graph-jitter'),
  };
}

/** One simulation step (demo:2564-2570). */
export function tick(sim: Simulation): void {
  if (sim.alpha < ALPHA_REST) return;
  const alpha = sim.alpha;
  const repulsion = sim.small ? 1500 : 4200;
  const rest = sim.small ? 72 : 112;
  const { nodes, links } = sim;

  for (let i = 0; i < nodes.length; i += 1) {
    const p = nodes[i];
    for (let j = i + 1; j < nodes.length; j += 1) {
      const q = nodes[j];
      let dx = p.x - q.x;
      let dy = p.y - q.y;
      let d2 = dx * dx + dy * dy;
      if (d2 < 1) {
        dx = sim.random() - 0.5;
        dy = sim.random() - 0.5;
        d2 = 1;
      }
      if (d2 > REPEL_REACH_SQ) continue;
      const force = (repulsion * alpha) / d2;
      const d = Math.sqrt(d2);
      const fx = (dx / d) * force;
      const fy = (dy / d) * force;
      p.vx += fx;
      p.vy += fy;
      q.vx -= fx;
      q.vy -= fy;
    }
  }
  for (const link of links) {
    const dx = link.target.x - link.source.x;
    const dy = link.target.y - link.source.y;
    const d = Math.sqrt(dx * dx + dy * dy) || 1;
    const force = (d - rest) * 0.045 * alpha;
    const fx = (dx / d) * force;
    const fy = (dy / d) * force;
    link.source.vx += fx * link.pullSource;
    link.source.vy += fy * link.pullSource;
    link.target.vx -= fx * link.pullTarget;
    link.target.vy -= fy * link.pullTarget;
  }
  for (const node of nodes) {
    if (node.id === sim.pinned) continue;
    node.vx -= node.x * 0.012 * alpha;
    node.vy -= node.y * 0.012 * alpha;
    node.vx *= 0.62;
    node.vy *= 0.62;
    const speed = Math.hypot(node.vx, node.vy);
    if (speed > MAX_STEP) {
      node.vx = (node.vx / speed) * MAX_STEP;
      node.vy = (node.vy / speed) * MAX_STEP;
    }
    node.x += node.vx;
    node.y += node.vy;
  }
  sim.alpha *= ALPHA_DECAY;
}

/** Run to rest without drawing: reduced motion, warm tests, and cached boots. */
export function settle(sim: Simulation, maxTicks = 1000): void {
  for (let step = 0; step < maxTicks && sim.alpha >= ALPHA_REST; step += 1) tick(sim);
}

export function clampZoom(scale: number): number {
  return Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, scale));
}

/** Fit every node inside the viewport with padding (demo:2562). */
export function fitView(
  sim: Simulation,
  width: number,
  height: number,
  options: { small?: boolean } = {}
): View {
  if (sim.nodes.length === 0) return { x: 0, y: 0, s: 1 };
  const small = options.small ?? sim.small;
  let x0 = Infinity;
  let y0 = Infinity;
  let x1 = -Infinity;
  let y1 = -Infinity;
  for (const node of sim.nodes) {
    x0 = Math.min(x0, node.x);
    y0 = Math.min(y0, node.y);
    x1 = Math.max(x1, node.x);
    y1 = Math.max(y1, node.y);
  }
  const pad = small ? 28 : 64;
  const raw = Math.min(
    (width - pad * 2) / Math.max(80, x1 - x0),
    (height - pad * 2) / Math.max(80, y1 - y0)
  );
  const s = Math.max(ZOOM_MIN, Math.min(small ? 1.4 : 1.9, raw));
  return { s, x: (-(x0 + x1) / 2) * s, y: (-(y0 + y1) / 2) * s };
}

/** Screen point to world point (demo:2572). */
export function toWorld(view: View, width: number, height: number, mx: number, my: number) {
  return { x: (mx - width / 2 - view.x) / view.s, y: (my - height / 2 - view.y) / view.s };
}

/** Zoom about the cursor so the point under it does not move (demo:2583). */
export function zoomAt(
  view: View,
  width: number,
  height: number,
  mx: number,
  my: number,
  factor: number
): View {
  const world = toWorld(view, width, height, mx, my);
  const s = clampZoom(view.s * factor);
  return { s, x: mx - width / 2 - world.x * s, y: my - height / 2 - world.y * s };
}
