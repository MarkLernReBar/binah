import { useEffect, useId, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent, PointerEvent } from 'react';
import type { ColDef } from 'ag-grid-community';
import {
  Button,
  DcIcon,
  EmptyState,
  IconButton,
  Pill,
  ResearchTable,
  Skeleton,
} from '@/design-system';
import type { KnowledgeClaim, KnowledgeClaimDetail } from '@/data/organizationKnowledge';
import {
  projectBeliefChain,
  type KnowledgeGraphEdge,
  type KnowledgeGraphModel,
  type KnowledgeGraphNode,
} from '@/data/knowledgeGraphProjection';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import { EvidenceList } from './KnowledgeEvidenceList';
import { KnowledgeGraphLegend } from './KnowledgeGraphLegend';
import {
  ageLabel,
  basisLabel,
  evidenceSourceLine,
  humanize,
  locatorLabel,
  quotedInteraction,
  shortDate,
  sourceLabel,
  subjectLabel,
  zonedHeader,
} from './knowledgeFormat';
import {
  GRAPH_GROUP_HEADER_HEIGHT,
  GRAPH_GROUP_PADDING,
  GRAPH_NODE_HEIGHT,
  GRAPH_NODE_WIDTH,
  knowledgeGraphEdgeLabelPoint,
  knowledgeGraphEdgePath,
  resolveKnowledgeGraphEdgeLabelPoints,
  resolveKnowledgeGraphLayout,
} from './knowledgeGraphLayout';
import './KnowledgeGraphCanvas.css';

/**
 * Node colors follow the stable group order from the deterministic layout, so a
 * reload never repaints a group. Indexes are modulo the palette length.
 */
export const KNOWLEDGE_GRAPH_TYPE_COLORS = [
  'var(--rb-teal)',
  'var(--rb-info)',
  'var(--rb-ai)',
  'var(--rb-orange)',
  'var(--rb-success)',
  'var(--rb-warning)',
  'var(--rb-danger)',
  'var(--rb-border-strong)',
];

export function knowledgeGraphTypeColor(colorIndex: number): string {
  return KNOWLEDGE_GRAPH_TYPE_COLORS[colorIndex % KNOWLEDGE_GRAPH_TYPE_COLORS.length];
}

export type KnowledgeGraphCanvasProps = {
  model: KnowledgeGraphModel;
  selectedClaimId?: string;
  selectedType?: string;
  /** Read-only presentation for a decorative backdrop; no focusable controls. */
  readOnly?: boolean;
  onSelectClaim: (claimId: string) => void;
  onSelectType: (objectType: string) => void;
};

type ViewState = { scale: number; x: number; y: number };

const MIN_ZOOM = 0.5;
const MAX_ZOOM = 2;
const ZOOM_STEP = 0.25;

