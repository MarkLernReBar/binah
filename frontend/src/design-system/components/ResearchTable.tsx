import {
  AllCommunityModule,
  ModuleRegistry,
  themeQuartz,
  type CellKeyDownEvent,
  type ColDef,
  type FullWidthCellKeyDownEvent,
  type RowClickedEvent,
} from 'ag-grid-community';
import { AgGridReact } from 'ag-grid-react';
import { Banner } from './Banner';
import { EmptyState } from './EmptyState';
import './ResearchTable.css';

ModuleRegistry.registerModules([AllCommunityModule]);

export type ResearchTableProps<TRow extends object> = {
  ariaLabel: string;
  rows: TRow[];
  columns: ColDef<TRow>[];
  getRowId: (row: TRow) => string;
  height?: number;
  rowHeight?: number;
  fitPopulatedRows?: boolean;
  loading?: boolean;
  error?: string | null;
  emptyTitle?: string;
  emptyBody?: string;
  onRowClick?: (row: TRow) => void;
  ignoreRowClickColumnIds?: string[];
};

const researchTableThemeParams = {
  accentColor: 'var(--rb-teal)',
  backgroundColor: 'var(--rb-surface)',
  borderColor: 'var(--rb-border)',
  borderRadius: 'var(--rb-radius-md)',
  browserColorScheme: 'light',
  fontFamily: 'var(--rb-font-sans)',
  foregroundColor: 'var(--rb-text)',
  headerBackgroundColor: 'var(--rb-source-fafbfb)',
  headerTextColor: 'var(--rb-muted)',
  // No vertical rules between header cells: they read as stray bars beside each
  // label and the body has no matching dividers, so the header looked
  // misaligned. Row separation already carries the grid structure.
  headerColumnBorder: false,
  // The resize handle paints its own 2px bar (a separate theme param from the
  // header column border above). Zeroing the painted width removes the bar
  // while keeping the 8px drag target, so columns stay resizable.
  headerColumnResizeHandleWidth: 0,
  rowBorder: { color: 'var(--rb-source-eef1f0)' },
  spacing: 8,
};

const researchTableTheme = themeQuartz.withParams(researchTableThemeParams);

export function ResearchTable<TRow extends object>({
  ariaLabel,
  rows,
  columns,
  getRowId,
  height = 360,
  rowHeight = 48,
  fitPopulatedRows = false,
  loading = false,
  error = null,
  emptyTitle = 'No results yet',
  emptyBody = 'Results will appear here when they are available.',
  onRowClick,
  ignoreRowClickColumnIds = [],
}: ResearchTableProps<TRow>) {
  const populated = !loading && !error && rows.length > 0;
  const fitContents = fitPopulatedRows && populated && 50 + rows.length * rowHeight <= height;
  const handleRowClick = (event: RowClickedEvent<TRow>) => {
    const target = event.event?.target;
    const cell = target instanceof Element ? target.closest('[col-id]') : null;
    if (cell && ignoreRowClickColumnIds.includes(cell.getAttribute('col-id') ?? '')) return;
    if (
      target instanceof Element &&
      target.closest('button, input, label, a, [role="button"], [role="checkbox"]')
    ) {
      return;
    }
    if (event.data) onRowClick?.(event.data);
  };
  const handleCellKeyDown = (event: CellKeyDownEvent<TRow> | FullWidthCellKeyDownEvent<TRow>) => {
    if (
      'column' in event &&
      event.column &&
      ignoreRowClickColumnIds.includes(event.column.getColId())
    ) {
      return;
    }
    if (!(event.event instanceof KeyboardEvent)) return;
    if (
      event.event.target instanceof Element &&
      event.event.target.closest('button, input, label, a, [role="button"], [role="checkbox"]')
    ) {
      return;
    }
    if (event.event.key !== 'Enter' && event.event.key !== ' ') return;
    event.event.preventDefault();
    if (event.data) onRowClick?.(event.data);
  };

  return (
    <div
      className="rb-research-table"
      aria-label={ariaLabel}
      role="region"
      style={{
        width: '100%',
        height: fitContents ? 'auto' : fitPopulatedRows && !populated ? 180 : height,
        minHeight: fitPopulatedRows && populated ? 0 : 180,
        overflow: 'hidden',
        borderRadius: 'var(--rb-radius-tile)',
        boxShadow: 'var(--rb-shadow-card)',
      }}
    >
      {error ? (
        <div style={{ padding: 16 }}>
          <Banner tone="danger" title="Results unavailable" message={error} dismissible={false} />
        </div>
      ) : rows.length === 0 && !loading ? (
        <EmptyState glyph="search" title={emptyTitle} body={emptyBody} />
      ) : (
        <AgGridReact<TRow>
          theme={researchTableTheme}
          domLayout={fitContents ? 'autoHeight' : 'normal'}
          rowData={rows}
          columnDefs={columns}
          getRowId={params => getRowId(params.data)}
          headerHeight={48}
          rowHeight={rowHeight}
          loading={loading}
          onRowClicked={handleRowClick}
          onCellKeyDown={handleCellKeyDown}
          animateRows={false}
          suppressCellFocus={false}
        />
      )}
    </div>
  );
}
