import type { ReactNode } from 'react';
import { Section } from '@/components/layout/section';

/**
 * Padded frame for the A, B, C concept pages and their comparison page.
 * Concept 10 at /preview/atf sits outside this group because its split is
 * full width. The banner and noindex metadata come from the parent layout.
 */
export default function AtfConceptsLayout({ children }: { children: ReactNode }) {
  return (
    <Section width="app" spacing="app" className="py-8 sm:py-12">
      {children}
    </Section>
  );
}
