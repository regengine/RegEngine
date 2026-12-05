import { describe, expect, expectTypeOf, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { NextRequest } from 'next/server';
import { proxy } from '@/proxy';
import AtfPreviewPage, { metadata as comparisonMetadata } from '@/app/preview/atf/page';
import ConceptAPage, { metadata as conceptAMetadata } from '@/app/preview/atf/a/page';
import ConceptBPage, { metadata as conceptBMetadata } from '@/app/preview/atf/b/page';
import ConceptCPage, { metadata as conceptCMetadata } from '@/app/preview/atf/c/page';
import AtfPreviewLayout, { metadata as layoutMetadata } from '@/app/preview/atf/layout';
import robots from '@/app/robots';
import sitemap from '@/app/sitemap';
import { AtfConcept } from '@/components/preview/AtfConcept';
import { conceptA } from '@/content/atf-preview/concept-a';
import { conceptB } from '@/content/atf-preview/concept-b';
import { conceptC } from '@/content/atf-preview/concept-c';
import type { AtfConceptContent } from '@/content/atf-preview/types';

const concepts = [
    { id: 'a', label: 'Concept A', content: conceptA, Page: ConceptAPage },
    { id: 'b', label: 'Concept B', content: conceptB, Page: ConceptBPage },
    { id: 'c', label: 'Concept C', content: conceptC, Page: ConceptCPage },
];

describe('ATF Preview/Beta', () => {
    it.each(concepts)('$label supplies the shared content shape', ({ content }) => {
        expectTypeOf(content).toMatchTypeOf<AtfConceptContent>();
        const typedContent: AtfConceptContent = content;
        for (const value of [
            content.headline, content.subhead,
            content.visual.label, content.visual.description,
            content.cta.label, content.cta.href,
        ]) {
            expect(value).toEqual(expect.any(String));
            expect(value.trim()).not.toBe('');
        }
        if (typedContent.visual.src !== undefined) {
            expect(typedContent.visual.src).toEqual(expect.any(String));
        }
    });

    it.each([
        ['layout', layoutMetadata],
        ['comparison', comparisonMetadata],
        ['a', conceptAMetadata],
        ['b', conceptBMetadata],
        ['c', conceptCMetadata],
    ])('%s exports noindex, nofollow metadata', (_name, metadata) => {
        expect(metadata).toHaveProperty('robots', { index: false, follow: false });
    });

    it('shows the shared internal-preview banner', () => {
        render(<AtfPreviewLayout><AtfPreviewPage /></AtfPreviewLayout>);
        expect(screen.getByText('Internal preview - not the live homepage. Preview/Beta.')).toBeInTheDocument();
    });

    it('compares all three concepts and links to their solo pages', () => {
        render(<AtfPreviewPage />);
        const destinations = screen.getAllByRole('link').map((link) => link.getAttribute('href'));
        for (const { id, label, content } of concepts) {
            expect(screen.getByText(label)).toBeInTheDocument();
            expect(screen.getByRole('heading', { name: content.headline })).toBeInTheDocument();
            expect(destinations).toContain(`/preview/atf/${id}`);
        }
    });

    it.each(concepts)('$label renders its own full-width hero', ({ Page, label, content }) => {
        render(<Page />);
        expect(screen.getByText(label)).toBeInTheDocument();
        expect(screen.getByRole('heading', { level: 1, name: content.headline })).toBeInTheDocument();
        expect(screen.getByText(content.visual.label)).toBeInTheDocument();
    });

    it('keeps a placeholder CTA inert until its destination is filled', () => {
        const content: AtfConceptContent = {
            ...conceptA,
            cta: { label: '[CTA LABEL PLACEHOLDER]', href: '[CTA HREF PLACEHOLDER]' },
        };
        render(<AtfConcept content={content} label="Concept A" />);
        expect(screen.getByRole('button', { name: content.cta.label })).toBeDisabled();
        expect(screen.queryByRole('link', { name: content.cta.label })).not.toBeInTheDocument();
    });

    it('disallows preview crawling and omits preview routes from the sitemap', () => {
        const { rules } = robots();
        const allRules = Array.isArray(rules) ? rules : [rules];
        expect(allRules.some((rule) => rule.userAgent === '*' && rule.disallow?.includes('/preview/'))).toBe(true);
        expect(sitemap().some(({ url }) => new URL(url).pathname.startsWith('/preview/'))).toBe(false);
    });

    it.each(['/preview/atf', '/preview/atf/a', '/preview/atf/b', '/preview/atf/c'])(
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
