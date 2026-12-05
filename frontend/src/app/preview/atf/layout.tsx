import type { Metadata } from 'next';
import type { ReactNode } from 'react';
import Link from 'next/link';
import { Container } from '@/components/layout/container';
import { Section } from '@/components/layout/section';
import { Button } from '@/components/ui/button';

export const metadata: Metadata = {
  title: 'ATF Preview/Beta',
  description: 'Internal preview - not the live homepage. Preview/Beta.',
  robots: { index: false, follow: false },
};

export default function AtfPreviewLayout({ children }: { children: ReactNode }) {
  return (
    <>
      <div className="border-b border-re-border-strong bg-re-surface-inset py-4">
        <Container width="app" className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-subheading text-re-text-primary">
            Internal preview - not the live homepage. Preview/Beta.
          </p>
          <Button variant="secondary" size="lg" asChild>
            <Link href="/preview/atf">Compare all concepts</Link>
          </Button>
        </Container>
      </div>
      <Section width="app" spacing="app" className="py-8 sm:py-12">
        {children}
      </Section>
    </>
  );
}
