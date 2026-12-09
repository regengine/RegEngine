import { describe, expect, expectTypeOf, it } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { NextRequest } from 'next/server';
import { proxy } from '@/proxy';
import AtfPreviewPage, { metadata as comparisonMetadata } from '@/app/preview/atf/(concepts)/compare/page';
import ConceptAPage, { metadata as conceptAMetadata } from '@/app/preview/atf/(concepts)/a/page';
import ConceptBPage, { metadata as conceptBMetadata } from '@/app/preview/atf/(concepts)/b/page';
import ConceptCPage, { metadata as conceptCMetadata } from '@/app/preview/atf/(concepts)/c/page';
import { metadata as concept10Metadata } from '@/app/preview/atf/page';
import AtfPreviewLayout, { metadata as layoutMetadata } from '@/app/preview/atf/layout';
import robots from '@/app/robots';
import sitemap from '@/app/sitemap';
import { atfConcepts } from '@/content/atf-preview';
import { conceptA } from '@/content/atf-preview/concept-a';
import { conceptB } from '@/content/atf-preview/concept-b';
import { conceptC } from '@/content/atf-preview/concept-c';
import type { AtfConceptContent } from '@/content/atf-preview/types';

const concepts = [
    {
        id: 'a',
        label: '1. The request and the files',
        content: conceptA,
        Page: ConceptAPage,
        approved: {
            headline: 'FDA can ask for a sortable spreadsheet in 24 hours. Supplier files do not arrive that way.',
            subhead: 'RegEngine, in Preview and Beta, checks those files for missing traceability fields, sends each gap to an owner, and keeps accepted records in a ledger you can export to support a response.',
            visual: {
                label: 'Sample visual (sample data, not a customer file)',
                description: 'A split of a generic supplier spreadsheet and the same rows after a check. Highlight missing lot code or date cells on the left. On the right, show gap, owner, and status. Label it as sample data, not a customer file.',
            },
            cta: { label: 'See the fields your records need', href: '/tools/kde-checker' },
        },
    },
    {
        id: 'b',
        label: '2. Watch a file move through the workbench',
        content: conceptB,
        Page: ConceptBPage,
        approved: {
            headline: 'Upload a supplier file. See the gaps. Keep what passes.',
            subhead: 'RegEngine, in Preview and Beta, checks CSV uploads or JSON events for missing Critical Tracking Event and Key Data Element fields, then stores accepted records in a ledger you can export.',
            visual: {
                label: 'Sample visual (sample walkthrough, not a customer file)',
                description: 'A short sample walkthrough. The visitor picks Shipping or Receiving, sees a sample record with two missing fields, watches the gap get an owner, then sees accepted records enter the ledger and an export package marked drafted. Label every screen as a sample walkthrough, not a customer file.',
            },
            cta: { label: 'Verify an evidence bundle', href: '/verify' },
        },
    },
    {
        id: 'c',
        label: '3. Show the path',
        content: conceptC,
        Page: ConceptCPage,
        approved: {
            headline: 'A workbench for the records the Food Traceability Rule asks you to hold.',
            subhead: 'In Preview and Beta, RegEngine takes supplier records in, flags missing fields, gives every gap an owner, and stores accepted records for export when FDA or a buyer asks.',
            visual: {
                label: 'Sample visual (five step path)',
                description: 'The five step path already on the site, placed in the hero: Ingest, Check, Fix, Commit, Export. Keep the live Commit caveat visible: Commit is not a certification, not an FDA gate, and not a retailer gate. Show object states (blocked, needs correction, corrected, committed, exported) with the existing note that these statuses do not establish readiness for a recall, a retailer, or an FDA request.',
            },
            cta: { label: 'Talk it through', href: '/contact' },
        },
    },
];

function contentStrings(value: unknown): string[] {
    if (typeof value === 'string') return [value];
    if (value !== null && typeof value === 'object') {
        return Object.values(value).flatMap(contentStrings);
    }
    return [];
}

