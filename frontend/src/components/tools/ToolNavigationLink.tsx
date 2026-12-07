import Link from 'next/link';
import type { ReactNode } from 'react';

/** Permissions-Policy applies to documents, not client-side route transitions. */
export function ToolNavigationLink({
    href, className, children,
}: { href: string; className?: string; children: ReactNode }) {
    const path = href.split(/[?#]/)[0].replace(/\/$/, '');
    if (['/tools/scan', '/fsma/field-capture', '/mobile/capture'].includes(path)) {
        return <a href={href} className={className}>{children}</a>;
    }
    return <Link href={href} className={className}>{children}</Link>;
}
