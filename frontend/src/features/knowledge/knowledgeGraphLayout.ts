import type { KnowledgeGraphNode } from '@/data/knowledgeGraphProjection';

/**
 * Deterministic graph layout.
 *
 * Nodes are grouped by `object_type` in stable order (largest group first, then
 * label), each group is a packed block, and blocks are placed in a grid. The
 * result depends only on the node set, never on render size, time, or random
 * seeds, so the same payload always produces the same coordinates.
 */
export const GRAPH_NODE_WIDTH = 164;
export const GRAPH_NODE_HEIGHT = 52;
export const GRAPH_GROUP_HEADER_HEIGHT = 30;
const NODE_GAP_X = 14;
const NODE_GAP_Y = 10;
export const GRAPH_GROUP_PADDING = 16;
const GROUP_GAP = 22;
const BOARD_PADDING = 20;

export type KnowledgeGraphLayoutNode = {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
};

export type KnowledgeGraphLayoutGroup = {
  objectType: string;
  label: string;
  /** Index into the canvas palette; stable because group order is stable. */
  colorIndex: number;
  count: number;
  x: number;
  y: number;
  width: number;
  height: number;
};

export type KnowledgeGraphLayout = {
  width: number;
  height: number;
  nodes: KnowledgeGraphLayoutNode[];
  groups: KnowledgeGraphLayoutGroup[];
};

type GroupMetrics = {
  objectType: string;
  label: string;
  nodes: KnowledgeGraphNode[];
  columns: number;
  width: number;
  height: number;
  x: number;
  y: number;
};

function groupMetrics(
  objectType: string,
  label: string,
  nodes: KnowledgeGraphNode[]
): GroupMetrics {
  const count = nodes.length;
  const columns = Math.max(1, Math.ceil(Math.sqrt(count)));
  const rows = Math.ceil(count / columns);
  const innerWidth = columns * GRAPH_NODE_WIDTH + (columns - 1) * NODE_GAP_X;
  const innerHeight = rows * GRAPH_NODE_HEIGHT + (rows - 1) * NODE_GAP_Y;
  return {
    objectType,
    label,
    nodes,
    columns,
    width: innerWidth + GRAPH_GROUP_PADDING * 2,
    height: innerHeight + GRAPH_GROUP_HEADER_HEIGHT + GRAPH_GROUP_PADDING * 2,
    x: 0,
    y: 0,
  };
}

