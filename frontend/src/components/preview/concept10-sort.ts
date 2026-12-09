import type {
  Concept10GapRow,
  Concept10GapState,
  Concept10SortDirection,
  Concept10SortKey,
} from '@/content/atf-preview';

export interface Concept10Sort {
  key: Concept10SortKey;
  direction: Concept10SortDirection;
}

type StateLabels = Record<Concept10GapState, string>;

// Numeric so that "Lot 7" sorts before "Lot 12"; base sensitivity ignores case.
const collator = new Intl.Collator('en', { numeric: true, sensitivity: 'base' });

/** The text a column shows for a row. State sorts by its visible label. */
export function gapRowSortValue(row: Concept10GapRow, key: Concept10SortKey, stateLabels: StateLabels): string {
  return key === 'state' ? stateLabels[row.state] : row[key];
}

/**
 * Returns a sorted copy of `rows`; the input is never mutated. With no sort the
 * original order is kept. Rows that tie keep their original relative order in
 * both directions.
 */
export function sortGapRows(
  rows: readonly Concept10GapRow[],
  sort: Concept10Sort | null,
  stateLabels: StateLabels,
): Concept10GapRow[] {
  if (!sort) return [...rows];
  const sign = sort.direction === 'ascending' ? 1 : -1;
  return [...rows].sort(
    (a, b) => sign * collator.compare(
      gapRowSortValue(a, sort.key, stateLabels),
      gapRowSortValue(b, sort.key, stateLabels),
    ),
  );
}

/** A new column starts ascending; the active column flips direction. */
export function nextSort(current: Concept10Sort | null, key: Concept10SortKey): Concept10Sort {
  if (current?.key === key && current.direction === 'ascending') return { key, direction: 'descending' };
  return { key, direction: 'ascending' };
}

export function formatSortAnnouncement(template: string, columnLabel: string, directionLabel: string): string {
  return template.replace('{column}', columnLabel).replace('{direction}', directionLabel);
}
