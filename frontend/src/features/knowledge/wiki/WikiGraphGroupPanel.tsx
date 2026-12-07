/**
 * The inline panel for one folded population on the Brain graph.
 *
 * A group is not a page: it stands for hundreds or thousands of pages the first view drew
 * as a single node. Opening it as a page destination would key a page that does not exist
 * and drop the group from the canvas on the next read, so a group opens this panel instead.
 * The panel states what the population is, its true count, and the one action that can
 * reach those pages: the catalog's own server-side classification filter. A population
 * with no measured catalog facet offers no action rather than a dead one.
 */
import { Button } from '@/design-system';
import type { GraphCanvasGroup } from './WikiGraphCanvas';
import type { BusinessType } from './wikiCatalogContracts';

const pages = new Intl.NumberFormat('en-US');

export function WikiGraphGroupPanel({
  group,
  label,
  browse,
  onBrowse,
  onClose,
}: {
  group: GraphCanvasGroup;
  /** The group's resolved name, the same string the canvas node and legend use. */
  label: string;
  /** The catalog's server-side filter for this population, or null when it has none. */
  browse: BusinessType | null;
  onBrowse: () => void;
  onClose: () => void;
}) {
  const heading = `company-brain-graph-group-${group.id.replace(/[^a-zA-Z0-9_-]+/g, '-')}`;
  return (
    <section
      className="company-brain-graph-group"
      aria-labelledby={heading}
      onKeyDown={event => {
        if (event.key !== 'Escape') return;
        event.preventDefault();
        onClose();
      }}
    >
      <header className="company-brain-graph-group-head">
        <h3 id={heading} className="rb-type-body-sm">
          {label}
        </h3>
        <Button label="Close" size="sm" variant="ghost" icon="none" onClick={onClose} />
      </header>
      <p className="rb-type-body-sm">
        {pages.format(group.count)} pages folded into this one node. The graph draws the
        population rather than its members, so the first view stays readable.
      </p>
      {browse ? (
        <Button
          label="Browse these pages"
          size="sm"
          variant="secondary"
          icon="none"
          onClick={onBrowse}
        />
      ) : (
        <p className="rb-type-meta">
          This page type has no catalog filter, so its pages cannot be browsed from here.
        </p>
      )}
    </section>
  );
}
