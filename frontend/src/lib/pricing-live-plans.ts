export interface LiveBillingPlan {
    id: string;
    name: string;
    description?: string;
    ga_monthly?: number | null;
    ga_annual?: number | null;
    partner_monthly?: number | null;
    partner_annual?: number | null;
    features?: string[];
}

interface StaticPricingTier {
    id: string;
    description: string;
    features: string[];
}

export interface PricedTierFields {
    gaMonthly: number;
    gaAnnual: number | null;
    partnerMonthly: number;
    partnerAnnual: number | null;
    description: string;
    features: string[];
}

/** Keep Preview on any live billing feature string that names EPCIS without a status label. */
function ensureEpcisPreviewLabel(features: string[]): string[] {
    return features.map((feature) => {
        if (!/epcis/i.test(feature)) return feature;
        if (/\bpreview\b/i.test(feature)) return feature;
        return `${feature.trimEnd()} (Preview)`;
    });
}

/**
 * Join static tier copy to live billing plans.
 *
 * Annual amounts may be null: annual pricing is unapproved, and dropping a
 * plan for that used to render an empty pricing page. Monthly amounts must
 * be numbers or the plan is omitted rather than shown with a missing price.
 */
export function pricingTiersFromLivePlans<T extends StaticPricingTier>(
    staticTiers: readonly T[],
    livePlans: readonly LiveBillingPlan[],
): Array<T & PricedTierFields> {
    return staticTiers.flatMap((tier) => {
        const live = livePlans.find((plan) => plan.id === tier.id);
        if (!live) return [];
        const { ga_monthly, ga_annual, partner_monthly, partner_annual } = live;
        if (typeof ga_monthly !== 'number' || typeof partner_monthly !== 'number') {
            return [];
        }
        return [{
            ...tier,
            gaMonthly: ga_monthly,
            gaAnnual: ga_annual ?? null,
            partnerMonthly: partner_monthly,
            partnerAnnual: partner_annual ?? null,
            description: live.description ?? tier.description,
            features: ensureEpcisPreviewLabel(
                Array.isArray(live.features) && live.features.length > 0 ? live.features : tier.features,
            ),
        }];
    });
}
