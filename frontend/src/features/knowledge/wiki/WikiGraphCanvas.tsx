/**
 * The Wiki graph surface: a full-bleed, dot-grid SVG canvas driven by the demo's
 * force layout (demo:2547-2601). Hover lights a node's neighbours and dims the
 * rest, a node can be dragged, empty space pans, the wheel zooms about the
 * cursor, a double-click on empty space fits the view, and a click without a
 * drag opens the page. Layout positions and the view persist per graph and
 * epoch so a remount boots warm, and a new epoch boots cold. Under reduced
 * motion no frame loop runs: the layout settles in short slices that yield the
 * main thread, nothing is drawn until it is at rest, and it is drawn once.
 *
 * Keyboard and screen-reader access stays with the index rail (every node is a
 * list entry there) and the zoom buttons; without a folded population the canvas is a
 * labelled image. When a group is drawn the canvas becomes a labelled group and the page
 * nodes are hidden from assistive technology, because the index rail already lists them;
 * the group node itself is a button that opens its panel on Enter or Space.
 */
import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react';
import { Button, DcIcon } from '@/design-system';
import {
  ALPHA_REST,
  ZOOM_MAX,
  ZOOM_MIN,
  createSimulation,
  edgeWeightWidth,
  fitView,
  settle,
  tick,
  type Simulation,
  toWorld,
  zoomAt,
  type View,
} from './wikiGraphLayout';
import { placeLabels, type LabelCandidate } from './wikiGraphLabels';

export type GraphCanvasGroup = {
  /** The wire group id (`group:<store>:<kind>`), also the canvas node's subject key. */
  id: string;
  store: string;
  kind: string;
  /** The population's true count. */
  count: number;
};

export type GraphCanvasNode = {
  subjectKey: string;
  displayName: string;
  kind: string;
  /** Set only on a folded-population node; its presence is what makes the glyph a group. */
  group?: GraphCanvasGroup;
};

export type GraphCanvasEdge = {
  id: string;
  source: string;
  target: string;
  /** Rows this aggregated edge stands for; absent means one row. */
  weight?: number;
};

const FALLBACK_SIZE = { w: 680, h: 580 };
const CLICK_SLOP = 3;
const LABEL_DEGREE = 6;
const LABEL_SCALE = 1.6;
const DIM_NODE = 0.16;
const DIM_LABEL = 0.12;
// The demo draws #c7d2ce at .45 (.08 faded); --rb-border-strong carries the same tint at these alphas.
const EDGE_REST = 0.21;
const EDGE_FADED = 0.04;
const BUTTON_ZOOM_IN = 1.25;
const BUTTON_ZOOM_OUT = 0.8;
const WHEEL_ZOOM_IN = 1.12;
const WHEEL_ZOOM_OUT = 0.89;
/** One reduced-motion settle slice stays near this long before it yields the main thread. */
const SETTLE_SLICE_MS = 8;
/** The same tick cap the synchronous settle() applies. */
const SETTLE_MAX_TICKS = 1000;

type Point = { x: number; y: number };

/**
 * Positions and views outlive the component so a remount boots warm (demo:2572). Each
 * entry carries the epoch it was drawn for: an entry from another epoch is dropped on
 * read, so a graph-only invalidation never boots from, or keeps, the old layout.
 */
type Cached<T> = { epoch: number; value: T };
const positionCache = new Map<string, Cached<Map<string, Point>>>();
const viewCache = new Map<string, Cached<View>>();
function cachedFor<T>(cache: Map<string, Cached<T>>, key: string, epoch: number): T | undefined {
  const entry = cache.get(key);
  if (entry && entry.epoch !== epoch) cache.delete(key);
  return entry?.epoch === epoch ? entry.value : undefined;
}

export function resetWikiGraphCaches(): void {
  positionCache.clear();
  viewCache.clear();
}

function prefersReducedMotion(): boolean {
  return (
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches
  );
}

function truncate(name: string): string {
  return name.length > 34 ? `${name.slice(0, 32)}…` : name;
}

