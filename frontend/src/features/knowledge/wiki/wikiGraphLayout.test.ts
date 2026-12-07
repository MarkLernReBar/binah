/**
 * The Wiki graph layout engine, ported from the demo's ForceGraph
 * (demo:2546-2573): seeded start, repulsion + link springs + centering, damping,
 * alpha decay, cursor-anchored zoom and fit. Pure: no DOM, no clock.
 */
import { describe, expect, it } from 'vitest';
import {
  ALPHA_REST,
  MAX_STEP,
  clampZoom,
  createSimulation,
  edgeWeightWidth,
  fitView,
  groupNodeArea,
  groupNodeRadius,
  nodeRadius,
  seededRandom,
  settle,
  springShares,
  tick,
  toWorld,
  zoomAt,
  type Simulation,
} from './wikiGraphLayout';

const ids = (count: number, prefix = 'n') =>
  Array.from({ length: count }, (_, index) => ({ id: `${prefix}${index}`, deg: 0 }));

function distance(sim: Simulation, a: string, b: string): number {
  const first = sim.byId.get(a);
  const second = sim.byId.get(b);
  if (!first || !second) throw new Error('unknown node');
  return Math.hypot(first.x - second.x, first.y - second.y);
}

describe('seededRandom', () => {
  it('replays the same stream for the same seed and differs across seeds', () => {
    const first = seededRandom('entity-acme');
    const again = seededRandom('entity-acme');
    const other = seededRandom('entity-globex');
    const stream = [first(), first(), first()];
    expect([again(), again(), again()]).toEqual(stream);
    expect([other(), other(), other()]).not.toEqual(stream);
    for (const value of stream) {
      expect(value).toBeGreaterThanOrEqual(0);
      expect(value).toBeLessThan(1);
    }
  });
});

describe('nodeRadius', () => {
  it('grows with the square root of the link degree (demo:2550)', () => {
    expect(nodeRadius(0, false)).toBeCloseTo(2.8);
    expect(nodeRadius(4, false)).toBeCloseTo(2.8 + 2 * 1.25);
    expect(nodeRadius(4, true)).toBeCloseTo(2.4 + 2 * 0.9);
  });
});

describe('groupNodeArea', () => {
  it('grows with the square root of the population and clamps at both ends', () => {
    // A group stands for a population, so its area grows sub-linearly and is clamped:
    // 120 pages and 20 000 pages read differently without either swallowing the canvas.
    expect(groupNodeArea(1)).toBeCloseTo(220 + 26);
    expect(groupNodeArea(4)).toBeCloseTo(220 + 2 * 26);
    expect(groupNodeArea(120)).toBeLessThan(groupNodeArea(1200));
    expect(groupNodeArea(20_000)).toBeCloseTo(220 + Math.sqrt(20_000) * 26);
    expect(groupNodeArea(50_000)).toBe(groupNodeArea(20_000));
    expect(groupNodeArea(0)).toBe(groupNodeArea(1));
    expect(groupNodeRadius(400)).toBeCloseTo(Math.sqrt(groupNodeArea(400) / Math.PI));
  });
});

describe('edgeWeightWidth', () => {
  it('keeps one row at today’s width and grows with the base-10 log of an aggregate', () => {
    expect(edgeWeightWidth(undefined)).toBe(1);
    expect(edgeWeightWidth(1)).toBe(1);
    expect(edgeWeightWidth(100)).toBeCloseTo(3);
    expect(edgeWeightWidth(5657)).toBeCloseTo(1 + Math.log10(5657));
    // Capped so a bulk population's edge stays a line rather than a band.
    expect(edgeWeightWidth(1_000_000)).toBe(6);
  });
});