export function resolveKnowledgeGraphLayout(nodes: KnowledgeGraphNode[]): KnowledgeGraphLayout {
  const sorted = [...nodes].sort((left, right) => left.id.localeCompare(right.id));
  const byType = new Map<string, KnowledgeGraphNode[]>();
  for (const node of sorted) {
    const existing = byType.get(node.objectType);
    if (existing) existing.push(node);
    else byType.set(node.objectType, [node]);
  }
  const groups = [...byType.entries()]
    .map(([objectType, members]) => groupMetrics(objectType, members[0].objectTypeLabel, members))
    .sort(
      (left, right) =>
        right.nodes.length - left.nodes.length || left.label.localeCompare(right.label)
    );
  if (!groups.length) {
    return { width: 0, height: 0, nodes: [], groups: [] };
  }

  const gridColumns = Math.max(1, Math.ceil(Math.sqrt(groups.length)));
  const columnWidths = new Array<number>(gridColumns).fill(0);
  const rowHeights: number[] = [];
  groups.forEach((group, index) => {
    const column = index % gridColumns;
    const row = Math.floor(index / gridColumns);
    columnWidths[column] = Math.max(columnWidths[column], group.width);
    rowHeights[row] = Math.max(rowHeights[row] ?? 0, group.height);
  });
  const columnOffsets: number[] = [];
  columnWidths.forEach((width, index) => {
    columnOffsets[index] =
      BOARD_PADDING + (index ? columnOffsets[index - 1] + columnWidths[index - 1] + GROUP_GAP : 0);
  });
  const rowOffsets: number[] = [];
  rowHeights.forEach((height, index) => {
    rowOffsets[index] =
      BOARD_PADDING + (index ? rowOffsets[index - 1] + rowHeights[index - 1] + GROUP_GAP : 0);
  });

  const layoutNodes: KnowledgeGraphLayoutNode[] = [];
  const layoutGroups: KnowledgeGraphLayoutGroup[] = [];
  groups.forEach((group, index) => {
    const column = index % gridColumns;
    const row = Math.floor(index / gridColumns);
    group.x = columnOffsets[column] + (columnWidths[column] - group.width) / 2;
    group.y = rowOffsets[row] + (rowHeights[row] - group.height) / 2;
    group.nodes.forEach((node, nodeIndex) => {
      const nodeColumn = nodeIndex % group.columns;
      const nodeRow = Math.floor(nodeIndex / group.columns);
      layoutNodes.push({
        id: node.id,
        x: group.x + GRAPH_GROUP_PADDING + nodeColumn * (GRAPH_NODE_WIDTH + NODE_GAP_X),
        y:
          group.y +
          GRAPH_GROUP_PADDING +
          GRAPH_GROUP_HEADER_HEIGHT +
          nodeRow * (GRAPH_NODE_HEIGHT + NODE_GAP_Y),
        width: GRAPH_NODE_WIDTH,
        height: GRAPH_NODE_HEIGHT,
      });
    });
    layoutGroups.push({
      objectType: group.objectType,
      label: group.label,
      colorIndex: index,
      count: group.nodes.length,
      x: group.x,
      y: group.y,
      width: group.width,
      height: group.height,
    });
  });

  return {
    width:
      BOARD_PADDING * 2 +
      columnWidths.reduce((total, width) => total + width, 0) +
      GROUP_GAP * (gridColumns - 1),
    height:
      BOARD_PADDING * 2 +
      rowHeights.reduce((total, height) => total + height, 0) +
      GROUP_GAP * (rowHeights.length - 1),
    nodes: layoutNodes,
    groups: layoutGroups,
  };
}

type EdgeControls = {
  start: { x: number; y: number };
  controlOne: { x: number; y: number };
  controlTwo: { x: number; y: number };
  end: { x: number; y: number };
};

function knowledgeGraphEdgeControls(
  source: KnowledgeGraphLayoutNode,
  target: KnowledgeGraphLayoutNode
): EdgeControls {
  const x0 = source.x + source.width / 2;
  const y0 = source.y + source.height / 2;
  const x1 = target.x + target.width / 2;
  const y1 = target.y + target.height / 2;
  const horizontal = Math.abs(x1 - x0) >= Math.abs(y1 - y0);
  const control = Math.max(36, (horizontal ? Math.abs(x1 - x0) : Math.abs(y1 - y0)) * 0.35);
  return horizontal
    ? {
        start: { x: x0, y: y0 },
        controlOne: { x: x0 + control, y: y0 },
        controlTwo: { x: x1 - control, y: y1 },
        end: { x: x1, y: y1 },
      }
    : {
        start: { x: x0, y: y0 },
        controlOne: { x: x0, y: y0 + control },
        controlTwo: { x: x1, y: y1 - control },
        end: { x: x1, y: y1 },
      };
}

/** Cubic path between two node centers. */
export function knowledgeGraphEdgePath(
  source: KnowledgeGraphLayoutNode,
  target: KnowledgeGraphLayoutNode
): string {
  const { start, controlOne, controlTwo, end } = knowledgeGraphEdgeControls(source, target);
  return `M ${start.x} ${start.y} C ${controlOne.x} ${controlOne.y}, ${controlTwo.x} ${controlTwo.y}, ${end.x} ${end.y}`;
}

/**
 * Label anchor on an edge curve. `t` moves the anchor along the curve so
 * parallel connections between the same two groups can spread their labels
 * instead of stacking on one midpoint.
 */
export function knowledgeGraphEdgeLabelPoint(
  source: KnowledgeGraphLayoutNode,
  target: KnowledgeGraphLayoutNode,
  t = 0.5
): { x: number; y: number } {
  const { start, controlOne, controlTwo, end } = knowledgeGraphEdgeControls(source, target);
  const inverse = 1 - t;
  return {
    x:
      inverse ** 3 * start.x +
      3 * inverse ** 2 * t * controlOne.x +
      3 * inverse * t ** 2 * controlTwo.x +
      t ** 3 * end.x,
    y:
      inverse ** 3 * start.y +
      3 * inverse ** 2 * t * controlOne.y +
      3 * inverse * t ** 2 * controlTwo.y +
      t ** 3 * end.y,
  };
}

