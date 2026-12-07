import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { PricingPageClient } from '@/components/pricing/PricingPageClient';

vi.mock('next/navigation', () => ({
    useRouter: () => ({
        push: vi.fn(),
        replace: vi.fn(),
        prefetch: vi.fn(),
        back: vi.fn(),
    }),
}));

function tier(prices: {
    gaMonthly: number;
    gaAnnual: number | null;
    partnerMonthly: number;
    partnerAnnual: number | null;
}) {
    return {
        id: 'base',
        name: 'Base',
        icon: 'zap',
        description: '1 facility',
        highlighted: false,
        cta: 'Apply for Base',
        features: ['CSV upload'],
        ...prices,
    };
}

function renderTier(prices: {
    gaMonthly: number;
    gaAnnual: number | null;
    partnerMonthly: number;
    partnerAnnual: number | null;
}) {
    render(
        <PricingPageClient
            pricingTiers={[tier(prices)]}
            comparisonRows={[]}
            faq={[]}
        />,
    );
}

describe('PricingPageClient live prices', () => {
    it('shows the monthly founding price when annual amounts are null', () => {
        renderTier({
            gaMonthly: 99,
            gaAnnual: null,
            partnerMonthly: 49,
            partnerAnnual: null,
        });

        expect(screen.getByText('$49')).toBeInTheDocument();
        expect(screen.getByText('$99/mo')).toBeInTheDocument();
        expect(screen.getByText(/standard list price · billed monthly/i)).toBeInTheDocument();
        expect(screen.queryByText(/billed annually/i)).not.toBeInTheDocument();
        expect(screen.getByRole('link', { name: /apply for base/i })).toHaveAttribute(
            'href',
            '/signup?plan=base&billing=monthly',
        );
    });

    it('shows annual comparison copy without switching checkout off monthly', () => {
        renderTier({
            gaMonthly: 99,
            gaAnnual: 79,
            partnerMonthly: 49,
            partnerAnnual: 39,
        });

        expect(screen.getByText('$39')).toBeInTheDocument();
        expect(screen.getByText('$79/mo')).toBeInTheDocument();
        expect(screen.getByText(/standard list price · billed annually/i)).toBeInTheDocument();
        expect(screen.getByText('$49/mo if billed monthly')).toBeInTheDocument();
        expect(screen.getByRole('link', { name: /apply for base/i })).toHaveAttribute(
            'href',
            '/signup?plan=base&billing=monthly',
        );
    });
});
