import { countLabel } from '@/components/countLabels';
import { Button } from '@/design-system';
import { useState, type ReactNode } from 'react';
import { humanize } from '../knowledgeFormat';
import {
  KnowledgeGraphLegend,
  type KnowledgeLegendGroup,
  type KnowledgeLegendRelationship,
} from '../KnowledgeGraphLegend';
import {
  WikiGraphCanvas,
  type GraphCanvasEdge,
  type GraphCanvasGroup,
  type GraphCanvasNode,
} from './WikiGraphCanvas';
import { WikiGraphGroupPanel } from './WikiGraphGroupPanel';
import {
  graphCacheKey,
  historicalRevision,
  revisionCompositionKey,
  type PageDestination,
  type ReaderContext,
  type ReaderDocument,
} from './companyBrainReaderState';
import {
  libraryEdgeKey,
  type LibraryGraphController,
  type LibraryGraphSnapshot,
} from './useCompanyBrainLibraryGraph';
import {
  businessTypeSchema,
  type BrainBehaviour,
  type BrainGroup,
  type BusinessType,
  type CatalogEntry,
  type CatalogPage,
  type Link,
  type LinkPage,
} from './wikiCatalogContracts';
import type { LibraryEdge } from './wikiLibraryGraphContracts';
import type { GraphPreview, GraphPreviewGroup } from './wikiGraphPreviewContracts';
import { LoadingElapsed, useElapsedSeconds } from './wikiLoadingProgress';
import type { LinksOperation } from './useCompanyBrainReader';

export type GraphEntry = Pick<CatalogEntry, 'page_key' | 'title' | 'classification'>;
export type GraphPage = Pick<LinkPage, 'links' | 'truncated' | 'history_availability'> & {
  pagination: Pick<LinkPage['pagination'], 'complete'>;
};
/** Graph settings shared by the canvas and the right rail; one state in the panel. */
export type GraphViewState = {
  highlight: string;
  labels: boolean;
  needsHome: boolean;
  mode: 'whole' | 'around';
  depth: 1 | 2;
  hidden: GroupKind[];
  /** The page under the cursor: last hovered node or keyboard-focused list item. */
  subject: string | null;
};
export const INITIAL_GRAPH_VIEW: GraphViewState = {
  highlight: '',
  labels: true,
  needsHome: true,
  mode: 'whole',
  depth: 1,
  hidden: [],
  subject: null,
};
/**
 * One class, one group. `company` stays a legal wire value for rows written before
 * the 2026-10-26 ruling, but it is an alias of `account` and never a second group;
 * `businessKind` is where that alias is resolved.
 */
export type RoleGroupKind =
  | 'role_self'
  | 'role_competitor'
  | 'role_customer'
  | 'role_prospect'
  | 'role_partner'
  | 'role_other'
  | 'role_none';
/**
 * A filing group: the six groups the six agreed Brain page groups arrange the library by.
 * Prefixed so a group can never be mistaken for the `BusinessType` of the same spelling
 * (`company`, `segment`), which keeps resolving exactly as it did.
 */
export type BrainGroupKind =
  | 'brain_company'
  | 'brain_market'
  | 'brain_story'
  | 'brain_motion'
  | 'brain_memory'
  | 'brain_support';
export type GroupKind =
  | Exclude<BusinessType, 'company' | 'account'>
  | RoleGroupKind
  | BrainGroupKind;
/**
 * The six filing groups, in the order Mark fixed on 2026-11-06. Both the tree and the
 * legend read this order, so a typed group cannot drift between the rail and the canvas;
 * it is declared first in `GROUP_LABELS` for the same reason.
 */
export const BRAIN_GROUP_KINDS: readonly BrainGroupKind[] = [
  'brain_company',
  'brain_market',
  'brain_story',
  'brain_motion',
  'brain_memory',
  'brain_support',
];
export const GROUP_LABELS: Record<GroupKind, string> = {
  brain_company: 'Company',
  brain_market: 'Market',
  brain_story: 'Story',
  brain_motion: 'Motion',
  brain_memory: 'Memory',
  brain_support: 'Support',
  role_self: 'Self',
  role_competitor: 'Competitors',
  role_customer: 'Customers',
  role_prospect: 'Prospects',
  role_partner: 'Partners',
  role_other: 'Other',
  role_none: 'Organizations',
  person: 'People',
  segment: 'Segments',
  concept: 'Concepts',
  fact: 'Facts',
  play: 'Plays',
  brief: 'Briefs',
  outcome: 'Outcomes',
  source: 'Sources',
  agent: 'Agents',
  unclassified: 'Unclassified',
};
/**
 * How a typed page is kept current, in the reader's own words. The words are part of the
 * copy contract (`docs/brain-wiki-vocabulary.md`), so they are declared here once and
 * matched character for character there.
 */
export const BEHAVIOUR_LABELS: Record<BrainBehaviour, string> = {
  evergreen: 'Evergreen',
  learned: 'Learned',
  log: 'Log',
};
/** The group kind for a wire group key. */
export function brainKind(group: BrainGroup): BrainGroupKind {
  return `brain_${group}` as BrainGroupKind;
}
type GraphFilters = Pick<GraphViewState, 'hidden' | 'needsHome'>;
/** A role as the catalog sends it (an object) or as the graph preview sends it (its name). */
export type RoleInput =
  | string
  | {
      role: string;
      status: 'accepted' | 'proposed';
      valid_from?: string | null;
      valid_to?: string | null;
    };
const ROLE_PRIORITY: ReadonlyArray<readonly [string, RoleGroupKind]> = [
  ['self', 'role_self'],
  ['competitor', 'role_competitor'],
  ['customer', 'role_customer'],
  ['prospect', 'role_prospect'],
  ['partner', 'role_partner'],
];
/**
 * The group an organization belongs to: its accepted current role, by priority (self,
 * competitor, customer, prospect, partner, then any other accepted role). A proposed role
 * and the `unknown` placeholder never place a page; those pages need a role.
 */
