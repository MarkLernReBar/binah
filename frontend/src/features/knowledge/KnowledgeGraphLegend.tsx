/**
 * The knowledge graph's typed legend: which group each colour is, how many of its pages
 * are drawn, and which relationship types the drawn links carry.
 *
 * One component, two surfaces. The connected-knowledge canvas focuses one group (a
 * selection); the Company Brain graph shows or hides a group's pages (a filter over the
 * payload it already holds). Both drive the same markup and classes, so the taxonomy has
 * one home instead of a second, divergent key. A group entry is only a control when the
 * caller wires one: with `onToggleGroup` it reports and changes whether its pages are
 * drawn, with `onSelectGroup` it reports and changes the one focused group.
 *
 * The taxonomy is never spelled here. Callers pass labels from their own taxonomy
 * (`GROUP_LABELS` on the wiki, the accepted object types on the Brain canvas) and the
 * swatch that already paints the same group on their canvas, so a legend entry and its
 * nodes cannot drift apart.
 */
import { Button } from '@/design-system';
import './KnowledgeGraphLegend.css';

export type KnowledgeLegendGroup = {
  /** Stable taxonomy key. Used for the pressed state; never rendered. */
  key: string;
  label: string;
  count: number;
  /** The swatch colour, as the token the drawn nodes use. */
  color?: string;
  /** A swatch class that carries its own colour, when the surface maps one per group. */
  swatchClassName?: string;
  /**
   * The count is a folded population, not the number of drawn nodes. The marker is text as
   * well as a label, so the distinction survives a monochrome or screen-reader reading.
   */
  grouped?: boolean;
};

export type KnowledgeLegendRelationship = {
  key: string;
  label: string;
  count: number;
};

export type KnowledgeGraphLegendProps = {
  groups: KnowledgeLegendGroup[];
  relationships: KnowledgeLegendRelationship[];
  /**
   * What the counts cover. Required wherever the drawn payload is bounded: a legend that
   * silently counts a capped first view as the whole library is a lie about coverage.
   */
  scopeNote?: string;
  /** Toggle mode: the keys whose pages the canvas is not drawing. */
  hiddenKeys?: readonly string[];
  /** Toggle mode: hide or show one group's pages. The canvas must filter by the result. */
  onToggleGroup?: (key: string) => void;
  /** Select mode: the one group the canvas is focused on. */
  selectedKey?: string | null;
  /** Select mode: focus one group. */
  onSelectGroup?: (key: string) => void;
  /** A decorative backdrop: the entries stay readable and reachable by nothing. */
  disabled?: boolean;
};

export function KnowledgeGraphLegend({
  groups,
  relationships,
  scopeNote,
  hiddenKeys,
  onToggleGroup,
  selectedKey,
  onSelectGroup,
  disabled = false,
}: KnowledgeGraphLegendProps) {
  const toggles = Boolean(onToggleGroup);
  return (
    <div className="knowledge-graph-legend">
      {scopeNote ? <p className="knowledge-graph-legend-scope rb-type-meta">{scopeNote}</p> : null}
      <div className="knowledge-graph-legend-group" role="group" aria-label="Knowledge groups">
        {groups.map(group => {
          const hidden = hiddenKeys?.includes(group.key) ?? false;
          return (
            <Button
              layout="unstyled"
              key={group.key}
              className={
                'knowledge-graph-legend-button rb-focus-ring' + (toggles ? ' is-toggle' : '')
              }
              disabled={disabled}
              aria-pressed={toggles ? !hidden : selectedKey === group.key}
              aria-label={
                (toggles
                  ? `${group.label} group, ${group.count} ${group.count === 1 ? 'node' : 'nodes'}`
                  : `Select ${group.label} group, ${group.count} nodes`) +
                (group.grouped ? ', grouped' : '')
              }
              onClick={() => (toggles ? onToggleGroup?.(group.key) : onSelectGroup?.(group.key))}
            >
              <span
                className={group.swatchClassName ?? 'knowledge-graph-swatch'}
                style={group.color ? { background: group.color } : undefined}
                aria-hidden="true"
              />
              <span className="rb-type-meta">{group.label}</span>
              <span className="rb-type-micro knowledge-tabular">{group.count}</span>
              {group.grouped ? (
                <span className="rb-type-micro knowledge-graph-legend-grouped">grouped</span>
              ) : null}
            </Button>
          );
        })}
      </div>
      <div className="knowledge-graph-legend-group" role="group" aria-label="Relationship types">
        {relationships.map(relationship => (
          <span className="knowledge-graph-legend-chip" key={relationship.key}>
            <span className="rb-type-micro">{relationship.label}</span>
            <span className="rb-type-micro knowledge-tabular">{relationship.count}</span>
          </span>
        ))}
      </div>
    </div>
  );
}