describe('createSimulation', () => {
  it('keeps a group’s radius fixed by its population, never by its degree', () => {
    const sim = createSimulation(
      [{ id: 'group:projection:company', count: 5657 }, { id: 'n1' }, { id: 'n2' }],
      [
        ['group:projection:company', 'n1'],
        ['group:projection:company', 'n2'],
      ]
    );
    const group = sim.byId.get('group:projection:company');
    expect(group?.deg).toBe(2);
    expect(group?.r).toBeCloseTo(groupNodeRadius(5657));
    expect(group?.r).not.toBeCloseTo(nodeRadius(2, false));
  });

  it('carries an aggregated edge’s weight into the simulation', () => {
    const sim = createSimulation(
      [{ id: 'a' }, { id: 'b' }],
      [['a', 'b', 5657]]
    );
    expect(sim.links).toHaveLength(1);
    expect(sim.links[0].weight).toBe(5657);
  });

  it('starts every node on its seeded ring position and is reproducible', () => {
    const first = createSimulation(ids(6), []);
    const second = createSimulation(ids(6), []);
    expect(first.nodes.map(node => [node.x, node.y])).toEqual(
      second.nodes.map(node => [node.x, node.y])
    );
    for (const node of first.nodes) {
      const ring = Math.hypot(node.x, node.y);
      expect(ring).toBeGreaterThanOrEqual(40);
      expect(ring).toBeLessThanOrEqual(260);
    }
    expect(first.alpha).toBe(1);
  });

  it('boots warm from cached positions at a low alpha', () => {
    const cached = new Map([
      ['n0', { x: 10, y: 20 }],
      ['n1', { x: -30, y: 5 }],
    ]);
    const sim = createSimulation(ids(2), [], { cached });
    expect(sim.alpha).toBeCloseTo(0.08);
    expect(sim.byId.get('n0')).toMatchObject({ x: 10, y: 20 });
  });

  it('only counts a cache hit when every node is cached', () => {
    const cached = new Map([['n0', { x: 10, y: 20 }]]);
    expect(createSimulation(ids(2), [], { cached }).alpha).toBe(1);
  });

  it('derives degree and adjacency from the links and drops dangling links', () => {
    const sim = createSimulation(ids(3), [
      ['n0', 'n1'],
      ['n0', 'n2'],
      ['n0', 'missing'],
    ]);
    expect(sim.byId.get('n0')?.deg).toBe(2);
    expect(sim.links).toHaveLength(2);
    expect([...(sim.adjacency.get('n0') ?? [])].sort()).toEqual(['n1', 'n2']);
    expect(sim.byId.get('n0')?.r).toBeCloseTo(nodeRadius(2, false));
  });
});

describe('tick and settle', () => {
  it('decays alpha by 0.982 per tick and rests below the floor', () => {
    const sim = createSimulation(ids(4), [['n0', 'n1']]);
    tick(sim);
    expect(sim.alpha).toBeCloseTo(0.982);
    settle(sim);
    expect(sim.alpha).toBeLessThan(ALPHA_REST);
    const before = sim.nodes.map(node => [node.x, node.y]);
    tick(sim);
    expect(sim.nodes.map(node => [node.x, node.y])).toEqual(before);
  });

  it('holds a linked pair near the spring length and keeps every other pair apart', () => {
    const sim = createSimulation(ids(4), [['n0', 'n1']]);
    settle(sim);
    expect(Math.abs(distance(sim, 'n0', 'n1') - 112)).toBeLessThan(25);
    for (const [a, b] of [
      ['n0', 'n2'],
      ['n0', 'n3'],
      ['n1', 'n2'],
      ['n1', 'n3'],
      ['n2', 'n3'],
    ]) {
      expect(distance(sim, a, b)).toBeGreaterThan(40);
    }
  });

  it('settles to the same layout on every run', () => {
    const run = () => {
      const sim = createSimulation(ids(8), [
        ['n0', 'n1'],
        ['n1', 'n2'],
        ['n3', 'n4'],
      ]);
      settle(sim);
      return sim.nodes.map(node => [Math.round(node.x * 100), Math.round(node.y * 100)]);
    };
    expect(run()).toEqual(run());
  });

  it('leaves a pinned node where it is while the others move', () => {
    const sim = createSimulation(ids(3), [['n0', 'n1']]);
    const pinned = sim.byId.get('n0');
    if (!pinned) throw new Error('missing node');
    sim.pinned = 'n0';
    const at = { x: pinned.x, y: pinned.y };
    for (let step = 0; step < 20; step += 1) tick(sim);
    // Forces still act on velocity, but a pinned node is never integrated.
    expect({ x: pinned.x, y: pinned.y }).toEqual(at);
  });
});