export function roleGroup(
  roles?: ReadonlyArray<RoleInput> | null,
  now = Date.now()
): RoleGroupKind {
  const accepted = new Set<string>();
  for (const entry of roles ?? []) {
    if (typeof entry === 'string') accepted.add(entry);
    else if (entry.status === 'accepted') {
      const start = entry.valid_from == null ? null : Date.parse(entry.valid_from);
      const end = entry.valid_to == null ? null : Date.parse(entry.valid_to);
      if (
        (start !== null && (!Number.isFinite(start) || start > now)) ||
        (end !== null && (!Number.isFinite(end) || end <= now)) ||
        (start !== null && end !== null && end < start)
      )
        continue;
      accepted.add(entry.role);
    }
  }
  for (const [role, group] of ROLE_PRIORITY) if (accepted.has(role)) return group;
  for (const role of accepted) if (role !== 'unknown') return 'role_other';
  return 'role_none';
}
/**
 * Which group a page draws in. A page whose type carries a filing group draws there, before
 * any type or role branch, so the tree, the rail, the canvas and the legend cannot disagree.
 * Organizations (`account`, and its legacy alias `company`) otherwise group by role; every
 * other class keeps its own group.
 */
/**
 * Wire labels that are not a `BusinessType` but name the same population. The payload's
 * `source_document` subject type and the legacy `company`/`companies` labels all reach the
 * preview as raw wire kinds; resolving them here is what keeps a preview node and a
 * catalog row of the same population in one group rather than splitting it in two.
 */
export const WIRE_KIND_ALIASES: Record<string, string> = {
  company: 'account',
  companies: 'account',
  source_document: 'source',
};
export function businessKind(
  kind: string,
  roles?: ReadonlyArray<RoleInput> | null,
  brainGroup?: BrainGroup | null
): GroupKind {
  if (brainGroup) return brainKind(brainGroup);
  // A wire label that names the same population resolves before any group comparison.
  const resolved = WIRE_KIND_ALIASES[kind.toLowerCase()] ?? kind;
  if (resolved === 'company' || resolved === 'account') return roleGroup(roles);
  // Idempotent: a canvas node's kind is already a resolved group.
  return (Object.keys(GROUP_LABELS) as string[]).includes(resolved)
    ? (resolved as GroupKind)
    : 'unclassified';
}
/** The group of one catalog entry. */
export function entryGroup(entry: Pick<CatalogEntry, 'classification'>): GroupKind {
  const brain = entry.classification.brain_type;
  if (brain) return brainKind(brain.group);
  return businessKind(entry.classification.type, entry.classification.roles);
}
function shownBy(view: GraphFilters, entry: Pick<CatalogEntry, 'classification'>): boolean {
  return (
    !view.hidden.includes(entryGroup(entry)) &&
    (view.needsHome || entry.classification.filing.state !== 'needs_home')
  );
}
/**
 * The bounded aggregate payload as a canvas model. Nothing is synthesized: every node and
 * edge comes from the one response, and the backend already dropped edges whose endpoint
 * the caps left out.
 */
export type PreviewGraphModel = {
  nodes: GraphCanvasNode[];
  edges: GraphCanvasEdge[];
  /** The folded populations this payload carries; empty for an unfolded preview. */
  groups: GraphCanvasGroup[];
};
const grouped = new Intl.NumberFormat('en-US');
/** The population identity the payload's groups and the walk's pages are compared by. */
export function foldIdentity(store: string, kind: string): string {
  const key = kind.toLowerCase();
  return `${store}:${store === 'projection' ? WIRE_KIND_ALIASES[key] ?? key : key}`;
}
/** The population identity of one walked page: its store, then its own type key. */
export function entryFoldIdentity(
  entry: Pick<CatalogEntry, 'authority_kind' | 'classification'>
): string {
  const store = entry.authority_kind === 'native_brain' ? 'native' : 'projection';
  return foldIdentity(store, entry.classification.brain_type?.key ?? entry.classification.type);
}
/**
 * A group's own label: the plain-language kind label and its true count. Two groups can
 * resolve to one filing group (`icp` and `persona` both file under Company), and then the
 * shared label would name neither population, so each falls back to its raw kind's words.
 */
export function groupLabel(
  group: GraphPreviewGroup,
  groups: ReadonlyArray<GraphPreviewGroup>
): string {
  const kind = businessKind(group.kind, undefined, group.page_group ?? null);
  const sameKind = groups.filter(
    other => businessKind(other.kind, undefined, other.page_group ?? null) === kind
  );
  const label = sameKind.length === 1 ? GROUP_LABELS[kind] : humanize(group.kind);
  return `${label} - ${grouped.format(group.count)}`;
}

export function previewGraphModel(preview: GraphPreview | null): PreviewGraphModel | null {
  if (!preview) return null;
  const groups = preview.groups ?? [];
  return {
    nodes: [
      ...preview.nodes.map(node => ({
        subjectKey: node.id,
        displayName: node.label,
        kind: businessKind(node.kind, node.roles, node.group),
      })),
      ...groups.map(group => ({
        subjectKey: group.id,
        displayName: groupLabel(group, groups),
        kind: businessKind(group.kind, undefined, group.page_group ?? null),
        group: {
          id: group.id,
          store: group.store,
          kind: group.kind,
          count: group.count,
        } satisfies GraphCanvasGroup,
      })),
    ],
    edges: preview.edges.map(edge => ({
      id: `${edge.src}->${edge.dst}:${edge.kind}`,
      source: edge.src,
      target: edge.dst,
      ...(edge.weight !== undefined ? { weight: edge.weight } : {}),
    })),
    groups: groups.map(group => ({
      id: group.id,
      store: group.store,
      kind: group.kind,
      count: group.count,
    })),
  };
}

/**
 * Whether the cursor walk has earned the canvas from the bounded first paint.
 *
 * The payload and the walk read two different windows of one library, so "the walk has a
 * node" is not the same as "the walk draws more". The payload used to be discarded the
 * moment the walk produced a single page, which is how a 500-page, 2 000-link response
 * became one lonely dot with no links: the client received the graph and threw it away.
 * The walk takes over only when it covers at least as many pages *and* at least as many
 * links, so what the canvas shows never shrinks as enrichment proceeds.
 */
