import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import AtfConcept10Page, { metadata } from '@/app/preview/atf/page';
import AtfPreviewLayout from '@/app/preview/atf/layout';
import { concept10 } from '@/content/atf-preview';
import { trackBookCallClick } from '@/lib/conversion-events';
import { ph } from '@/lib/posthog-provider';

vi.mock('@/lib/posthog-provider', () => ({
    ph: { ctaClick: vi.fn() },
}));

vi.mock('@/lib/conversion-events', async (importOriginal) => ({
    ...(await importOriginal<typeof import('@/lib/conversion-events')>()),
    trackBookCallClick: vi.fn(),
}));

const HEADLINE = 'From scattered supplier files to records you can sort.';
const SUBHEAD = 'RegEngine checks every supplier record for gaps, gives each gap an owner, and keeps accepted records in an append only ledger.';
const DISCLAIMER = 'Preview paths are in active development. Not legal advice. No FDA endorsement or certification.';

function contentStrings(value: unknown): string[] {
    if (typeof value === 'string') return [value];
    if (value !== null && typeof value === 'object') return Object.values(value).flatMap(contentStrings);
    return [];
}

function bodyRows() {
    return within(screen.getByRole('table')).getAllByRole('row').slice(1);
}

function column(index: number) {
    return bodyRows().map((row) => within(row).getAllByRole('cell')[index].textContent);
}

