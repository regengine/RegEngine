import { describe, expect, it } from 'vitest';
import {
    formatSortAnnouncement,
    gapRowSortValue,
    nextSort,
    sortGapRows,
} from '@/components/preview/concept10-sort';
import { concept10 } from '@/content/atf-preview';
import type { Concept10GapRow } from '@/content/atf-preview';

const { rows, stateLabels } = concept10.after;
const ids = (sorted: readonly Concept10GapRow[]) => sorted.map(({ id }) => id);

describe('sortGapRows', () => {
    it('keeps the original order when no sort is set and returns a copy', () => {
        const result = sortGapRows(rows, null, stateLabels);
        expect(result).toEqual(rows);
        expect(result).not.toBe(rows);
    });

    it('does not mutate its input', () => {
        const before = ids(rows);
        sortGapRows(rows, { key: 'gap', direction: 'descending' }, stateLabels);
        expect(ids(rows)).toEqual(before);
    });

    it('sorts by gap in both directions', () => {
        const ascending = sortGapRows(rows, { key: 'gap', direction: 'ascending' }, stateLabels);
        expect(ascending.map(({ gap }) => gap)).toEqual([
            'All fields present', 'Date format fixed', 'Missing date', 'Missing lot code', 'Missing quantity',
        ]);
        const descending = sortGapRows(rows, { key: 'gap', direction: 'descending' }, stateLabels);
        expect(descending.map(({ gap }) => gap)).toEqual(ascending.map(({ gap }) => gap).reverse());
    });

    it('sorts by owner and keeps tied rows in their original order in both directions', () => {
        const ascending = sortGapRows(rows, { key: 'owner', direction: 'ascending' }, stateLabels);
        expect(ascending.map(({ owner }) => owner)).toEqual([
            'None', 'Quality lead', 'Quality lead', 'Receiving lead', 'Shipping lead',
        ]);
        expect(ids(ascending).filter((id) => id === 'kale-b' || id === 'cilantro-b')).toEqual(['kale-b', 'cilantro-b']);

        const descending = sortGapRows(rows, { key: 'owner', direction: 'descending' }, stateLabels);
        expect(descending.map(({ owner }) => owner)).toEqual([
            'Shipping lead', 'Receiving lead', 'Quality lead', 'Quality lead', 'None',
        ]);
        expect(ids(descending).filter((id) => id === 'kale-b' || id === 'cilantro-b')).toEqual(['kale-b', 'cilantro-b']);
    });

    it('sorts state by its visible label, not its key', () => {
        const ascending = sortGapRows(rows, { key: 'state', direction: 'ascending' }, stateLabels);
        expect(ascending.map(({ state }) => stateLabels[state])).toEqual([
            'Blocked', 'Committed', 'Corrected', 'Needs correction', 'Needs correction',
        ]);
        const relabelled = { ...stateLabels, blocked: 'Zz blocked' };
        expect(sortGapRows(rows, { key: 'state', direction: 'ascending' }, relabelled).at(-1)?.state).toBe('blocked');
    });

    it('compares numbers inside text numerically and ignores case', () => {
        const sample = (id: string, record: string): Concept10GapRow => ({ id, record, gap: 'Missing date', owner: 'None', state: 'blocked' });
        const result = sortGapRows(
            [sample('a', 'Lot 12 Romaine'), sample('b', 'lot 7 Kale'), sample('c', 'Lot 3 Parsley')],
            { key: 'record', direction: 'ascending' },
            stateLabels,
        );
        expect(ids(result)).toEqual(['c', 'b', 'a']);
    });

    it('handles an empty list', () => {
        expect(sortGapRows([], { key: 'gap', direction: 'ascending' }, stateLabels)).toEqual([]);
    });
});

describe('sort helpers', () => {
    it('reads the value a column shows', () => {
        expect(gapRowSortValue(rows[0], 'record', stateLabels)).toBe('Lot 12 Romaine, Supplier A');
        expect(gapRowSortValue(rows[0], 'state', stateLabels)).toBe('Needs correction');
    });

    it('starts a column ascending, then flips, then flips back', () => {
        const first = nextSort(null, 'gap');
        expect(first).toEqual({ key: 'gap', direction: 'ascending' });
        const second = nextSort(first, 'gap');
        expect(second).toEqual({ key: 'gap', direction: 'descending' });
        expect(nextSort(second, 'gap')).toEqual({ key: 'gap', direction: 'ascending' });
    });

    it('starts ascending when the column changes', () => {
        expect(nextSort({ key: 'gap', direction: 'descending' }, 'owner')).toEqual({ key: 'owner', direction: 'ascending' });
    });

    it('fills the announcement template', () => {
        expect(formatSortAnnouncement(concept10.after.sortAnnouncement, 'Owner', 'descending'))
            .toBe('Sample data table sorted by Owner, descending.');
    });
});