export function KnowledgeGraphCanvas({
  model,
  selectedClaimId,
  selectedType,
  readOnly = false,
  onSelectClaim,
  onSelectType,
}: KnowledgeGraphCanvasProps) {
  const layout = useMemo(() => resolveKnowledgeGraphLayout(model.nodes), [model.nodes]);
  const layoutById = useMemo(
    () => new Map(layout.nodes.map(position => [position.id, position])),
    [layout.nodes]
  );
  const nodeById = useMemo(() => new Map(model.nodes.map(node => [node.id, node])), [model.nodes]);
  const [view, setView] = useState<ViewState>({ scale: 1, x: 0, y: 0 });
  const [focusIndex, setFocusIndex] = useState(0);
  const nodeRefs = useRef(new Map<string, HTMLButtonElement>());
  const lastSelectedClaimId = useRef<string | undefined>(undefined);
  const panState = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    originX: number;
    originY: number;
  } | null>(null);
  const markerId = `knowledge-graph-arrow-${useId().replace(/[^a-zA-Z0-9_-]/g, '')}`;

  const selectedNode = selectedClaimId
    ? model.nodes.find(node => node.claimId === selectedClaimId)
    : undefined;
  const relatedIds = useMemo(() => {
    if (!selectedNode) return null;
    const ids = new Set<string>([selectedNode.id]);
    for (const edge of model.edges) {
      if (edge.source === selectedNode.id) ids.add(edge.target);
      if (edge.target === selectedNode.id) ids.add(edge.source);
    }
    return ids;
  }, [model.edges, selectedNode]);
  const labelPoints = useMemo(
    () =>
      resolveKnowledgeGraphEdgeLabelPoints(
        layout.nodes,
        model.edges.map(edge => ({
          id: edge.id,
          source: edge.source,
          target: edge.target,
          labelWidth: edge.relationshipLabel.length * 6.4 + 14,
        })),
        layout.groups.map(group => ({
          x: group.x + GRAPH_GROUP_PADDING,
          y: group.y + GRAPH_GROUP_PADDING,
          width: group.width - GRAPH_GROUP_PADDING * 2,
          height: GRAPH_GROUP_HEADER_HEIGHT,
        }))
      ),
    [layout.groups, layout.nodes, model.edges]
  );
  const selectedGroup = selectedType
    ? layout.groups.find(group => group.objectType === selectedType)
    : undefined;
  const hasSelection = Boolean(selectedNode || selectedGroup);
  const activeIndex = layout.nodes.length ? Math.min(focusIndex, layout.nodes.length - 1) : 0;

  useEffect(() => {
    if (readOnly) return;
    if (selectedClaimId) {
      lastSelectedClaimId.current = selectedClaimId;
      return;
    }
    const previous = lastSelectedClaimId.current;
    if (!previous) return;
    lastSelectedClaimId.current = undefined;
    nodeRefs.current.get(model.nodes.find(node => node.claimId === previous)?.id ?? '')?.focus();
  }, [model.nodes, readOnly, selectedClaimId]);

  function edgeIsActive(edge: KnowledgeGraphEdge): boolean {
    if (selectedNode) return edge.source === selectedNode.id || edge.target === selectedNode.id;
    if (selectedGroup) {
      const source = nodeById.get(edge.source);
      const target = nodeById.get(edge.target);
      return (
        source?.objectType === selectedGroup.objectType &&
        target?.objectType === selectedGroup.objectType
      );
    }
    return false;
  }

  function nodeClass(node: KnowledgeGraphNode, isSelected: boolean): string {
    const classes = ['knowledge-graph-node', 'rb-focus-ring'];
    if (isSelected) classes.push('is-selected');
    if (selectedNode) {
      if (relatedIds?.has(node.id)) classes.push('is-related');
      else classes.push('is-muted');
    }
    if (selectedGroup && !isSelected) {
      classes.push(node.objectType === selectedGroup.objectType ? 'is-related' : 'is-muted');
    }
    return classes.join(' ');
  }

  function moveFocus(next: number) {
    setFocusIndex(next);
    const position = layout.nodes[next];
    if (position) nodeRefs.current.get(position.id)?.focus();
  }

  function handleNodeKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const last = layout.nodes.length - 1;
    let next: number | null = null;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown')
      next = index === last ? 0 : index + 1;
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp')
      next = index === 0 ? last : index - 1;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = last;
    if (next === null) return;
    event.preventDefault();
    moveFocus(next);
  }

  function resetView() {
    setView({ scale: 1, x: 0, y: 0 });
  }

  function handlePointerDown(event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0) return;
    if ((event.target as Element).closest?.('button')) return;
    panState.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originX: view.x,
      originY: view.y,
    };
    event.currentTarget.setPointerCapture?.(event.pointerId);
  }

  function handlePointerMove(event: PointerEvent<HTMLDivElement>) {
    const pan = panState.current;
    if (!pan || pan.pointerId !== event.pointerId) return;
    setView(current => ({
      ...current,
      x: pan.originX + (event.clientX - pan.startX),
      y: pan.originY + (event.clientY - pan.startY),
    }));
  }

  function handlePointerUp(event: PointerEvent<HTMLDivElement>) {
    const pan = panState.current;
    if (!pan || pan.pointerId !== event.pointerId) return;
    panState.current = null;
    event.currentTarget.releasePointerCapture?.(event.pointerId);
  }

  if (!model.nodes.length) {
    return (
      <section className="knowledge-graph" aria-label="Knowledge map">
        <h2 className="knowledge-visually-hidden">How your company knowledge connects</h2>
        <EmptyState
          glyph="layers"
          title="No knowledge to map on this page"
          body="This page holds no claims that can be drawn as connected knowledge. Other pages in this view may; use Previous and Next to move between them. Nothing is inferred from an empty page."
        />
      </section>
    );
  }

  return (
    <section className="knowledge-graph" aria-label="Knowledge map">
      <h2 className="knowledge-visually-hidden">How your company knowledge connects</h2>
      <div className="knowledge-graph-nav">
        <p className="rb-type-meta" aria-live="polite">
          <strong className="knowledge-tabular">{model.nodes.length}</strong> knowledge nodes
          <span aria-hidden="true"> · </span>
          <strong className="knowledge-tabular">{model.edges.length}</strong> connections
          {model.droppedRelationshipCount ? (
            <>
              <span aria-hidden="true"> · </span>
              {model.droppedRelationshipCount} reference knowledge outside this page
            </>
          ) : null}
        </p>
        {readOnly ? null : (
          <div className="knowledge-zoom-controls" role="group" aria-label="Map navigation">
            <Button
              layout="unstyled"
              className="knowledge-map-control rb-focus-ring rb-type-body"
              aria-label="Zoom out"
              title="Zoom out"
              disabled={view.scale <= MIN_ZOOM}
              onClick={() =>
                setView(current => ({
                  ...current,
                  scale: Math.max(MIN_ZOOM, current.scale - ZOOM_STEP),
                }))
              }
            >
              −
            </Button>
            <output className="rb-type-meta knowledge-tabular" aria-label="Map zoom">
              {Math.round(view.scale * 100)}%
            </output>
            <Button
              layout="unstyled"
              className="knowledge-map-control rb-focus-ring rb-type-body"
              aria-label="Zoom in"
              title="Zoom in"
              disabled={view.scale >= MAX_ZOOM}
              onClick={() =>
                setView(current => ({
                  ...current,
                  scale: Math.min(MAX_ZOOM, current.scale + ZOOM_STEP),
                }))
              }
            >
              +
            </Button>
            <Button
              layout="unstyled"
              className="knowledge-map-control knowledge-reset rb-focus-ring rb-type-meta"
              onClick={resetView}
            >
              Reset view
            </Button>
          </div>
        )}
      </div>
      <div
        className="knowledge-graph-viewport"
        role="region"
        aria-label="Scrollable knowledge map"
        tabIndex={readOnly ? undefined : 0}
        onPointerDown={readOnly ? undefined : handlePointerDown}
        onPointerMove={readOnly ? undefined : handlePointerMove}
        onPointerUp={readOnly ? undefined : handlePointerUp}
        onPointerCancel={readOnly ? undefined : handlePointerUp}
      >
        <div
          className="knowledge-graph-board"
          style={{
            width: layout.width,
            height: layout.height,
            transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})`,
          }}
        >
          <svg
            className="knowledge-graph-edges"
            viewBox={`0 0 ${layout.width} ${layout.height}`}
            aria-hidden="true"
          >
            <defs>
              <marker
                id={markerId}
                viewBox="0 0 8 8"
                refX="7"
                refY="4"
                markerWidth="7"
                markerHeight="7"
                orient="auto-start-reverse"
              >
                <path d="M 0 0 L 8 4 L 0 8 z" className="knowledge-graph-arrow" />
              </marker>
            </defs>
            {model.edges.map(edge => {
              const source = layoutById.get(edge.source);
              const target = layoutById.get(edge.target);
              if (!source || !target) return null;
              const active = edgeIsActive(edge);
              const label =
                labelPoints.get(edge.id) ?? knowledgeGraphEdgeLabelPoint(source, target);
              const labelWidth = edge.relationshipLabel.length * 6.4 + 14;
              return (
                <g
                  key={edge.id}
                  className={
                    'knowledge-graph-edge' +
                    (hasSelection ? (active ? ' is-active' : ' is-muted') : '')
                  }
                >
                  <path
                    d={knowledgeGraphEdgePath(source, target)}
                    markerEnd={`url(#${markerId})`}
                    className="knowledge-graph-edge-path"
                  />
                  <g
                    className="knowledge-graph-edge-label"
                    transform={`translate(${label.x - labelWidth / 2}, ${label.y - 10})`}
                  >
                    <rect
                      width={labelWidth}
                      height={20}
                      rx={10}
                      className="knowledge-graph-edge-label-bg"
                    />
                    <text x={labelWidth / 2} y={13.5} textAnchor="middle" className="rb-type-micro">
                      {edge.relationshipLabel}
                    </text>
                  </g>
                </g>
              );
            })}
          </svg>
          {layout.groups.map(group => (
            <div
              className={
                'knowledge-graph-group' +
                (selectedGroup?.objectType === group.objectType ? ' is-selected' : '')
              }
              key={group.objectType}
              style={{
                left: group.x,
                top: group.y,
                width: group.width,
                height: group.height,
                borderTopColor: knowledgeGraphTypeColor(group.colorIndex),
              }}
            >
              <div className="knowledge-graph-group-heading rb-type-meta">
                <span
                  className="knowledge-graph-swatch"
                  style={{ background: knowledgeGraphTypeColor(group.colorIndex) }}
                  aria-hidden="true"
                />
                <span>{group.label}</span>
                <span className="knowledge-tabular">{group.count}</span>
              </div>
            </div>
          ))}
          {layout.nodes.map((position, index) => {
            const node = nodeById.get(position.id);
            if (!node) return null;
            const isSelected = node.claimId === selectedClaimId;
            const colorIndex = layout.groups.findIndex(
              group => group.objectType === node.objectType
            );
            return (
              <Button
                layout="unstyled"
                key={node.id}
                ref={element => {
                  if (element) nodeRefs.current.set(node.id, element);
                  else nodeRefs.current.delete(node.id);
                }}
                className={nodeClass(node, isSelected)}
                style={{
                  left: position.x,
                  top: position.y,
                  width: GRAPH_NODE_WIDTH,
                  height: GRAPH_NODE_HEIGHT,
                }}
                disabled={readOnly}
                tabIndex={readOnly ? -1 : index === activeIndex ? 0 : -1}
                aria-pressed={isSelected}
                aria-label={'Select knowledge: ' + node.text}
                title={node.text}
                onFocus={() => setFocusIndex(index)}
                onKeyDown={event => handleNodeKeyDown(event, index)}
                onClick={() => onSelectClaim(node.claimId)}
              >
                <span
                  className="knowledge-graph-node-accent"
                  style={{ background: knowledgeGraphTypeColor(colorIndex) }}
                  aria-hidden="true"
                />
                <span className="knowledge-graph-node-copy">
                  <span className="knowledge-graph-node-text rb-type-body-sm">{node.text}</span>
                  <span className="knowledge-graph-node-meta rb-type-micro">
                    {basisLabel(node.epistemicClass)}
                    <span aria-hidden="true"> · </span>
                    {node.evidenceCount} {node.evidenceCount === 1 ? 'source' : 'sources'}
                  </span>
                </span>
              </Button>
            );
          })}
        </div>
      </div>
      <KnowledgeGraphLegend
        groups={layout.groups.map(group => ({
          key: group.objectType,
          label: group.label,
          count: group.count,
          color: knowledgeGraphTypeColor(group.colorIndex),
        }))}
        relationships={model.relationshipTypes.map(summary => ({
          key: summary.relationshipType,
          label: summary.label,
          count: summary.count,
        }))}
        selectedKey={selectedGroup?.objectType ?? null}
        onSelectGroup={onSelectType}
        disabled={readOnly}
      />
    </section>
  );
}