export function walkSupersedesPreview(
  preview: GraphPreview | null,
  walk: { nodes: ReadonlyArray<unknown>; edges: ReadonlyArray<unknown> }
): boolean {
  if (!preview) return true;
  // A folded payload is the first view, not a bounded sample of one: its groups stand for
  // populations the walk cannot redraw, so the walk merges into it instead of replacing it.
  if (preview.groups?.length) return false;
  return (
    walk.nodes.length >= preview.coverage.node_count &&
    walk.edges.length >= preview.coverage.edge_count
  );
}

/**
 * The union of a folded payload and the walk's own pages.
 *
 * A folded preview draws its non-folded pages plus one node per population. The walk
 * enriches it with pages the payload did not draw and edges it did not carry, while a
 * walked page of a folded population stays in its group: its edges are already the
 * payload's aggregated group edges, so drawing them again would rebuild the star the fold
 * exists to prevent. The group's count stays the payload's true population, never a count
 * of the walked window.
 */
export function foldedGraphModel(
  preview: PreviewGraphModel,
  walk: LibraryGraphSnapshot,
  hidden: readonly GroupKind[]
): PreviewGraphModel {
  const folded = new Set(preview.groups.map(group => foldIdentity(group.store, group.kind)));
  const nodes = [...preview.nodes];
  const known = new Set(nodes.map(node => node.subjectKey));
  for (const node of walk.nodes) {
    if (folded.has(entryFoldIdentity(node))) continue;
    if (known.has(node.page_key)) continue;
    known.add(node.page_key);
    nodes.push({ subjectKey: node.page_key, displayName: node.title, kind: entryGroup(node) });
  }
  const edges = [...preview.edges];
  const edgeIds = new Set(edges.map(edge => edge.id));
  for (const edge of walk.edges) {
    if (edge.resolution !== 'resolved' || edge.target_page_key === null) continue;
    if (!known.has(edge.source_page_key) || !known.has(edge.target_page_key)) continue;
    const key = libraryEdgeKey(edge);
    if (edgeIds.has(key)) continue;
    edgeIds.add(key);
    edges.push({ id: key, source: edge.source_page_key, target: edge.target_page_key });
  }
  return visiblePreview({ nodes, edges, groups: preview.groups }, hidden);
}

/**
 * The header for a folded first view: the library's true page total, how many pages are
 * drawn individually, and how many the groups stand for. A capped payload is never
 * described as the whole library, and a folded one is never described as "500 pages".
 */
export function foldedHeader(preview: GraphPreview): string {
  const { coverage } = preview;
  const groups = preview.groups ?? [];
  const groupedCount = coverage.grouped_count ?? groups.reduce((sum, group) => sum + group.count, 0);
  const drawn = grouped.format(coverage.node_count);
  const foldedCount = grouped.format(groupedCount);
  if (coverage.node_total === null) return `${drawn} pages drawn, ${foldedCount} grouped`;
  return `${grouped.format(coverage.node_total)} pages: ${drawn} drawn, ${foldedCount} grouped`;
}

/**
 * The honest words for a bounded preview. A capped payload is never described as the
 * whole graph: it names what is drawn and how much the library actually holds, and the
 * session keeps loading pages behind it.
 */
export function previewCapMessage(preview: GraphPreview | null): string {
  if (!preview || !preview.coverage.truncated) return '';
  const { coverage } = preview;
  const groups = preview.groups ?? [];
  const pages =
    coverage.node_total === null
      ? countLabel(coverage.node_count, 'page')
      : `${grouped.format(coverage.node_count)} of ${grouped.format(coverage.node_total)} pages`;
  const links =
    coverage.edge_total === null
      ? countLabel(coverage.edge_count, 'link')
      : `${grouped.format(coverage.edge_count)} of ${grouped.format(coverage.edge_total)} links`;
  if (groups.length) {
    const foldedCount = coverage.grouped_count ?? groups.reduce((sum, group) => sum + group.count, 0);
    return `Showing ${pages} and ${links}, with ${grouped.format(foldedCount)} pages folded into ${countLabel(groups.length, 'group')}. The library is larger than this first view, so Load more pages reads the rest.`;
  }
  return `Showing the first ${pages} and ${links}. The library is larger than this first view, so more pages load as you go.`;
}

/**
 * One legend entry per group the drawn pages hold, in taxonomy order, with the payload's
 * own count. The swatch is the same classification dot the canvas node and the rail row
 * use, so a legend entry can never disagree with the colour it explains. A group the
 * payload does not hold gets no entry: the legend never invents a key.
 */
export function legendGroupsForDrawn(
  nodes: ReadonlyArray<{ kind: string }>
): KnowledgeLegendGroup[] {
  const counts = new Map<string, number>();
  for (const node of nodes) {
    const kind = businessKind(node.kind);
    counts.set(kind, (counts.get(kind) ?? 0) + 1);
  }
  return (Object.keys(GROUP_LABELS) as GroupKind[])
    .filter(type => counts.has(type))
    .map(type => ({
      key: type,
      label: GROUP_LABELS[type],
      count: counts.get(type) ?? 0,
      swatchClassName: `company-brain-group-dot is-${type}`,
    }));
}
/**
 * The legend for a folded first view: the true population per kind. A group node counts its
 * population rather than itself and is marked "grouped"; a page drawn individually counts
 * one. A hidden group keeps its entry and its true number, so a toggle can bring it back.
 */
