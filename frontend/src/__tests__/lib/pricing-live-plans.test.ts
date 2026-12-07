import { describe, expect, it } from 'vitest';
import { pricingTiersFromLivePlans } from '@/lib/pricing-live-plans';

const staticTiers = [
    {
        id: 'base',
        name: 'Base',
        description: 'static description',
        features: ['CSV upload', 'EPCIS 2.0 export (Preview)'],
    },
    {
        id: 'standard',
        name: 'Standard',
        description: 'static standard',
        features: ['Everything in Base'],
    },
];

describe('pricingTiersFromLivePlans', () => {
    it('keeps a plan when annual amounts are null', () => {
        const tiers = pricingTiersFromLivePlans(staticTiers, [
            {
                id: 'base',
                name: 'Base',
                ga_monthly: 99,
                ga_annual: null,
                partner_monthly: 49,
                partner_annual: null,
            },
        ]);

        expect(tiers).toHaveLength(1);
        expect(tiers[0]).toMatchObject({
            id: 'base',
            gaMonthly: 99,
            gaAnnual: null,
            partnerMonthly: 49,
            partnerAnnual: null,
            description: 'static description',
            features: ['CSV upload', 'EPCIS 2.0 export (Preview)'],
        });
    });

    it('drops a plan whose monthly amount is not a number', () => {
        const tiers = pricingTiersFromLivePlans(staticTiers, [
            {
                id: 'base',
                name: 'Base',
                ga_monthly: 99,
                partner_monthly: null,
            },
            {
                id: 'standard',
                name: 'Standard',
                partner_monthly: 149,
            },
            {
                id: 'enterprise',
                name: 'Enterprise',
                ga_monthly: 500,
                partner_monthly: 250,
            },
        ]);

        expect(tiers).toEqual([]);
    });

    it('keeps numeric annual amounts and labels a live EPCIS feature', () => {
        const tiers = pricingTiersFromLivePlans(staticTiers, [
            {
                id: 'base',
                name: 'Base',
                description: 'live description',
                ga_monthly: 99,
                ga_annual: 79,
                partner_monthly: 49,
                partner_annual: 39,
                features: ['EPCIS 2.0 export'],
            },
        ]);

        expect(tiers).toHaveLength(1);
        expect(tiers[0]).toMatchObject({
            gaAnnual: 79,
            partnerAnnual: 39,
            gaMonthly: 99,
            partnerMonthly: 49,
            description: 'live description',
            features: ['EPCIS 2.0 export (Preview)'],
        });
    });
});