describe('ATF Preview/Beta concept 10', () => {
    beforeEach(() => {
        vi.clearAllMocks();
    });

    it('exports noindex, nofollow metadata', () => {
        expect(metadata).toHaveProperty('robots', { index: false, follow: false });
    });

    it('renders the exact headline as the only h1, and the exact subhead', () => {
        render(<AtfPreviewLayout><AtfConcept10Page /></AtfPreviewLayout>);
        const headings = screen.getAllByRole('heading', { level: 1 });
        expect(headings).toHaveLength(1);
        expect(headings[0].textContent).toBe(HEADLINE);
        expect(screen.getByText(SUBHEAD).textContent).toBe(SUBHEAD);
        expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['Before', 'After']);
    });

    it('keeps the internal preview banner', () => {
        render(<AtfPreviewLayout><AtfConcept10Page /></AtfPreviewLayout>);
        expect(screen.getByText('Internal preview - not the live homepage. Preview/Beta.')).toBeInTheDocument();
        expect(screen.getByRole('link', { name: 'Compare all concepts' })).toHaveAttribute('href', '/preview/atf/compare');
    });

    it('links the three CTAs to the live homepage destinations', () => {
        render(<AtfConcept10Page />);
        const ctas = within(screen.getByRole('group', { name: 'Next steps' }));
        expect(ctas.getByRole('link', { name: 'See the fields your records need' })).toHaveAttribute('href', '/tools/kde-checker');
        expect(ctas.getByRole('link', { name: 'Verify an evidence bundle' })).toHaveAttribute('href', '/verify');
        expect(ctas.getByRole('link', { name: 'Book a 30-min call' })).toHaveAttribute('href', '/contact');
        for (const link of ctas.getAllByRole('link')) expect(link).toHaveClass('min-h-11');
    });

    it('tracks the book call CTA with the concept 10 placement', async () => {
        render(<AtfConcept10Page />);
        const link = screen.getByRole('link', { name: 'Book a 30-min call' });
        link.addEventListener('click', (event) => event.preventDefault());
        await userEvent.click(link);
        expect(trackBookCallClick).toHaveBeenCalledWith('atf_preview_concept_10', undefined);
        expect(ph.ctaClick).toHaveBeenCalledWith({ cta_id: 'atf_preview_concept_10' });
    });

    it('labels the before panel and every file card as sample data', () => {
        render(<AtfConcept10Page />);
        const before = screen.getByRole('region', { name: 'Before: scattered supplier files, sample data' });
        const cards = within(before).getAllByRole('listitem');
        const expected = [
            ['supplier_a.csv', 'Missing date'],
            ['packing list.pdf', 'Missing lot code'],
            ['email thread', 'Missing quantity'],
            ['label scan.png', 'Missing location'],
            ['supplier_b.csv', 'Date format differs'],
        ];
        expect(cards).toHaveLength(expected.length);
        cards.forEach((card, index) => {
            const [fileName, gap] = expected[index];
            expect(within(card).getByText(fileName)).toBeInTheDocument();
            expect(within(card).getByText(gap)).toBeInTheDocument();
            expect(within(card).getByText('Sample data')).toBeInTheDocument();
        });
        expect(within(before).getByText('Sample files and sample data')).toBeInTheDocument();
    });

    it('labels the table caption and every row as sample data, with text state labels', () => {
        render(<AtfConcept10Page />);
        const after = screen.getByRole('region', { name: 'After: each gap with an owner and a state, sample data' });
        const table = within(after).getByRole('table');
        expect(table.querySelector('caption')?.textContent).toMatch(/^Sample data\./);
        expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual(['Record', 'Gap', 'Owner', 'State']);

        const rows = bodyRows();
        expect(rows).toHaveLength(concept10.after.rows.length);
        rows.forEach((row, index) => {
            const source = concept10.after.rows[index];
            expect(within(row).getByText('Sample data')).toBeInTheDocument();
            expect(within(row).getByText(source.record)).toBeInTheDocument();
            expect(within(row).getByText(concept10.after.stateLabels[source.state])).toBeInTheDocument();
        });
        expect(column(2)).toEqual(['Shipping lead', 'Receiving lead', 'Quality lead', 'Quality lead', 'None']);
        expect(within(after).getByText(DISCLAIMER).textContent).toBe(DISCLAIMER);
    });

    it('sorts by a column header on click, toggling direction, aria-sort and the live region', async () => {
        const user = userEvent.setup();
        render(<AtfConcept10Page />);
        const status = screen.getByRole('status');
        expect(status).toHaveAttribute('aria-live', 'polite');
        expect(status.textContent).toBe('');
        for (const th of screen.getAllByRole('columnheader')) expect(th).not.toHaveAttribute('aria-sort');

        const gapButton = screen.getByRole('button', { name: 'Gap' });
        expect(gapButton).toHaveClass('min-h-11');
        expect(gapButton).toHaveClass('focus-visible:ring-2');

        await user.click(gapButton);
        expect(column(1)).toEqual(['All fields present', 'Date format fixed', 'Missing date', 'Missing lot code', 'Missing quantity']);
        expect(screen.getByRole('columnheader', { name: 'Gap' })).toHaveAttribute('aria-sort', 'ascending');
        expect(status.textContent).toBe('Sample data table sorted by Gap, ascending.');

        await user.click(gapButton);
        expect(column(1)).toEqual(['Missing quantity', 'Missing lot code', 'Missing date', 'Date format fixed', 'All fields present']);
        expect(screen.getByRole('columnheader', { name: 'Gap' })).toHaveAttribute('aria-sort', 'descending');
        expect(status.textContent).toBe('Sample data table sorted by Gap, descending.');

        await user.click(screen.getByRole('button', { name: 'State' }));
        expect(screen.getByRole('columnheader', { name: 'Gap' })).not.toHaveAttribute('aria-sort');
        expect(screen.getByRole('columnheader', { name: 'State' })).toHaveAttribute('aria-sort', 'ascending');
        expect(column(3)).toEqual(['Blocked', 'Committed', 'Corrected', 'Needs correction', 'Needs correction']);
        expect(bodyRows().every((row) => within(row).queryByText('Sample data'))).toBe(true);
    });

    it('sorts from the keyboard with Enter and Space', async () => {
        const user = userEvent.setup();
        render(<AtfConcept10Page />);
        const ownerButton = screen.getByRole('button', { name: 'Owner' });
        ownerButton.focus();

        await user.keyboard('{Enter}');
        expect(column(2)).toEqual(['None', 'Quality lead', 'Quality lead', 'Receiving lead', 'Shipping lead']);
        expect(screen.getByRole('columnheader', { name: 'Owner' })).toHaveAttribute('aria-sort', 'ascending');

        await user.keyboard(' ');
        expect(column(2)).toEqual(['Shipping lead', 'Receiving lead', 'Quality lead', 'Quality lead', 'None']);
        expect(screen.getByRole('status').textContent).toBe('Sample data table sorted by Owner, descending.');
        expect(ownerButton).toHaveFocus();
    });

    it('keeps the arrow decorative', () => {
        const { container } = render(<AtfConcept10Page />);
        expect(container.querySelector('[aria-hidden="true"] svg.rotate-90')).toHaveClass('xl:rotate-0');
    });

    it('keeps the approved copy exact in the content file', () => {
        expect(concept10.headline).toBe(HEADLINE);
        expect(concept10.subhead).toBe(SUBHEAD);
        expect(concept10.primaryCta).toEqual({ label: 'See the fields your records need', href: '/tools/kde-checker' });
        expect(concept10.verifyCta).toEqual({ label: 'Verify an evidence bundle', href: '/verify' });
        expect(concept10.bookCallCta).toEqual({ label: 'Book a 30-min call', href: '/contact', placement: 'atf_preview_concept_10' });
        expect(concept10.before.caption).toBe('Sample files and sample data');
        expect(concept10.after.disclaimer).toBe(DISCLAIMER);
    });

    it('keeps every content string free of forbidden terms, metrics and long dashes', () => {
        for (const value of contentStrings(concept10)) {
            expect(value).not.toMatch(/pre-revenue|early-stage|revenue|tamper-proof|signed receipt|exactly once|open source|guarantee|certified|compliant|AMW|Agent Middleware/i);
            expect(value).not.toMatch(/[–—$%]/);
        }
    });

    it('keeps visible copy free of hyphens, apart from the live CTA label and identifiers', () => {
        const { bookCallCta, primaryCta, verifyCta, before, after, ...rest } = concept10;
        const visible = [
            ...contentStrings(rest),
            primaryCta.label, verifyCta.label,
            before.heading, before.ariaLabel, before.caption, ...before.files.map(({ gap }) => gap),
            after.heading, after.ariaLabel, after.tableCaption, after.disclaimer, after.sortAnnouncement,
            ...after.columns.map(({ label }) => label),
            ...after.rows.flatMap(({ record, gap, owner }) => [record, gap, owner]),
            ...Object.values(after.stateLabels),
        ];
        for (const value of visible) expect(value).not.toMatch(/-/);
        expect(bookCallCta.label).toBe('Book a 30-min call');
    });

    it('uses only placeholder suppliers and role owners', () => {
        for (const { record, owner } of concept10.after.rows) {
            expect(record).toMatch(/, Supplier [AB]$/);
            expect(['Shipping lead', 'Receiving lead', 'Quality lead', 'None']).toContain(owner);
        }
    });
});
