import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

const notFound = vi.fn(() => {
    throw new Error('NEXT_NOT_FOUND');
});
vi.mock('next/navigation', () => ({ notFound: () => notFound() }));

import CTELandingPage, { generateMetadata, generateStaticParams } from '@/app/fsma-204/[cte]/page';

const params = (cte: string) => ({ params: Promise.resolve({ cte }) });
const renderCte = async (cte: string) => render(await CTELandingPage(params(cte)));
/** Text of the first column of the KDE table. */
const kdeFields = () =>
    screen
        .getAllByRole('row')
        .slice(1)
        .map((row) => row.querySelector('td')?.textContent ?? '');

describe('/fsma-204/[cte] slugs', () => {
    it('publishes hyphen slugs only', () => {
        const slugs = generateStaticParams().map((p) => p.cte);
        expect(slugs).toEqual([
            'harvesting',
            'cooling',
            'initial-packing',
            'shipping',
            'receiving',
            'transformation',
            'first-land-based-receiving',
        ]);
        expect(slugs.filter((s) => s.includes('_'))).toEqual([]);
    });

    it.each([
        ['initial-packing', 'Initial Packing'],
        ['first-land-based-receiving', 'First Land-Based Receiving'],
    ])('serves /fsma-204/%s', async (slug, name) => {
        await renderCte(slug);
        expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent(name);
    });

    it.each([
        ['initial_packing', 'initial-packing'],
        ['first_land_based_receiving', 'first-land-based-receiving'],
    ])('keeps the legacy %s URL and points it at the hyphen canonical', async (legacy, canonical) => {
        const [legacyMeta, canonicalMeta] = await Promise.all([
            generateMetadata(params(legacy)),
            generateMetadata(params(canonical)),
        ]);
        expect(legacyMeta).toEqual(canonicalMeta);
        expect(legacyMeta.alternates?.canonical).toBe(`/fsma-204/${canonical}`);
        expect(legacyMeta.openGraph?.url).toBe(`/fsma-204/${canonical}`);

        await renderCte(legacy);
        expect(notFound).not.toHaveBeenCalled();
    });

    it('returns 404 for a slug that is not a CTE', async () => {
        expect(await generateMetadata(params('not-a-cte'))).toEqual({});
        await expect(CTELandingPage(params('not-a-cte'))).rejects.toThrow('NEXT_NOT_FOUND');
    });
});

describe('/fsma-204/[cte] KDE copy follows the rule text', () => {
    it('names the packing location, not the farm, as the TLC source (§1.1330(a)(14))', async () => {
        await renderCte('initial-packing');
        const rows = screen.getAllByRole('row').map((r) => r.textContent ?? '');
        const source = rows.filter((r) => /This is the TLC source/.test(r));
        expect(source).toHaveLength(1);
        expect(source[0]).toMatch(/where the food was initially packed/);
        expect(source[0]).not.toMatch(/farm|growing area/i);
    });

    it('lists the §1.1330(a) harvest, cooling and receipt fields for initial packing', async () => {
        await renderCte('initial-packing');
        const fields = kdeFields();
        expect(fields).toHaveLength(16);
        for (const field of [
            'Commodity and variety of the food received',
            'Date the food was received',
            'Quantity / Unit of Measure received',
            'Location description for the harvest farm',
            'Field or growing area name (produce)',
            'Harvester business name and phone number',
            'Date of harvesting',
            'Cooling location (if applicable)',
            'Date of cooling (if applicable)',
            'TLC source reference (if applicable)',
        ]) {
            expect(fields).toContain(field);
        }
    });

    it('lists the §1.1335 fields and no vessel identity for first land-based receiving', async () => {
        await renderCte('first-land-based-receiving');
        const fields = kdeFields();
        expect(fields).toEqual([
            'Traceability Lot Code (TLC)',
            'Species or product description',
            'Quantity / Unit of Measure',
            'Harvest date range and locations',
            'Location description for the first land-based receiver',
            'TLC source reference (if applicable)',
            'Date the food was landed',
            'Reference Document Type and Number',
        ]);
        expect(fields.join(' ')).not.toMatch(/vessel/i);
        expect(document.body.textContent).toMatch(/§1\.1335 does not list the vessel name or address/);
        expect(document.body.textContent).not.toMatch(/domestic traceability chain/);
    });

    it('does not call conditional fields mandatory', async () => {
        await renderCte('initial-packing');
        expect(document.body.textContent).not.toMatch(/Every field is mandatory/);
    });
});