describe('view maths', () => {
  const W = 800;
  const H = 600;

  it('fits the layout inside the padded viewport and centres it', () => {
    const sim = createSimulation(ids(5), [['n0', 'n1']]);
    settle(sim);
    const view = fitView(sim, W, H, { small: false });
    expect(view.s).toBeGreaterThanOrEqual(0.3);
    expect(view.s).toBeLessThanOrEqual(1.9);
    const xs = sim.nodes.map(node => node.x * view.s + view.x + W / 2);
    const ys = sim.nodes.map(node => node.y * view.s + view.y + H / 2);
    expect(Math.min(...xs)).toBeGreaterThanOrEqual(63);
    expect(Math.max(...xs)).toBeLessThanOrEqual(W - 63);
    expect(Math.min(...ys)).toBeGreaterThanOrEqual(63);
    expect(Math.max(...ys)).toBeLessThanOrEqual(H - 63);
  });

  it('keeps the world point under the cursor fixed while zooming', () => {
    const view = { x: 12, y: -8, s: 1 };
    const cursor = { mx: 500, my: 220 };
    const before = toWorld(view, W, H, cursor.mx, cursor.my);
    const next = zoomAt(view, W, H, cursor.mx, cursor.my, 1.12);
    const after = toWorld(next, W, H, cursor.mx, cursor.my);
    expect(next.s).toBeCloseTo(1.12);
    expect(after.x).toBeCloseTo(before.x);
    expect(after.y).toBeCloseTo(before.y);
  });

  it('clamps zoom to 0.3-3.5', () => {
    expect(clampZoom(0.01)).toBe(0.3);
    expect(clampZoom(99)).toBe(3.5);
    expect(clampZoom(1.7)).toBe(1.7);
    expect(zoomAt({ x: 0, y: 0, s: 3.4 }, W, H, 0, 0, 1.12).s).toBe(3.5);
  });
});

/**
 * The shape of the library the staging Brain served: one concept page that 483 organizations
 * are `described_by`, five more concepts, and eleven source documents each linked to every
 * concept. A page that hundreds of pages link to is routine in a real library, and the
 * layout used to throw it, and everything linked to it, out to coordinates near 1e38, so the
 * canvas drew nothing while the page counted 500 pages and 555 links.
 */
function hubLibrary(organizations = 483) {
  const nodes = [
    { id: 'tam-definition' },
    ...Array.from({ length: 5 }, (_, index) => ({ id: `concept-${index}` })),
    ...Array.from({ length: 11 }, (_, index) => ({ id: `document-${index}` })),
    ...Array.from({ length: organizations }, (_, index) => ({ id: `organization-${index}` })),
  ];
  const links: Array<readonly [string, string]> = [];
  for (let index = 0; index < organizations; index += 1)
    links.push([`organization-${index}`, 'tam-definition']);
  const concepts = [
    'tam-definition',
    ...Array.from({ length: 5 }, (_, index) => `concept-${index}`),
  ];
  for (const concept of concepts)
    for (let index = 0; index < 11; index += 1) links.push([concept, `document-${index}`]);
  return { nodes, links };
}

const extent = (sim: Simulation) =>
  Math.max(...sim.nodes.flatMap(node => [Math.abs(node.x), Math.abs(node.y)]));

describe('a page that hundreds of pages link to', () => {
  it('settles with every node on a finite, reachable coordinate', () => {
    const { nodes, links } = hubLibrary();
    const sim = createSimulation(nodes, links);
    expect(sim.byId.get('tam-definition')?.deg).toBeGreaterThan(480);
    settle(sim);
    expect(sim.alpha).toBeLessThan(ALPHA_REST);
    for (const node of sim.nodes) {
      expect(Number.isFinite(node.x) && Number.isFinite(node.y)).toBe(true);
    }
    // The failure ran to ~1e38. A settled library of this size is a few hundred units across.
    expect(extent(sim)).toBeLessThan(2000);
  });

  it('never lets a node leave the origin faster than the step ceiling, tick after tick', () => {
    const { nodes, links } = hubLibrary();
    const sim = createSimulation(nodes, links);
    let before = sim.nodes.map(node => [node.x, node.y]);
    for (let step = 0; step < 120; step += 1) {
      tick(sim);
      sim.nodes.forEach((node, index) => {
        expect(
          Math.hypot(node.x - before[index][0], node.y - before[index][1])
        ).toBeLessThanOrEqual(MAX_STEP + 1e-9);
      });
      before = sim.nodes.map(node => [node.x, node.y]);
    }
  });

  it('fits inside the stage once the view is fitted, so the canvas shows the library', () => {
    const { nodes, links } = hubLibrary();
    const sim = createSimulation(nodes, links);
    settle(sim);
    const width = 709;
    const height = 480;
    const view = fitView(sim, width, height);
    expect(Number.isFinite(view.s) && Number.isFinite(view.x) && Number.isFinite(view.y)).toBe(
      true
    );
    for (const node of sim.nodes) {
      const x = node.x * view.s + view.x + width / 2;
      const y = node.y * view.s + view.y + height / 2;
      expect(x).toBeGreaterThanOrEqual(0);
      expect(x).toBeLessThanOrEqual(width);
      expect(y).toBeGreaterThanOrEqual(0);
      expect(y).toBeLessThanOrEqual(height);
    }
  });

  it('lays the same library out the same way on every run', () => {
    const run = () => {
      const { nodes, links } = hubLibrary(120);
      const sim = createSimulation(nodes, links);
      settle(sim);
      return sim.nodes.map(node => [Math.round(node.x * 100), Math.round(node.y * 100)]);
    };
    expect(run()).toEqual(run());
  });

  it('keeps the hub and its neighbours at the spring length instead of collapsing them together', () => {
    const { nodes, links } = hubLibrary(60);
    const sim = createSimulation(nodes, links);
    settle(sim);
    const hub = sim.byId.get('tam-definition');
    if (!hub) throw new Error('missing hub');
    const reach = Array.from({ length: 60 }, (_, index) =>
      distance(sim, 'tam-definition', `organization-${index}`)
    );
    expect(Math.min(...reach)).toBeGreaterThan(40);
    expect(Math.max(...reach)).toBeLessThan(600);
  });
});