/** The node grid columns; Last seen names the display zone in the header, not each cell. */
function nodeColumns(timeZone: string | undefined): ColDef<KnowledgeGraphNode>[] {
  return [
    { field: 'text', headerName: 'Knowledge', flex: 2, minWidth: 260 },
    { field: 'objectTypeLabel', headerName: 'Page type', minWidth: 170 },
    {
      headerName: 'Memory',
      valueGetter: params => basisLabel(params.data?.epistemicClass),
      minWidth: 120,
    },
    { field: 'evidenceCount', headerName: 'Evidence', minWidth: 110 },
    { field: 'connectionCount', headerName: 'Connections', minWidth: 130 },
    {
      headerName: zonedHeader('Last seen', timeZone),
      valueGetter: params => ageLabel(params.data?.asOf, timeZone, { withZoneName: false }),
      minWidth: 120,
    },
  ];
}

type KnowledgeGraphEdgeRow = KnowledgeGraphEdge & { sourceText: string; targetText: string };

const edgeColumns: ColDef<KnowledgeGraphEdgeRow>[] = [
  { field: 'sourceText', headerName: 'From', flex: 2, minWidth: 240 },
  { field: 'relationshipLabel', headerName: 'Relationship', minWidth: 190 },
  { field: 'targetText', headerName: 'To', flex: 2, minWidth: 240 },
];

