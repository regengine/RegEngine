import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useCreateCheckout } from '@/hooks/use-billing';

const fetchWithCsrf = vi.hoisted(() => vi.fn());

vi.mock('@/lib/fetch-with-csrf', () => ({
    fetchWithCsrf,
}));

function CheckoutProbe({ cycle }: { cycle?: string }) {
    const checkout = useCreateCheckout();
    return (
        <button
            type="button"
            onClick={() => checkout.mutate({ tier_id: 'base', billing_cycle: cycle })}
        >
            Check out
        </button>
    );
}

function renderProbe(cycle?: string) {
    const client = new QueryClient({
        defaultOptions: {
            queries: { retry: false },
            mutations: { retry: false },
        },
    });
    function Wrapper({ children }: { children: ReactNode }) {
        return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }
    render(<CheckoutProbe cycle={cycle} />, { wrapper: Wrapper });
}

function checkoutBody(): string {
    const calls = fetchWithCsrf.mock.calls.filter((entry) => String(entry[0]).includes('/api/billing/checkout'));
    const call = calls[calls.length - 1];
    expect(call).toBeDefined();
    return String(call?.[1]?.body);
}

describe('useCreateCheckout billing period', () => {
    beforeEach(() => {
        fetchWithCsrf.mockReset();
    });

    it('sends monthly when the caller omits a cycle', async () => {
        fetchWithCsrf.mockImplementation(async (url: string) => {
            if (String(url).includes('/api/session')) {
                return { ok: false, json: async () => ({}) };
            }
            return {
                ok: true,
                json: async () => ({
                    session_id: 'cs_test',
                    checkout_url: 'https://checkout.stripe.com/c/pay/cs_test',
                    plan: 'base',
                    billing_period: 'monthly',
                    amount: 49,
                }),
            };
        });

        renderProbe();
        await userEvent.click(screen.getByRole('button', { name: 'Check out' }));

        await waitFor(() => {
            expect(checkoutBody()).toBe(JSON.stringify({
                plan_id: 'base',
                billing_period: 'monthly',
            }));
        });
    });

    it('keeps an explicit annual cycle', async () => {
        fetchWithCsrf.mockImplementation(async (url: string) => {
            if (String(url).includes('/api/session')) {
                return { ok: false, json: async () => ({}) };
            }
            return {
                ok: true,
                json: async () => ({
                    session_id: 'cs_test',
                    checkout_url: 'https://checkout.stripe.com/c/pay/cs_test',
                    plan: 'base',
                    billing_period: 'annual',
                    amount: 39,
                }),
            };
        });

        renderProbe('annual');
        await userEvent.click(screen.getByRole('button', { name: 'Check out' }));

        await waitFor(() => {
            expect(checkoutBody()).toBe(JSON.stringify({
                plan_id: 'base',
                billing_period: 'annual',
            }));
        });
    });
});