describe('ATF Preview/Beta', () => {
    it('registers the approved labels, routes, and exact copy', () => {
        expect(atfConcepts).toEqual(concepts.map(({ id, label, approved }) => ({
            id,
            label,
            href: `/preview/atf/${id}`,
            content: approved,
        })));
    });

    it.each(concepts)('$label supplies the shared content shape', ({ content }) => {
        expectTypeOf(content).toMatchTypeOf<AtfConceptContent>();
        for (const value of [
            content.headline, content.subhead,
            content.visual.label, content.visual.description,
            content.cta.label, content.cta.href,
        ]) {
            expect(value).toEqual(expect.any(String));
            expect(value.trim()).not.toBe('');
        }
    });

    it.each([
        ['layout', layoutMetadata],
        ['concept 10', concept10Metadata],
        ['comparison', comparisonMetadata],
        ['a', conceptAMetadata],
        ['b', conceptBMetadata],
        ['c', conceptCMetadata],
    ])('%s exports noindex, nofollow metadata', (_name, metadata) => {
        expect(metadata).toHaveProperty('robots', { index: false, follow: false });
    });

    it('omits the production canonical and Open Graph tags on the preview layout', () => {
        expect(layoutMetadata.alternates).toEqual({ canonical: null });
        expect(layoutMetadata.openGraph).toBeNull();
        expect(layoutMetadata.robots).toEqual({ index: false, follow: false });
    });

    it('shows the shared internal-preview banner', () => {
        render(<AtfPreviewLayout><AtfPreviewPage /></AtfPreviewLayout>);
        expect(screen.getByText('Internal preview, not the live homepage. Preview/Beta.')).toBeInTheDocument();
    });

    it('links the banner to concept 10 and to the comparison page', () => {
        render(<AtfPreviewLayout><AtfPreviewPage /></AtfPreviewLayout>);
        const nav = within(screen.getByRole('navigation', { name: 'Preview concepts' }));
        expect(nav.getByRole('link', { name: 'Concept 10' })).toHaveAttribute('href', '/preview/atf');
        expect(nav.getByRole('link', { name: 'Compare all concepts' })).toHaveAttribute('href', '/preview/atf/compare');
    });

    it('compares all three concepts and links to their solo pages', () => {
        render(<AtfPreviewPage />);
        const destinations = screen.getAllByRole('link').map((link) => link.getAttribute('href'));
        for (const { id, label, approved } of concepts) {
            expect(screen.getByText(label)).toBeInTheDocument();
            expect(screen.getByRole('heading', { name: approved.headline }).textContent).toBe(approved.headline);
            expect(screen.getByRole('link', { name: approved.cta.label })).toHaveAttribute('href', approved.cta.href);
            expect(destinations).toContain(`/preview/atf/${id}`);
        }
    });

    it.each(concepts)('$label renders its exact copy and a working CTA link', ({ Page, label, approved }) => {
        render(<Page />);
        expect(screen.getByText(label)).toBeInTheDocument();
        expect(screen.getByRole('heading', { level: 1, name: approved.headline }).textContent).toBe(approved.headline);
        expect(screen.getByText(approved.subhead).textContent).toBe(approved.subhead);
        expect(screen.getByText(approved.visual.label).textContent).toBe(approved.visual.label);
        expect(screen.getByText(approved.visual.description).textContent).toBe(approved.visual.description);
        expect(screen.getByText(approved.visual.label).parentElement).toHaveClass('border-dashed');

        const cta = screen.getByRole('link', { name: approved.cta.label });
        expect(cta.tagName).toBe('A');
        expect(cta.textContent).toBe(approved.cta.label);
        expect(cta).toHaveAttribute('href', approved.cta.href);
        expect(cta).not.toHaveAttribute('aria-disabled', 'true');
        expect(screen.queryByRole('button', { name: approved.cta.label })).not.toBeInTheDocument();
    });

    it('keeps every concept content string free of forbidden terms', () => {
        for (const value of contentStrings(atfConcepts)) {
            expect(value).not.toMatch(/pre-revenue|early-stage|revenue|\$|AMW|Agent Middleware/i);
        }
    });

    it.each(atfConcepts)('$label keeps headline, subhead, and CTA label free of dashes', ({ content }) => {
        for (const value of [content.headline, content.subhead, content.cta.label]) {
            expect(value).not.toMatch(/[-\u2013\u2014]/);
        }
    });

    it('disallows preview crawling and omits preview routes from the sitemap', () => {
        const { rules } = robots();
        const allRules = Array.isArray(rules) ? rules : [rules];
        expect(allRules.some((rule) => rule.userAgent === '*' && rule.disallow?.includes('/preview/'))).toBe(true);
        expect(sitemap().some(({ url }) => new URL(url).pathname.startsWith('/preview/'))).toBe(false);
    });

    it.each(['/preview/atf', '/preview/atf/compare', '/preview/atf/a', '/preview/atf/b', '/preview/atf/c'])(
        '%s is public and forwards the enforced CSP nonce',
        async (pathname) => {
            const response = await proxy(new NextRequest(new URL(pathname, 'http://localhost')));
            expect(response.status).toBe(200);
            expect(response.headers.get('x-middleware-next')).toBe('1');
            expect(response.headers.get('location')).toBeNull();

            const noncePattern = /script-src[^;]*'nonce-([A-Za-z0-9+/=]+)'/;
            const requestCsp = response.headers.get('x-middleware-request-content-security-policy') ?? '';
            const responseCsp = response.headers.get('content-security-policy') ?? '';
            const nonce = requestCsp.match(noncePattern)?.[1];
            expect(nonce).toBeTruthy();
            expect(responseCsp.match(noncePattern)?.[1]).toBe(nonce);
            expect(response.headers.get('x-middleware-request-x-nonce')).toBe(nonce);
        },
    );
});