export function legendGroupsForFolded(model: PreviewGraphModel): KnowledgeLegendGroup[] {
  const counts = new Map<string, { count: number; grouped: boolean }>();
  for (const node of model.nodes) {
    const kind = businessKind(node.kind);
    const entry = counts.get(kind) ?? { count: 0, grouped: false };
    if (node.group) {
      entry.count += node.group.count;
      entry.grouped = true;
    } else {
      entry.count += 1;
    }
    counts.set(kind, entry);
  }
  return (Object.keys(GROUP_LABELS) as GroupKind[])
    .filter(type => counts.has(type))
    .map(type => {
      const entry = counts.get(type) ?? { count: 0, grouped: false };
      return {
        key: type,
        label: GROUP_LABELS[type],
        count: entry.count,
        swatchClassName: `company-brain-group-dot is-${type}`,
        ...(entry.grouped ? { grouped: true } : {}),
      };
    });
}
/**
 * The catalog's server-side classification filter a folded group's pages are browsed by.
 *
 * Browse must be the catalog's own read, not a client-side re-filter: the filter key has to
 * be a classification facet the catalog measured, so a group whose kind has no measured
 * facet offers no action instead of a filter that reads nothing. A projection kind is
 * looked up raw first and then through its wire alias, because the alias (`company` to
 * `account`) is how the same population is spelled in the walk and in the catalog.
 */
export function browseFilterFor(
  group: Pick<GraphCanvasGroup, 'store' | 'kind'>,
  catalog: Pick<CatalogPage, 'facets'> | null
): BusinessType | null {
  if (!catalog) return null;
  const candidates =
    group.store === 'projection'
      ? [group.kind, WIRE_KIND_ALIASES[group.kind.toLowerCase()]]
      : [group.kind];
  for (const candidate of candidates) {
    if (!candidate) continue;
    const facet = catalog.facets.classifications.find(row => row.key === candidate);
    if (!facet) continue;
    const parsed = businessTypeSchema.safeParse(facet.key);
    if (parsed.success) return parsed.data;
  }
  return null;
}
/**
 * One legend chip per relationship type the drawn links carry, most common first. The
 * label is the surface's existing rule (`humanize`, with a recorded mention's absent type
 * reading "Mentions"), so no wire key reaches the legend.
 */
