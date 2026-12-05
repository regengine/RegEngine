import type { Metadata } from 'next';
import type { ReactNode } from 'react';
import Link from 'next/link';
import { Container } from '@/components/layout/container';
import { Button } from '@/components/ui/button';
import { atfPreviewChrome } from '@/content/atf-preview';

export const metadata: Metadata = {
  title: 'ATF Preview/Beta',
  description: atfPreviewChrome.banner,
  robots: { index: false, follow: false },
  // Omit the root layout's canonical and Open Graph tags, which resolve
  // against metadataBase https://regengine.co and would advertise these
  // noindex preview routes as production pages.
  alternates: { canonical: null },
  openGraph: null,
};

export default function AtfPreviewLayout({ children }: { children: ReactNode }) {
  return (
    <>
      <div className="border-b border-re-border-strong bg-re-surface-inset py-4">
        <Container width="app" className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-subheading text-re-text-primary">{atfPreviewChrome.banner}</p>
          <nav aria-label={atfPreviewChrome.navLabel} className="flex flex-wrap gap-3">
            {atfPreviewChrome.links.map(({ href, label }) => (
              <Button key={href} variant="secondary" size="lg" asChild>
                <Link href={href}>{label}</Link>
              </Button>
            ))}
          </nav>
        </Container>
      </div>
      {children}
    </>
  );
}