export function KnowledgeGraphList({
  model,
  onSelectClaim,
}: {
  model: KnowledgeGraphModel;
  onSelectClaim: (claimId: string) => void;
}) {
  const zone = useDisplayTimeZone();
  const columns = useMemo(() => nodeColumns(zone), [zone]);
  const nodeById = useMemo(() => new Map(model.nodes.map(node => [node.id, node])), [model.nodes]);
  const edgeRows = useMemo<KnowledgeGraphEdgeRow[]>(
    () =>
      model.edges.map(edge => ({
        ...edge,
        sourceText: nodeById.get(edge.source)?.text ?? edge.source,
        targetText: nodeById.get(edge.target)?.text ?? edge.target,
      })),
    [model.edges, nodeById]
  );
  return (
    <div className="knowledge-graph-list">
      <ResearchTable
        ariaLabel="Knowledge graph nodes"
        rows={model.nodes}
        columns={columns}
        getRowId={node => node.id}
        height={420}
        onRowClick={node => onSelectClaim(node.claimId)}
        emptyTitle="No knowledge nodes on this page"
        emptyBody="Clear the search or choose another profile."
      />
      <ResearchTable
        ariaLabel="Knowledge graph connections"
        rows={edgeRows}
        columns={edgeColumns}
        getRowId={edge => edge.id}
        height={300}
        emptyTitle="No recorded connections on this page"
        emptyBody="Only recorded relationships between the visible knowledge are listed."
      />
    </div>
  );
}