export function WikiGraphCanvas({
  graphKey,
  label,
  nodes,
  edges,
  selectedSubject,
  highlight,
  showLabels,
  showUnlinked,
  small = false,
  epoch = 0,
  focusNodeId = null,
  onSelectSubject,
  onSelectGroup,
  onCloseGroup,
  onHoverSubject,
  children,
}: {
  graphKey: string;
  /** The data generation this layout belongs to; caches from another epoch are dropped. */
  epoch?: number;
  label: string;
  nodes: GraphCanvasNode[];
  edges: GraphCanvasEdge[];
  selectedSubject?: string;
  highlight: string;
  showLabels: boolean;
  showUnlinked: boolean;
  small?: boolean;
  /** A node to move focus to, so a closed group panel can return the reader to its node. */
  focusNodeId?: string | null;
  onSelectSubject: (subject: string) => void;
  /**
   * A folded population opens its own panel; it is not a page, so it never reaches
   * `onSelectSubject`. Absent, a group node falls back to the page callback so a caller
   * that draws groups without a panel still gets a click.
   */
  onSelectGroup?: (groupId: string) => void;
  /** Escape from a focused group node closes its panel; the workspace owns the panel. */
  onCloseGroup?: () => void;
  onHoverSubject?: (subject: string | null) => void;
  children?: ReactNode;
}) {
  const stageRef = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState(FALLBACK_SIZE);
  const [view, setView] = useState<View>(
    () => cachedFor(viewCache, graphKey, epoch) ?? { x: 0, y: 0, s: small ? 0.9 : 1 }
  );
  const [hoverId, setHoverId] = useState<string | null>(null);
  const [, setFrame] = useState(0);
  const userZoom = useRef(viewCache.has(graphKey));
  const viewRef = useRef(view);
  const sizeRef = useRef(size);
  const suppressClick = useRef(false);
  const frameRequest = useRef<number | null>(null);
  const stopDrag = useRef<(() => void) | null>(null);
  viewRef.current = view;
  sizeRef.current = size;

  const signature = `${graphKey}|${nodes
    .map(node => `${node.subjectKey}:${node.group?.count ?? ''}`)
    .join(',')}|${edges.map(edge => `${edge.id}:${edge.weight ?? ''}`).join(',')}`;
  const sim = useMemo(() => {
    const created = createSimulation(
      nodes.map(node => ({ id: node.subjectKey, count: node.group?.count })),
      edges.map(edge => [edge.source, edge.target, edge.weight] as const),
      { small, cached: cachedFor(positionCache, graphKey, epoch) }
    );
    // Without a frame clock there is no loop to run; settle to rest at once.
    if (typeof requestAnimationFrame !== 'function') settle(created);
    return created;
    // The signature is the identity of the graph; the arrays are rebuilt each render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [signature, small, epoch]);
  const reduced = prefersReducedMotion();
  const [rested, setRested] = useState<Simulation | null>(null);
  /** Reduced motion and not yet at rest: nothing is drawn and no frame loop runs. */
  const settling = reduced && rested !== sim && sim.alpha >= ALPHA_REST;

  // Reduced motion settles in slices of about SETTLE_SLICE_MS that yield between them, then
  // commits once at rest. A graph change or unmount cancels the remaining slices.
  useLayoutEffect(() => {
    if (!settling) return;
    let ticks = 0;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const slice = () => {
      timer = null;
      const until = performance.now() + SETTLE_SLICE_MS;
      while (ticks < SETTLE_MAX_TICKS && sim.alpha >= ALPHA_REST) {
        tick(sim);
        ticks += 1;
        if (performance.now() >= until) break;
      }
      if (ticks >= SETTLE_MAX_TICKS || sim.alpha < ALPHA_REST) setRested(sim);
      else timer = setTimeout(slice, 0);
    };
    slice();
    return () => {
      if (timer !== null) clearTimeout(timer);
    };
  }, [sim, settling]);

  function persistPositions() {
    positionCache.set(graphKey, {
      epoch,
      value: new Map(sim.nodes.map(node => [node.id, { x: node.x, y: node.y }] as const)),
    });
  }

  function fit(soft: boolean) {
    const next = fitView(sim, sizeRef.current.w, sizeRef.current.h, { small });
    if (!soft) {
      userZoom.current = false;
      viewCache.delete(graphKey);
    }
    setView(next);
  }

  function commitView(next: View) {
    userZoom.current = true;
    viewCache.set(graphKey, { epoch, value: next });
    setView(next);
  }

  // Size follows the stage (ResizeObserver is absent in jsdom: keep the fallback).
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      const box = stage.getBoundingClientRect();
      if (box.width > 10 && box.height > 10) setSize({ w: box.width, h: box.height });
    });
    observer.observe(stage);
    return () => observer.disconnect();
  }, []);

  // The frame loop: two ticks while hot, one while cooling, nothing at rest.
  function wake() {
    if (frameRequest.current !== null || typeof requestAnimationFrame !== 'function') return;
    const step = () => {
      frameRequest.current = null;
      const wasMoving = sim.alpha >= ALPHA_REST;
      if (wasMoving) {
        for (let i = 0; i < (sim.alpha > 0.3 ? 2 : 1); i += 1) tick(sim);
        setFrame(frame => frame + 1);
      }
      if (sim.alpha >= ALPHA_REST || sim.pinned) {
        frameRequest.current = requestAnimationFrame(step);
        return;
      }
      if (wasMoving) {
        persistPositions();
        if (!userZoom.current) fit(true);
      }
    };
    frameRequest.current = requestAnimationFrame(step);
  }

  useEffect(() => {
    // A settling reduced-motion layout is neither looped nor persisted until it rests.
    if (settling) return;
    if (sim.alpha >= ALPHA_REST && !reduced) wake();
    else {
      persistPositions();
      if (!userZoom.current) fit(true);
    }
    return () => {
      stopDrag.current?.();
      if (frameRequest.current !== null && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(frameRequest.current);
      }
      frameRequest.current = null;
      persistPositions();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sim, settling]);

  useEffect(() => {
    if (!userZoom.current) fit(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [size.w, size.h]);

  // A closed group panel returns focus to the node it was opened from. The node is an SVG
  // element with no React ref of its own, so the stage finds it by its data attribute.
  useEffect(() => {
    if (!focusNodeId) return;
    const target = stageRef.current?.querySelector<SVGGElement>(
      `[data-node-id="${focusNodeId.replace(/"/g, '\\"')}"]`
    );
    target?.focus();
  }, [focusNodeId]);

  // The wheel must be non-passive to keep the page from scrolling under the zoom.
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const box = stage.getBoundingClientRect();
      const { w, h } = sizeRef.current;
      commitView(
        zoomAt(
          viewRef.current,
          w,
          h,
          event.clientX - box.left,
          event.clientY - box.top,
          event.deltaY < 0 ? WHEEL_ZOOM_IN : WHEEL_ZOOM_OUT
        )
      );
    };
    stage.addEventListener('wheel', onWheel, { passive: false });
    return () => stage.removeEventListener('wheel', onWheel);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [graphKey]);

  function stagePoint(event: { clientX: number; clientY: number }): Point {
    const box = stageRef.current?.getBoundingClientRect();
    return { x: event.clientX - (box?.left ?? 0), y: event.clientY - (box?.top ?? 0) };
  }

  /** Drag a node or pan the view; window listeners keep the click target intact. */
  function beginDrag(event: ReactPointerEvent, nodeId: string | null) {
    if (event.button !== 0) return;
    const start = { x: event.clientX, y: event.clientY };
    const origin = viewRef.current;
    let moved = false;
    if (nodeId) sim.pinned = nodeId;

    const onMove = (move: PointerEvent) => {
      if (!moved && Math.hypot(move.clientX - start.x, move.clientY - start.y) > CLICK_SLOP) {
        moved = true;
      }
      if (!moved) return;
      if (nodeId) {
        const node = sim.byId.get(nodeId);
        if (!node) return;
        const at = stagePoint(move);
        const point = toWorld(viewRef.current, sizeRef.current.w, sizeRef.current.h, at.x, at.y);
        node.x = point.x;
        node.y = point.y;
        node.vx = 0;
        node.vy = 0;
        // The dragged node follows the pointer at once; reduced motion adds no reheat.
        setFrame(frame => frame + 1);
        if (!prefersReducedMotion()) {
          sim.alpha = Math.max(sim.alpha, 0.25);
          wake();
        }
      } else {
        commitView({
          ...origin,
          x: origin.x + (move.clientX - start.x),
          y: origin.y + (move.clientY - start.y),
        });
      }
    };
    const stop = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      sim.pinned = null;
      stopDrag.current = null;
    };
    const onUp = () => {
      stop();
      if (moved) {
        suppressClick.current = true;
        window.setTimeout(() => {
          suppressClick.current = false;
        }, 0);
        if (nodeId) persistPositions();
      }
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
    stopDrag.current = stop;
  }

  function hover(nodeId: string | null) {
    setHoverId(nodeId);
    onHoverSubject?.(nodeId);
  }
  /** A group opens its panel; a page opens its page. A group is never a page key. */
  function select(nodeId: string, isGroup: boolean) {
    if (isGroup && onSelectGroup) onSelectGroup(nodeId);
    else onSelectSubject(nodeId);
  }

  const { w, h } = size;
  const s = view.s;
  const hasGroup = nodes.some(node => node.group !== undefined);
  const query = highlight.trim().toLowerCase();
  const matches = (name: string, key: string) =>
    query.length > 0 && (name.toLowerCase().includes(query) || key.toLowerCase().includes(query));
  const nodeByKey = new Map(nodes.map(node => [node.subjectKey, node]));
  const focusId = selectedSubject && sim.byId.has(selectedSubject) ? selectedSubject : null;
  const active = hoverId ?? focusId;
  const neighbours = active ? (sim.adjacency.get(active) ?? new Set<string>()) : new Set<string>();
  const lit = (id: string) => !active || id === active || neighbours.has(id);
  const fadeAll = hoverId !== null || query.length > 0;
  const dimmed = (id: string, name: string) => (query ? !matches(name, id) : fadeAll && !lit(id));
  const fontSize = (small ? 10 : 11) / s;
  // Labels are drawn only where they do not pile onto one another (sweep P0-1). The hovered or
  // focused page is mandatory; the rest rank by why they are shown, then by how connected they are.
  // Tier 0 is the hovered or focused page, 1 a search match, 2 a hover neighbour, 3 a base label.
  const candidates: Array<LabelCandidate & { tier: number; degree: number }> = [];
  for (const node of sim.nodes) {
    const meta = nodeByKey.get(node.id);
    if (!meta) continue;
    const isActive = node.id === active;
    const matched = query.length > 0 && matches(meta.displayName, node.id);
    const neighbour = hoverId !== null && neighbours.has(node.id);
    const base = !small && showLabels && (s > LABEL_SCALE || node.deg >= LABEL_DEGREE);
    if (!isActive && !matched && !neighbour && !base) continue;
    candidates.push({
      id: node.id,
      x: node.x,
      y: node.y + node.r / Math.sqrt(s) + 4 / s,
      text: truncate(meta.displayName),
      mandatory: isActive,
      tier: isActive ? 0 : matched ? 1 : neighbour ? 2 : 3,
      degree: node.deg,
    });
  }
  candidates.sort((first, second) => first.tier - second.tier || second.degree - first.degree);
  const shownLabels = placeLabels(candidates, fontSize);

  return (
    <div ref={stageRef} className="wiki-graph-stage">
      <svg
        className="wiki-graph-canvas"
        width={w}
        height={h}
        viewBox={`0 0 ${w} ${h}`}
        role={hasGroup ? 'group' : 'img'}
        aria-label={label}
        onDoubleClick={event => {
          if (!(event.target as Element).closest('.wiki-graph-node')) fit(false);
        }}
        onPointerDown={event => {
          if (!(event.target as Element).closest('.wiki-graph-node')) beginDrag(event, null);
        }}
        onMouseLeave={() => hover(null)}
      >
        <g transform={`translate(${w / 2 + view.x} ${h / 2 + view.y}) scale(${s})`}>
          {settling
            ? null
            : sim.links.map(link => {
                const on =
                  active !== null && (link.source.id === active || link.target.id === active);
                return (
                  <line
                    key={`${link.source.id}\u0000${link.target.id}`}
                    className={'wiki-graph-edge' + (on ? ' is-active' : '')}
                    x1={link.source.x}
                    y1={link.source.y}
                    x2={link.target.x}
                    y2={link.target.y}
                    strokeWidth={
                      ((on ? 1.6 : 1) * edgeWeightWidth(link.weight)) / Math.max(0.7, s)
                    }
                    opacity={on ? 0.9 : fadeAll ? EDGE_FADED : EDGE_REST}
                  />
                );
              })}
          {settling
            ? null
            : sim.nodes.map(node => {
                const meta = nodeByKey.get(node.id);
                if (!meta) return null;
                const isActive = node.id === active;
                const isFocus = node.id === focusId;
                const isGroup = meta.group !== undefined;
                const dim = dimmed(node.id, meta.displayName);
                const radius = node.r / Math.sqrt(s);
                return (
                  <g
                    key={node.id}
                    data-node-id={node.id}
                    className={
                      'wiki-graph-node' +
                      (isGroup ? ' is-group' : '') +
                      ` is-${meta.kind}` +
                      (isFocus ? ' is-selected' : '') +
                      (isActive ? ' is-active' : '') +
                      (matches(meta.displayName, node.id) ? ' is-match' : '') +
                      (showUnlinked && node.deg === 0 ? ' is-unlinked' : '') +
                      (dim ? ' is-dimmed' : '')
                    }
                    /* A group node is the one focusable item: a page node stays a mark on
                       a labelled image and is reached through the index rail. A button
                       answers Enter and Space alike, so both keys reach the panel. When
                       the SVG is a group, the page nodes are hidden from AT so the group
                       is the only thing announced from the canvas. */
                    aria-hidden={hasGroup && !isGroup ? 'true' : undefined}
                    role={isGroup ? 'button' : undefined}
                    tabIndex={isGroup ? 0 : undefined}
                    aria-label={isGroup ? `${meta.displayName}, grouped pages` : undefined}
                    onKeyDown={
                      isGroup
                        ? event => {
                            if (event.key === 'Escape') {
                              onCloseGroup?.();
                              return;
                            }
                            if (event.key !== 'Enter' && event.key !== ' ') return;
                            event.preventDefault();
                            select(node.id, isGroup);
                          }
                        : undefined
                    }
                    opacity={dim ? DIM_NODE : 1}
                    onPointerDown={event => beginDrag(event, node.id)}
                    onMouseEnter={() => hover(node.id)}
                    onMouseLeave={() => hover(null)}
                    onClick={() => {
                      if (suppressClick.current) return;
                      select(node.id, isGroup);
                    }}
                  >
                    <title>{meta.displayName}</title>
                    {isActive || (isFocus && hoverId === null) ? (
                      <circle
                        className="wiki-graph-halo"
                        cx={node.x}
                        cy={node.y}
                        r={(node.r + 6) / Math.sqrt(s)}
                      />
                    ) : null}
                    <circle className="wiki-graph-hit" cx={node.x} cy={node.y} r={radius + 7 / s} />
                    {isGroup ? (
                      <>
                        <circle className="wiki-graph-group-ring" cx={node.x} cy={node.y} r={radius} />
                        <circle
                          className="wiki-graph-group-ring is-inner"
                          cx={node.x}
                          cy={node.y}
                          r={radius * 0.62}
                        />
                        <circle
                          className="wiki-graph-group-core"
                          cx={node.x}
                          cy={node.y}
                          r={radius * 0.3}
                        />
                      </>
                    ) : (
                      <circle
                        cx={node.x}
                        cy={node.y}
                        r={radius}
                        strokeWidth={isActive ? 2 / s : undefined}
                      />
                    )}
                  </g>
                );
              })}
          {settling
            ? null
            : sim.nodes.map(node => {
                const meta = nodeByKey.get(node.id);
                if (!meta) return null;
                const isActive = node.id === active;
                const dim = dimmed(node.id, meta.displayName);
                if (!shownLabels.has(node.id)) return null;
                return (
                  <text
                    key={node.id}
                    className={'wiki-graph-label' + (isActive ? ' is-active' : '')}
                    x={node.x}
                    y={node.y + node.r / Math.sqrt(s) + 4 / s}
                    fontSize={fontSize}
                    textAnchor="middle"
                    dominantBaseline="hanging"
                    opacity={
                      dim
                        ? DIM_LABEL
                        : isActive
                          ? 1
                          : active && neighbours.has(node.id)
                            ? 0.95
                            : 0.62
                    }
                  >
                    {truncate(meta.displayName)}
                  </text>
                );
              })}
        </g>
      </svg>
      {children}
      <div className="wiki-graph-zoom" role="group" aria-label="Graph navigation">
        <Button
          layout="unstyled"
          className="rb-focus-ring"
          aria-label="Zoom in"
          disabled={view.s >= ZOOM_MAX}
          onClick={() => commitView(zoomAt(view, w, h, w / 2, h / 2, BUTTON_ZOOM_IN))}
        >
          <DcIcon name="plus" size={14} />
        </Button>
        <Button
          layout="unstyled"
          className="rb-focus-ring"
          aria-label="Zoom out"
          disabled={view.s <= ZOOM_MIN}
          onClick={() => commitView(zoomAt(view, w, h, w / 2, h / 2, BUTTON_ZOOM_OUT))}
        >
          −
        </Button>
        <Button
          layout="unstyled"
          className="rb-focus-ring"
          aria-label="Fit to view"
          onClick={() => fit(false)}
        >
          <DcIcon name="target" size={14} />
        </Button>
      </div>
      {settling ? (
        <p className="wiki-graph-hint" role="status">
          Arranging the graph
        </p>
      ) : (
        <p className="wiki-graph-hint">
          Hover a page to see its links · drag to rearrange · scroll to zoom · click to open
        </p>
      )}
    </div>
  );
}