export function legendRelationshipsForDrawn(
  types: ReadonlyArray<string | null | undefined>
): KnowledgeLegendRelationship[] {
  const counts = new Map<string, number>();
  for (const type of types) {
    const label = humanize(type ?? 'mentions');
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return [...counts.entries()]
    .map(([label, count]) => ({ key: label, label, count }))
    .sort((left, right) => right.count - left.count || left.label.localeCompare(right.label));
}
/**
 * The first view's drawn pages and their released links, minus any group the view hides.
 * The preview used to ignore `hidden`, so the rail's Groups controls did nothing while the
 * first view was on screen; a legend toggle must filter, and this is the filter.
 */
export function visiblePreview(
  model: PreviewGraphModel,
  hidden: readonly GroupKind[]
): PreviewGraphModel {
  if (!hidden.length) return model;
  const hiddenKinds = new Set<string>(hidden);
  const nodes = model.nodes.filter(node => !hiddenKinds.has(node.kind));
  const keys = new Set(nodes.map(node => node.subjectKey));
  const hiddenGroupIds = new Set(
    model.nodes.filter(node => node.group && hiddenKinds.has(node.kind)).map(node => node.group!.id)
  );
  return {
    nodes,
    edges: model.edges.filter(edge => keys.has(edge.source) && keys.has(edge.target)),
    groups: model.groups.filter(group => !hiddenGroupIds.has(group.id)),
  };
}
/** Nodes the settings leave visible, and the released edges between two visible nodes. */
export function visibleLibrary(
  graph: LibraryGraphSnapshot,
  view: GraphFilters
): LibraryGraphSnapshot {
  const nodes = graph.nodes.filter(node => shownBy(view, node));
  const keys = new Set(nodes.map(node => node.page_key));
  return {
    nodes,
    edges: graph.edges.filter(
      edge =>
        keys.has(edge.source_page_key) &&
        edge.target_page_key !== null &&
        keys.has(edge.target_page_key)
    ),
  };
}
/**
 * The whole-library model: one node per loaded server node and one edge per released,
 * resolved server edge between drawn nodes. Nothing is synthesized. The edge id is the
 * edge itself, so a cited factual relationship and a page mention between the same two
 * pages stay distinct.
 */
export function libraryGraphModel(
  nodes: CatalogEntry[],
  edges: LibraryEdge[]
): { nodes: GraphCanvasNode[]; edges: Array<GraphCanvasEdge & { origin: LibraryEdge }> } {
  const keys = new Set(nodes.map(node => node.page_key));
  return {
    nodes: nodes.map(node => ({
      subjectKey: node.page_key,
      displayName: node.title,
      kind: entryGroup(node),
    })),
    edges: edges
      .filter(
        edge =>
          edge.resolution === 'resolved' &&
          edge.target_page_key !== null &&
          keys.has(edge.source_page_key) &&
          keys.has(edge.target_page_key)
      )
      .map(edge => ({
        id: libraryEdgeKey(edge),
        source: edge.source_page_key,
        target: edge.target_page_key!,
        origin: edge,
      })),
  };
}

export function catalogGraphModel(
  entries: GraphEntry[],
  pages: GraphPage[]
): { nodes: GraphCanvasNode[]; edges: Array<GraphCanvasEdge & { origin: Link }> } {
  const nodes = new Map(
    entries.map(entry => [
      entry.page_key,
      {
        subjectKey: entry.page_key,
        displayName: entry.title,
        kind: entryGroup(entry),
      },
    ])
  );
  const edges = new Map<string, GraphCanvasEdge & { origin: Link }>();
  for (const page of pages)
    for (const link of page.links) {
      if (link.resolution !== 'resolved' || !link.target_page_key) continue;
      if (!nodes.has(link.source_page_key))
        nodes.set(link.source_page_key, {
          subjectKey: link.source_page_key,
          displayName: 'Linked page',
          kind: 'unclassified',
        });
      if (!nodes.has(link.target_page_key))
        nodes.set(link.target_page_key, {
          subjectKey: link.target_page_key,
          displayName: link.anchor_text || 'Linked page',
          kind: 'unclassified',
        });
      const id = [
        link.source_page_key,
        revisionCompositionKey(link.source_revision),
        link.source_content_window_index,
        link.target_page_key,
        link.target_revision ? revisionCompositionKey(link.target_revision) : '',
        link.origin,
        link.relationship_type,
        link.evidence_revision_id,
        link.anchor_text,
        link.context_excerpt,
      ].join('\u0000');
      edges.set(id, {
        id,
        source: link.source_page_key,
        target: link.target_page_key,
        origin: link,
      });
    }
  return { nodes: [...nodes.values()], edges: [...edges.values()] };
}
/** The exact recorded links of one page, as a local graph or the Around view. */
export function WikiGraph({
  entries,
  pages,
  onOpen,
  graphKey,
  selectedKey,
  highlight = '',
  showLabels = true,
  onHoverSubject,
  nodeOpensCurrent = false,
  small = false,
  epoch = 0,
  loadFailure,
}: {
  entries: GraphEntry[];
  pages: GraphPage[];
  onOpen: (destination: PageDestination) => void;
  graphKey: string;
  selectedKey?: string;
  highlight?: string;
  showLabels?: boolean;
  onHoverSubject?: (subject: string | null) => void;
  /** A canvas node opens the page's current version; exact links below keep their revision. */
  nodeOpensCurrent?: boolean;
  small?: boolean;
  /** The library graph epoch: a new one remounts the canvas cold. */
  epoch?: number;
  /** Set while a links read for this graph failed: the caption then names what is missing. */
  loadFailure?: string;
}) {
  const [selectionNotice, setSelectionNotice] = useState('');
  const model = catalogGraphModel(entries, pages);
  const partial = !pages.length || pages.some(page => !page.pagination.complete || page.truncated);
  const unavailable = pages.some(page => page.history_availability !== 'available');
  function open(key: string, exactLink?: Link) {
    const candidates = exactLink
      ? [exactLink]
      : model.edges
          .filter(edge => edge.target === key || edge.source === key)
          .map(edge => edge.origin);
    const revisions = candidates.map(link =>
      link.target_page_key === key ? link.target_revision : link.source_revision
    );
    if (
      new Set(revisions.map(revision => (revision ? revisionCompositionKey(revision) : ''))).size >
      1
    ) {
      setSelectionNotice(
        'This page appears at more than one recorded revision. Open a specific link below.'
      );
      return;
    }
    setSelectionNotice('');
    onOpen({
      kind: 'page',
      pageKey: key,
      revision: historicalRevision(revisions[0] ?? null),
      focusClaim: null,
    });
  }

  return (
    <section className={`wiki-graph${small ? ' is-small' : ''}`} aria-label="Loaded readable graph">
      <p className="rb-type-meta">
        Loaded readable content only ·{' '}
        {loadFailure
          ? `${countLabel(model.edges.length, 'link')} shown from loaded content; ${loadFailure}`
          : partial
            ? `${countLabel(model.edges.length, 'link')} shown; total not measured`
            : `${countLabel(model.edges.length, 'recorded link')} in this loaded scope`}
      </p>
      {selectionNotice ? <p role="status">{selectionNotice}</p> : null}
      {unavailable ? (
        <p role="status">The historical graph was not recorded. No current graph is substituted.</p>
      ) : (
        <>
          <WikiGraphCanvas
            key={epoch}
            graphKey={graphKey}
            epoch={epoch}
            label="Loaded readable page links"
            nodes={model.nodes}
            edges={model.edges}
            selectedSubject={selectedKey}
            highlight={highlight}
            showLabels={showLabels}
            showUnlinked
            small={small}
            onSelectSubject={key =>
              nodeOpensCurrent
                ? onOpen({ kind: 'page', pageKey: key, revision: null, focusClaim: null })
                : open(key)
            }
            onHoverSubject={onHoverSubject}
          />
          {!small ? (
            <ul className="company-brain-graph-links">
              {model.edges.map(edge => (
                <li key={edge.id}>
                  <Button
                    variant="ghost"
                    size="sm"
                    icon="none"
                    label={`${model.nodes.find(node => node.subjectKey === edge.source)?.displayName} → ${humanize(edge.origin.relationship_type ?? 'mentions')} → ${model.nodes.find(node => node.subjectKey === edge.target)?.displayName}`}
                    onClick={() => open(edge.target, edge.origin)}
                  />
                  <span className="rb-type-meta">
                    {edge.origin.origin === 'accepted_relationship'
                      ? 'Cited factual relationship'
                      : 'Recorded page mention'}
                  </span>
                </li>
              ))}
            </ul>
          ) : null}
        </>
      )}
    </section>
  );
}

const reducedMotion = () =>
  typeof window !== 'undefined' &&
  typeof window.matchMedia === 'function' &&
  window.matchMedia('(prefers-reduced-motion: reduce)').matches;
/** Around is the existing `links/` graph of the actual current anchor, never merged. */
export function aroundAvailable(anchor: ReaderDocument | null): string {
  if (!anchor) return 'Open a page first to see the graph around it.';
  if (anchor.page.mode !== 'current')
    return 'Around is available for the current version of a page, not a past version.';
  return '';
}
/**
 * The Around view: the existing `links/` graph of the actual current anchor at the chosen
 * depth, never merged with whole-library edges. Groups and Pages that need a home hide
 * pages here exactly as in Whole brain; a hidden page takes its links with it. A linked page
 * not loaded in the library draws as an unclassified placeholder and follows that group.
 */
export function aroundView(
  anchor: ReaderDocument | null,
  context: ReaderContext | null,
  contextDepth: 1 | 2,
  graph: LibraryGraphSnapshot,
  view: GraphViewState
) {
  const around = view.mode === 'around' && anchor && !aroundAvailable(anchor) ? anchor : null;
  if (!around) return null;
  const aroundContext =
    context?.latest.direction === 'graph' && contextDepth === view.depth ? context : null;
  const anchorEntry = around.page.entry;
  const known = new Map<string, Pick<CatalogEntry, 'classification'>>(
    graph.nodes.map(node => [node.page_key, node])
  );
  known.set(anchorEntry.page_key, anchorEntry);
  const placeholders = !view.hidden.includes('unclassified');
  const shown = (key: string | null) => {
    if (key === null) return true;
    const entry = known.get(key);
    return entry ? shownBy(view, entry) : placeholders;
  };
  const pages = (aroundContext?.pages ?? []).map(page => ({
    ...page,
    links: page.links.filter(link => shown(link.source_page_key) && shown(link.target_page_key)),
  }));
  const endpoints = new Set(
    pages.flatMap(page =>
      page.links.flatMap(link => [link.source_page_key, link.target_page_key ?? ''])
    )
  );
  const entries = [
    ...(shown(anchorEntry.page_key) ? [anchorEntry] : []),
    ...graph.nodes.filter(
      node =>
        node.page_key !== anchorEntry.page_key &&
        endpoints.has(node.page_key) &&
        shownBy(view, node)
    ),
  ];
  return {
    around,
    context: aroundContext,
    entries,
    pages,
    model: catalogGraphModel(entries, pages),
  };
}
/**
 * What the Around canvas says while no links answered for it, from the one typed links
 * operation the rail also reads, so the canvas and the rail never disagree: a depth is
 * already selected, so a failed or pending read is never described as "choose a depth".
 */
export function aroundUnloadedStatus(
  title: string,
  depth: 1 | 2,
  linksBusy: boolean,
  operation: LinksOperation
): string {
  const graphRead = operation.phase !== 'idle' && operation.direction === 'graph';
  if (graphRead && operation.phase === 'failed')
    return `The recorded links around ${title} could not be loaded at depth ${operation.depth}. ${
      operation.retry
        ? 'Use Retry local graph in the panel on the right.'
        : `Select Depth ${depth} in the panel on the right to start again.`
    }`;
  if (linksBusy || (graphRead && operation.phase === 'loading'))
    return `Loading the recorded links around ${title}.`;
  return `The recorded links around ${title} are not loaded yet. Select Depth ${depth} in the panel on the right to load them.`;
}
/** The graph tab's center: the count bar, the full-height canvas and its loading state. */
export function LibraryGraphWorkspace({
  scope,
  graph,
  view,
  onView,
  anchor,
  context,
  contextDepth,
  linksBusy,
  linksOperation,
  libraryBusy,
  libraryError,
  onAroundMore,
  onOpen,
  browseFor,
  onBrowse,
}: {
  scope: string | null;
  graph: LibraryGraphController;
  view: GraphViewState;
  onView: (next: GraphViewState) => void;
  anchor: ReaderDocument | null;
  context: ReaderContext | null;
  contextDepth: 1 | 2;
  linksBusy: boolean;
  /** The typed links read the Around canvas reports: loading, failed or not yet requested. */
  linksOperation: LinksOperation;
  /** The library catalog read the graph waits on: whether it is still reading. */
  libraryBusy: boolean;
  /** The library catalog read's failure, shown here as it is on the rail. */
  libraryError: string;
  /** Continues the Around links chain at its own depth. */
  onAroundMore: () => void;
  onOpen: (destination: PageDestination) => void;
  /**
   * The catalog's server-side classification filter for a group, or null when it has none.
   *
   * Optional because only a folded payload draws a group at all: a caller whose payload
   * cannot fold has nothing to browse. Absent, a group panel states that its pages cannot
   * be browsed from here rather than offering an action that reads nothing.
   */
  browseFor?: (group: GraphCanvasGroup) => BusinessType | null;
  /** Browse a group's pages through the catalog's own read and open the Pages rail. */
  onBrowse?: (group: GraphCanvasGroup) => void;
}) {
  const state = graph.state;
  // A group is not a page destination, so its panel is local to this workspace: opening
  // one never reaches the reader's page history. `focusGroupId` hands focus back to the
  // node when the panel closes.
  const [selectedGroup, setSelectedGroup] = useState<string | null>(null);
  const [focusGroupId, setFocusGroupId] = useState<string | null>(null);
  const closeGroup = () => {
    if (!selectedGroup) return;
    setFocusGroupId(selectedGroup);
    setSelectedGroup(null);
  };
  const libraryElapsed = useElapsedSeconds(libraryBusy);
  const graphElapsed = useElapsedSeconds(state.status === 'loading');
  // A validated window is what "answered" means, whatever its node count; coverage is set
  // only by one, so an empty answered window is never read as "nothing answered".
  const answered = state.coverage !== null;
  const anchorKey = anchor?.page.entry.page_key ?? null;
  const aroundGraph = aroundView(anchor, context, contextDepth, state, view);
  const hover = (subject: string | null) => {
    if (subject && subject !== view.subject) onView({ ...view, subject });
  };
  // A legend toggle filters the drawing; the counts stay the payload's, so a hidden group
  // keeps its entry (and its number) and can be brought back.
  const toggleGroup = (key: string) =>
    onView({
      ...view,
      hidden: view.hidden.includes(key as GroupKind)
        ? view.hidden.filter(type => type !== key)
        : [...view.hidden, key as GroupKind],
    });
  const loaded = state.status !== 'complete';
  let body;
  let legend: ReactNode = null;
  let count: string;
  if (aroundGraph) {
    const { around, context: aroundContext, entries, pages, model } = aroundGraph;
    // What the links around the anchor hold before a group is hidden: the legend's counts.
    const aroundAll = aroundContext
      ? aroundView(anchor, context, contextDepth, state, { ...view, hidden: [] })
      : null;
    count = `${countLabel(model.nodes.length, 'page')} · ${countLabel(model.edges.length, 'link')} · around ${around.page.entry.title} · depth ${view.depth}`;
    legend = aroundContext ? (
      <KnowledgeGraphLegend
        groups={legendGroupsForDrawn(aroundAll?.model.nodes ?? [])}
        relationships={legendRelationshipsForDrawn(
          (aroundAll?.model.edges ?? []).map(edge => edge.origin.relationship_type)
        )}
        scopeNote={`Counts cover the ${countLabel(aroundAll?.model.nodes.length ?? 0, 'page')} and ${countLabel(aroundAll?.model.edges.length ?? 0, 'link')} around ${around.page.entry.title} at depth ${view.depth}. Press a group to hide its pages.`}
        hiddenKeys={view.hidden}
        onToggleGroup={toggleGroup}
      />
    ) : null;
    body = aroundContext ? (
      <>
        <WikiGraph
          graphKey={graphCacheKey(
            scope,
            'around',
            around.page.entry.page_key,
            revisionCompositionKey(around.page.displayed_revision),
            view.depth
          )}
          epoch={state.epoch}
          entries={entries}
          pages={pages}
          selectedKey={view.subject ?? anchorKey ?? undefined}
          highlight={view.highlight}
          showLabels={view.labels}
          onHoverSubject={hover}
          nodeOpensCurrent
          onOpen={onOpen}
        />
        {!aroundContext.latest.pagination.complete ? (
          <Button
            label="Load more links"
            size="sm"
            variant="secondary"
            icon="none"
            disabled={linksBusy}
            onClick={onAroundMore}
          />
        ) : null}
      </>
    ) : (
      <p role="status">
        {aroundUnloadedStatus(around.page.entry.title, view.depth, linksBusy, linksOperation)}
      </p>
    );
  } else {
    // The payload keeps the canvas until the walk draws at least as much of the library.
    // A folded payload never loses to the walk: it merges with it instead.
    const preview = walkSupersedesPreview(state.preview, state) ? null : state.preview;
    const folded = Boolean(preview?.groups?.length);
    // The payload the legend keys, and the pages this view actually draws from it.
    const previewModel = previewGraphModel(preview);
    const previewDrawn = previewModel ? visiblePreview(previewModel, view.hidden) : null;
    // A folded payload draws the union of its own pages and the walk's non-folded pages.
    // A folded population stays one node, never its members, so the first paint is never
    // replaced by a lone group bubble when the walk's first window arrives.
    const foldedDrawn =
      folded && previewModel ? foldedGraphModel(previewModel, state, view.hidden) : null;
    const drawn = foldedDrawn ?? previewDrawn;
    const previewCap = previewCapMessage(preview);
    // The open group panel's payload and its already-resolved label, from the same model
    // the canvas draws. A group the new payload no longer carries closes the panel.
    const selectedGroupInfo = selectedGroup
      ? (previewModel?.groups.find(group => group.id === selectedGroup) ?? null)
      : null;
    const selectedGroupLabel = selectedGroupInfo
      ? (previewModel?.nodes.find(node => node.subjectKey === selectedGroupInfo.id)?.displayName ??
        null)
      : null;
    const shown = visibleLibrary(reducedMotion() ? state.settled : state, view);
    const counted = visibleLibrary(state, view);
    const model = libraryGraphModel(shown.nodes, shown.edges);
    // Every loaded page the settings now admit, before a group is hidden: the counts the
    // legend keeps while a toggle is off.
    const legendBase = visibleLibrary(state, { hidden: [], needsHome: view.needsHome });
    const legendModel = libraryGraphModel(legendBase.nodes, legendBase.edges);
    // Nothing loaded is not "0 pages": an unfinished read that drew no page must not
    // contradict the library list beside it, so it states its own state instead of a count.
    const beforeFirstWindow = state.status === 'loading' || state.status === 'idle';
    // The graph starts only after the library answers, so while the library is still reading,
    // or has failed, the centre states that rather than "Loading the graph" forever. A
    // preview-first visit does not wait on that list read at all, so it is never described
    // as waiting for it.
    const awaitingLibrary =
      !preview &&
      state.previewStatus !== 'loading' &&
      state.status === 'idle' &&
      !state.nodes.length &&
      (libraryBusy || Boolean(libraryError));
    count = awaitingLibrary
      ? libraryError
        ? 'Library not loaded'
        : 'Loading pages'
      : folded && preview
        ? foldedHeader(preview)
        : previewDrawn
          ? `${countLabel(previewDrawn.nodes.length, 'page')} · ${countLabel(previewDrawn.edges.length, 'link')}${previewCap ? ' · first view' : ''}`
          : !state.nodes.length && loaded
          ? beforeFirstWindow
            ? 'Loading pages'
            : answered
              ? 'No pages in the windows read so far'
              : 'Graph not loaded'
          : `${countLabel(counted.nodes.length, 'page')} · ${countLabel(counted.edges.length, 'link')}${loaded ? ' loaded so far' : ''}`;
    // The legend answers for whichever canvas body draws: the bounded first view, the
    // walk that replaced it, or nothing while the library read is still the only state.
    legend = awaitingLibrary ? null : folded && previewModel ? (
      <KnowledgeGraphLegend
        groups={legendGroupsForFolded(previewModel)}
        relationships={legendRelationshipsForDrawn((preview?.edges ?? []).map(edge => edge.kind))}
        scopeNote="Counts are the true population of each kind, not the number of nodes drawn. Folded populations are marked grouped. Press a group to hide its pages."
        hiddenKeys={view.hidden}
        onToggleGroup={toggleGroup}
      />
    ) : previewDrawn && previewModel ? (
      <KnowledgeGraphLegend
        groups={legendGroupsForDrawn(previewModel.nodes)}
        relationships={legendRelationshipsForDrawn((preview?.edges ?? []).map(edge => edge.kind))}
        scopeNote={
          preview?.coverage.truncated
            ? 'Counts cover this first view, not the whole library. Press a group to hide its pages.'
            : 'Counts cover this first view. Press a group to hide its pages.'
        }
        hiddenKeys={view.hidden}
        onToggleGroup={toggleGroup}
      />
    ) : state.nodes.length ? (
      <KnowledgeGraphLegend
        groups={legendGroupsForDrawn(legendModel.nodes)}
        relationships={legendRelationshipsForDrawn(
          legendModel.edges.map(edge => edge.origin.relationship_type)
        )}
        scopeNote={`Counts cover the ${countLabel(legendModel.nodes.length, 'page')} and ${countLabel(legendModel.edges.length, 'link')} ${loaded ? 'loaded so far, not the whole library' : 'in the whole library'}. Press a group to hide its pages.`}
        hiddenKeys={view.hidden}
        onToggleGroup={toggleGroup}
      />
    ) : null;
    body = awaitingLibrary ? (
      libraryError ? (
        <div className="company-brain-error">
          <p className="rb-type-body-sm">{libraryError}</p>
        </div>
      ) : (
        <p role="status">
          <LoadingElapsed label="Loading the library" seconds={libraryElapsed} />
        </p>
      )
    ) : drawn && previewModel ? (
      <>
        <WikiGraphCanvas
          key={state.epoch}
          graphKey={graphCacheKey(scope, 'library')}
          epoch={state.epoch}
          label={
            folded && preview
              ? `First view of ${countLabel(drawn.nodes.length, 'brain page')} and ${countLabel(drawn.edges.length, 'link')}, with ${countLabel(preview.groups?.length ?? 0, 'group')} folding the largest populations. Use Pages in the graph to reach each page with the keyboard.`
              : `First view of ${countLabel(drawn.nodes.length, 'brain page')} and ${countLabel(drawn.edges.length, 'link')}, bounded to the newest pages. Use Pages in the graph to reach each page with the keyboard.`
          }
          nodes={drawn.nodes}
          edges={drawn.edges}
          selectedSubject={view.subject ?? anchorKey ?? undefined}
          highlight={view.highlight}
          showLabels={view.labels}
          showUnlinked={false}
          focusNodeId={focusGroupId}
          onSelectSubject={pageKey =>
            onOpen({ kind: 'page', pageKey, revision: null, focusClaim: null })
          }
          onSelectGroup={groupId => {
            setSelectedGroup(groupId);
            setFocusGroupId(null);
          }}
          onCloseGroup={closeGroup}
          onHoverSubject={hover}
        />
        {selectedGroupInfo ? (
          <WikiGraphGroupPanel
            group={selectedGroupInfo}
            label={selectedGroupLabel ?? selectedGroupInfo.id}
            browse={browseFor?.(selectedGroupInfo) ?? null}
            onBrowse={() => onBrowse?.(selectedGroupInfo)}
            onClose={closeGroup}
          />
        ) : null}
        {previewCap ? <p className="company-brain-graph-cap rb-type-meta">{previewCap}</p> : null}
      </>
    ) : !state.nodes.length ? (
      <p role="status">
        {state.previewStatus === 'loading' || beforeFirstWindow
          ? 'Loading the graph'
          : state.status === 'complete'
            ? 'This library has no readable pages yet.'
            : answered
              ? 'The windows read so far held no pages. More of the library remains.'
              : 'The graph has not loaded.'}
      </p>
    ) : (
      <WikiGraphCanvas
        key={state.epoch}
        graphKey={graphCacheKey(scope, 'library')}
        epoch={state.epoch}
        label={`Graph of ${countLabel(model.nodes.length, 'brain page')} and ${countLabel(model.edges.length, 'link')}${loaded ? ' loaded so far' : ''}. Use Pages in the graph to reach each page with the keyboard.`}
        nodes={model.nodes}
        edges={model.edges}
        selectedSubject={view.subject ?? anchorKey ?? undefined}
        highlight={view.highlight}
        showLabels={view.labels}
        showUnlinked={false}
        onSelectSubject={pageKey =>
          onOpen({ kind: 'page', pageKey, revision: null, focusClaim: null })
        }
        onHoverSubject={hover}
      />
    );
  }
  // Once the first view has drawn, the walk that follows is loading more pages, not the graph.
  // The preview is the first view until the walk's own data replaces it (sweep P1-10).
  const firstViewDrawn =
    state.nodes.length > 0 ||
    previewGraphModel(walkSupersedesPreview(state.preview, state) ? null : state.preview) !== null;
  // The one visible action comes from the typed stop, never from the message text.
  const recovery = state.status === 'stale' ? 'reload' : state.stop?.recovery;
  return (
    <section className="company-brain-graph" aria-labelledby="company-brain-graph-title">
      <header className="company-brain-graph-bar">
        {/* The reader page owns the only h1 ("Company Brain" in the workspace
            header). This is the canvas's section heading, and it repeats the
            canvas tab's own label, so it must not claim page level. */}
        <h2 id="company-brain-graph-title" className="rb-type-reader-section">
          Graph view
        </h2>
        <span className="company-brain-graph-count rb-type-meta">{count}</span>
      </header>
      {state.status !== 'complete' && state.status !== 'idle' ? (
        <div className="company-brain-graph-status" role="status">
          {state.status === 'loading' ? (
            <span>
              <LoadingElapsed
                label={firstViewDrawn ? 'Loading more pages' : 'Loading the graph'}
                seconds={graphElapsed}
              />
            </span>
          ) : null}
          {state.message ? <span>{state.message}</span> : null}
          {recovery === 'retry' && state.stop?.nextBudgetMs ? (
            <span>The retry allows {state.stop.nextBudgetMs / 1000} seconds.</span>
          ) : null}
          {state.pending ? <span>{state.pending} links wait for pages not loaded yet</span> : null}
          {state.opaque.length ? (
            <span>{state.opaque.length} unresolved mentions not drawn</span>
          ) : null}
          {state.status === 'loading' ? (
            <Button
              label="Cancel"
              size="sm"
              variant="secondary"
              icon="none"
              onClick={graph.cancel}
            />
          ) : recovery === 'reload' ? (
            <Button label="Reload graph" size="sm" icon="refresh" onClick={graph.reload} />
          ) : recovery === 'retry' ? (
            <Button
              label={state.stop?.answered ? 'Retry loading pages' : 'Retry graph'}
              size="sm"
              icon="refresh"
              onClick={graph.retry}
            />
          ) : recovery === 'continue' ? (
            <Button label="Load more pages" size="sm" icon="none" onClick={graph.loadMore} />
          ) : null}
        </div>
      ) : state.opaque.length ? (
        <p className="company-brain-graph-status rb-type-meta">
          {state.opaque.length} unresolved mentions not drawn
        </p>
      ) : null}
      <div className="company-brain-graph-body">{body}</div>
      {legend}
    </section>
  );
}