type RailConnection = {
  id: string;
  direction: 'Outgoing relationship' | 'Incoming relationship';
  type: string;
  claimId: string;
  text: string;
  groupLabel: string;
};

export type KnowledgeGraphDetailRailProps = {
  model: KnowledgeGraphModel;
  claim?: KnowledgeClaim;
  detail?: KnowledgeClaimDetail;
  detailLoading: boolean;
  detailError: boolean;
  selectedType?: string;
  onSelectClaim: (claimId: string) => void;
  onOpenClaim: (claimId: string) => void;
  onClearSelection: () => void;
};

export function KnowledgeGraphDetailRail({
  model,
  claim,
  detail,
  detailLoading,
  detailError,
  selectedType,
  onSelectClaim,
  onOpenClaim,
  onClearSelection,
}: KnowledgeGraphDetailRailProps) {
  const zone = useDisplayTimeZone();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const nodeById = useMemo(() => new Map(model.nodes.map(node => [node.id, node])), [model.nodes]);
  const selectedNode = claim
    ? model.nodes.find(node => node.claimId === claim.claim_id)
    : undefined;
  const selectedGroup = selectedType ? layoutGroup(model, selectedType) : undefined;
  const chain = detail ? projectBeliefChain(detail) : undefined;
  const external = Boolean(claim) && !selectedNode;
  const connections: RailConnection[] = useMemo(() => {
    if (claim && selectedNode) {
      return model.edges
        .filter(edge => edge.source === selectedNode.id || edge.target === selectedNode.id)
        .map(edge => {
          const outgoing = edge.source === selectedNode.id;
          const endpoint = nodeById.get(outgoing ? edge.target : edge.source)!;
          return {
            id: edge.id,
            direction: outgoing ? 'Outgoing relationship' : 'Incoming relationship',
            type: edge.relationshipLabel,
            claimId: endpoint.claimId,
            text: endpoint.text,
            groupLabel: endpoint.objectTypeLabel,
          };
        });
    }
    if (claim && external) {
      return (detail?.relationships ?? []).flatMap(relationship => {
        const outgoing = relationship.source_projection_id === claim.projection_id;
        const incoming = relationship.target_projection_id === claim.projection_id;
        if (!outgoing && !incoming) return [];
        const endpoint = outgoing ? relationship.target : relationship.source;
        if (!endpoint?.claim_id) return [];
        const node = model.nodes.find(item => item.claimId === endpoint.claim_id);
        return [
          {
            id: relationship.id,
            direction: (outgoing
              ? 'Outgoing relationship'
              : 'Incoming relationship') as RailConnection['direction'],
            type: humanize(relationship.relationship_type),
            claimId: endpoint.claim_id,
            text: endpoint.text ?? subjectLabel(endpoint.subject_ref),
            groupLabel: node?.objectTypeLabel ?? humanize(endpoint.object_type),
          },
        ];
      });
    }
    return [];
  }, [claim, detail, external, model.edges, model.nodes, nodeById, selectedNode]);
  const connectedGroupLabels = new Set(connections.map(connection => connection.groupLabel));
  const unconnectedGroups = model.objectTypes.filter(
    summary => !connectedGroupLabels.has(summary.label)
  );
  const quote = quotedInteraction(claim);
  const claimId = claim?.claim_id;

  useEffect(() => {
    if (claimId) headingRef.current?.focus();
  }, [claimId]);

  if (!claim && !selectedGroup && !detailError && !detailLoading) return null;

  return (
    <aside className="knowledge-graph-rail" role="complementary" aria-label="Map selection details">
      <div className="knowledge-inspector-heading">
        <p className="rb-type-micro">{claim ? 'Selected knowledge' : 'Selected group'}</p>
        <IconButton
          icon="close"
          label="Clear selection"
          variant="ghost"
          size={44}
          onClick={onClearSelection}
        />
      </div>
      {!claim && !selectedGroup && detailError ? (
        <EmptyState
          glyph="search"
          title="This accepted claim is no longer available"
          body="It may have been withdrawn or you may no longer have access. No claim details were shown."
        >
          <Button label="Return to knowledge" icon="refresh" onClick={onClearSelection} />
        </EmptyState>
      ) : !claim && !selectedGroup ? (
        <div className="knowledge-graph-chain-loading">
          <Skeleton height={20} />
          <Skeleton height={16} />
          <Skeleton height={16} />
        </div>
      ) : null}
      {claim ? (
        <>
          <div className="knowledge-selection-summary">
            <h3 className="rb-type-title-sm rb-focus-ring" ref={headingRef} tabIndex={-1}>
              {claim.text}
            </h3>
            <p className="rb-type-body-sm">
              {basisLabel(claim.epistemic_class)} · Revision {claim.revision_number} ·{' '}
              {humanize(claim.object_type)}
            </p>
            <div className="knowledge-chip-row">
              <Pill label={`Revision ${claim.revision_number}`} tone="neutral" />
              <Pill
                label={
                  claim.valid_until && new Date(claim.valid_until).getTime() <= Date.now()
                    ? 'Stale'
                    : 'Current'
                }
                tone={
                  claim.valid_until && new Date(claim.valid_until).getTime() <= Date.now()
                    ? 'warning'
                    : 'success'
                }
              />
              <Pill
                label={
                  claim.usage?.count
                    ? `Used ${claim.usage.count} times · ${ageLabel(claim.usage.last_used_at, zone)}`
                    : 'Not used by Binah yet'
                }
                tone="neutral"
              />
            </div>
            {external ? (
              <p className="knowledge-map-page-note rb-type-body-sm">
                Selected knowledge is outside this map page.
              </p>
            ) : null}
          </div>
          <section className="knowledge-selection-evidence">
            <h4 className="rb-type-meta">Evidence</h4>
            {claim.evidence.length ? (
              <>
                <p className="rb-type-body-sm">
                  {sourceLabel(claim.evidence[0].source_type)} · {ageLabel(claim.as_of, zone)}
                </p>
                <EvidenceList evidence={claim.evidence} />
              </>
            ) : (
              <p className="rb-type-body-sm">No cited source is recorded for this claim.</p>
            )}
            {quote?.quote ? (
              <blockquote className="rb-type-body-sm">
                {quote.speaker ? `${quote.speaker}: ` : ''}“{quote.quote}”
              </blockquote>
            ) : null}
            {locatorLabel(claim.evidence[0]?.locator) ? (
              <p className="rb-type-micro">{locatorLabel(claim.evidence[0]?.locator)}</p>
            ) : null}
          </section>
          <section className="knowledge-graph-chain" aria-label="Chain of belief">
            <h4 className="rb-type-meta">Chain of belief</h4>
            {detailError ? (
              <p className="rb-type-body-sm">
                The recorded chain could not be loaded. Nothing was substituted.
              </p>
            ) : detailLoading || !chain ? (
              <div className="knowledge-graph-chain-loading">
                <Skeleton height={16} />
                <Skeleton height={16} />
                <Skeleton height={16} />
              </div>
            ) : (
              <ol>
                {chain.steps.map((step, index) => (
                  <li
                    key={step.id}
                    className={
                      `knowledge-graph-chain-step is-${step.kind}` + (step.empty ? ' is-empty' : '')
                    }
                  >
                    <span className="knowledge-graph-chain-marker" aria-hidden="true">
                      {index + 1}
                    </span>
                    <div>
                      <strong className="rb-type-body-sm">{step.title}</strong>
                      <p className="rb-type-body-sm">
                        {step.kind === 'evidence'
                          ? evidenceSourceLine(step.evidence)
                          : step.detail}
                      </p>
                      {step.occurredAt ? (
                        <small className="rb-type-micro">{shortDate(step.occurredAt, zone)}</small>
                      ) : null}
                      {step.evidence.length ? <EvidenceList evidence={step.evidence} /> : null}
                    </div>
                  </li>
                ))}
              </ol>
            )}
          </section>
          <section className="knowledge-graph-connections">
            <div className="knowledge-card-heading">
              <h4 className="rb-type-meta">Direct connections</h4>
              <span className="rb-type-meta knowledge-tabular">{connections.length}</span>
            </div>
            {connections.length ? (
              connections.map(connection => (
                <Button
                  layout="unstyled"
                  className="knowledge-connection-row rb-focus-ring"
                  key={connection.id}
                  aria-label={'Follow connection: ' + connection.text}
                  onClick={() => onSelectClaim(connection.claimId)}
                >
                  <span className="knowledge-connection-type rb-type-micro">
                    {connection.direction} · {connection.type}
                  </span>
                  <span className="rb-type-body-sm">{connection.text}</span>
                  <span className="knowledge-connection-group rb-type-meta">
                    {connection.groupLabel}
                    <DcIcon name="arrow" size={16} />
                  </span>
                </Button>
              ))
            ) : (
              <p className="rb-type-body-sm">No recorded direct connections yet.</p>
            )}
          </section>
          <section className="knowledge-graph-unconnected">
            <h4 className="rb-type-meta">No direct connection</h4>
            <p className="rb-type-body-sm">
              {unconnectedGroups.length
                ? unconnectedGroups.map(summary => summary.label).join(' · ')
                : 'Every visible group connects to this selection.'}
            </p>
          </section>
          <Button
            label="Open belief chain"
            variant="secondary"
            icon="arrow"
            onClick={() => onOpenClaim(claim.claim_id)}
          />
        </>
      ) : selectedGroup ? (
        <>
          <div className="knowledge-selection-summary">
            <h3 className="rb-type-title-sm rb-focus-ring" ref={headingRef} tabIndex={-1}>
              {selectedGroup.label}
            </h3>
            <p className="rb-type-body-sm">
              {selectedGroup.count} knowledge {selectedGroup.count === 1 ? 'node' : 'nodes'} ·{' '}
              {
                model.edges.filter(edge => {
                  const source = nodeById.get(edge.source);
                  const target = nodeById.get(edge.target);
                  return (
                    source?.objectType === selectedGroup.objectType &&
                    target?.objectType === selectedGroup.objectType
                  );
                }).length
              }{' '}
              connections inside this group
            </p>
          </div>
          <section className="knowledge-graph-connections">
            <h4 className="rb-type-meta">Knowledge in this group</h4>
            {model.nodes
              .filter(node => node.objectType === selectedGroup.objectType)
              .map(node => (
                <Button
                  layout="unstyled"
                  className="knowledge-connection-row rb-focus-ring"
                  key={node.id}
                  aria-label={'Follow connection: ' + node.text}
                  onClick={() => onSelectClaim(node.claimId)}
                >
                  <span className="rb-type-body-sm">{node.text}</span>
                  <span className="knowledge-connection-group rb-type-meta">
                    {node.evidenceCount} {node.evidenceCount === 1 ? 'source' : 'sources'}
                    <DcIcon name="arrow" size={16} />
                  </span>
                </Button>
              ))}
          </section>
        </>
      ) : null}
    </aside>
  );
}

function layoutGroup(model: KnowledgeGraphModel, objectType: string) {
  const summary = model.objectTypes.find(item => item.objectType === objectType);
  return summary
    ? { objectType: summary.objectType, label: summary.label, count: summary.count }
    : undefined;
}
