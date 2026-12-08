import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ToolNavigationLink } from '@/components/tools/ToolNavigationLink';

vi.mock('next/link', () => ({
    default: ({ children, ...props }: any) => <a {...props} data-client-navigation>{children}</a>,
}));

describe('camera document navigation', () => {
    it.each(['/tools/scan', '/fsma/field-capture?tenant_id=synthetic', '/mobile/capture'])(
        'uses a new document for %s', href => {
            render(<ToolNavigationLink href={href}>Camera</ToolNavigationLink>);
            expect(screen.getByRole('link')).toHaveAttribute('href', href);
            expect(screen.getByRole('link')).not.toHaveAttribute('data-client-navigation');
        },
    );
    it('retains client navigation for ordinary tools', () => {
        render(<ToolNavigationLink href="/tools/ftl-checker">Checklist</ToolNavigationLink>);
        expect(screen.getByRole('link')).toHaveAttribute('data-client-navigation');
    });
});