export type KnowledgeGraphLabeledEdge = {
  id: string;
  source: string;
  target: string;
  labelWidth: number;
};

export const GRAPH_EDGE_LABEL_HEIGHT = 20;
const LABEL_CLEARANCE = 4;

function rectsIntersect(
  left: { x: number; y: number; width: number; height: number },
  right: { x: number; y: number; width: number; height: number }
): boolean {
  return (
    left.x < right.x + right.width &&
    left.x + left.width > right.x &&
    left.y < right.y + right.height &&
    left.y + left.height > right.y
  );
}

function labelCandidates(base: number): number[] {
  const offsets = [0, -0.08, 0.08, -0.16, 0.16, -0.24, 0.24, -0.32, 0.32, -0.4, 0.4];
  return offsets.map(offset => Math.min(0.94, Math.max(0.06, base + offset)));
}

/**
 * Deterministic edge-label anchors. Parallel edges between the same two nodes
 * start spread along their curves, and each label then takes the first
 * candidate position that clears every node card and every label already
 * placed. Nothing here depends on render size or time.
 */
export function resolveKnowledgeGraphEdgeLabelPoints(
  layoutNodes: KnowledgeGraphLayoutNode[],
  edges: KnowledgeGraphLabeledEdge[],
  obstacles: Array<{ x: number; y: number; width: number; height: number }> = []
): Map<string, { x: number; y: number }> {
  const positions = new Map(layoutNodes.map(node => [node.id, node]));
  const nodeRects = [
    ...layoutNodes.map(node => ({
      x: node.x - LABEL_CLEARANCE,
      y: node.y - LABEL_CLEARANCE,
      width: node.width + LABEL_CLEARANCE * 2,
      height: node.height + LABEL_CLEARANCE * 2,
    })),
    ...obstacles,
  ];
  const buckets = new Map<string, string[]>();
  for (const edge of edges) {
    const key = [edge.source, edge.target].sort().join('|');
    const bucket = buckets.get(key);
    if (bucket) bucket.push(edge.id);
    else buckets.set(key, [edge.id]);
  }
  const bases = new Map<string, number>();
  for (const ids of buckets.values()) {
    ids.sort();
    ids.forEach((id, index) => bases.set(id, (index + 1) / (ids.length + 1)));
  }
  const placedRects: Array<{ x: number; y: number; width: number; height: number }> = [];
  const result = new Map<string, { x: number; y: number }>();
  for (const edge of [...edges].sort((left, right) => left.id.localeCompare(right.id))) {
    const source = positions.get(edge.source);
    const target = positions.get(edge.target);
    if (!source || !target) continue;
    const base = bases.get(edge.id) ?? 0.5;
    let anchor: { x: number; y: number } | null = null;
    let anchorRect: { x: number; y: number; width: number; height: number } | null = null;
    for (const fraction of labelCandidates(base)) {
      const point = knowledgeGraphEdgeLabelPoint(source, target, fraction);
      const rect = {
        x: point.x - edge.labelWidth / 2,
        y: point.y - GRAPH_EDGE_LABEL_HEIGHT / 2,
        width: edge.labelWidth,
        height: GRAPH_EDGE_LABEL_HEIGHT,
      };
      if (
        !nodeRects.some(nodeRect => rectsIntersect(nodeRect, rect)) &&
        !placedRects.some(placedRect => rectsIntersect(placedRect, rect))
      ) {
        anchor = point;
        anchorRect = rect;
        break;
      }
    }
    if (!anchor || !anchorRect) {
      anchor = knowledgeGraphEdgeLabelPoint(source, target, base);
      anchorRect = {
        x: anchor.x - edge.labelWidth / 2,
        y: anchor.y - GRAPH_EDGE_LABEL_HEIGHT / 2,
        width: edge.labelWidth,
        height: GRAPH_EDGE_LABEL_HEIGHT,
      };
    }
    placedRects.push(anchorRect);
    result.set(edge.id, anchor);
  }
  return result;
}