describe('springShares', () => {
  it('splits a spring evenly between two nodes of equal degree, as it always did', () => {
    expect(springShares(1, 1)).toEqual([1, 1]);
    expect(springShares(7, 7)).toEqual([1, 1]);
  });

  it('gives the end with fewer links the larger share, and the shares always sum to 2', () => {
    const [hub, leaf] = springShares(495, 1);
    expect(hub).toBeCloseTo(2 / 496);
    expect(leaf).toBeCloseTo(990 / 496);
    expect(hub + leaf).toBeCloseTo(2);
    const [small, large] = springShares(3, 12);
    expect(small).toBeGreaterThan(large);
    expect(small + large).toBeCloseTo(2);
  });

  it('is a plain spring for a node with no degree to compare', () => {
    expect(springShares(0, 0)).toEqual([1, 1]);
  });

  it('keeps every node inside the integrator stability bound for the staging library', () => {
    // Stable while a node's stiffness (spring constant 0.045 times the shares it takes)
    // stays below ~5.2 with the layout's 0.62 damping.
    const { nodes, links } = hubLibrary();
    const sim = createSimulation(nodes, links);
    const stiffness = new Map<string, number>();
    for (const link of sim.links) {
      stiffness.set(link.source.id, (stiffness.get(link.source.id) ?? 0) + 0.045 * link.pullSource);
      stiffness.set(link.target.id, (stiffness.get(link.target.id) ?? 0) + 0.045 * link.pullTarget);
    }
    // Giving every spring's whole force to both ends, the hub of 494 links felt 22: four times
    // over the bound, which is what threw the library to 1e38.
    expect(0.045 * (sim.byId.get('tam-definition')?.deg ?? 0)).toBeGreaterThan(5.2);
    expect(Math.max(...stiffness.values())).toBeLessThan(1);
    expect(stiffness.get('tam-definition')).toBeLessThan(0.5);
  });
});

describe('a layout that cannot be trusted', () => {
  it('seeds a node afresh when its cached position is not a finite point', () => {
    const cached = new Map([
      ['n0', { x: Number.NaN, y: 4 }],
      ['n1', { x: 3, y: Number.POSITIVE_INFINITY }],
    ]);
    const sim = createSimulation(ids(2), [['n0', 'n1']], { cached });
    expect(sim.alpha).toBe(1);
    for (const node of sim.nodes)
      expect(Number.isFinite(node.x) && Number.isFinite(node.y)).toBe(true);
  });

  it('clamps a force no spring could produce to one step', () => {
    const sim = createSimulation(ids(2), []);
    const [first, second] = sim.nodes;
    first.x = 0;
    first.y = 0;
    second.x = 0.5;
    second.y = 0;
    first.vx = -1e9;
    tick(sim);
    expect(Math.hypot(first.vx, first.vy)).toBeLessThanOrEqual(MAX_STEP + 1e-9);
    expect(Math.abs(first.x)).toBeLessThanOrEqual(MAX_STEP + 1e-9);
  });
});
