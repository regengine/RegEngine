import type { Metadata } from 'next';
import Link from 'next/link';
import { AtfConcept } from '@/components/preview/AtfConcept';
import { Button } from '@/components/ui/button';
import { atfConcepts } from '@/content/atf-preview';

export const metadata: Metadata = {
  title: 'ATF Concept Comparison | Preview/Beta',
  robots: { index: false, follow: false },
};

export default function AtfComparisonPage() {
  return (
    <div className="space-y-8">
      <h1 className="font-display text-heading-lg text-re-text-primary">ATF concept comparison</h1>
      <div className="grid grid-cols-1 gap-6 xl:grid-cols-3">
        {atfConcepts.map(({ id, label, href, content }) => (
          <article key={id} aria-label={label} className="flex min-w-0 flex-col gap-6 rounded-lg border border-re-border bg-re-surface-card p-6">
            <AtfConcept content={content} label={label} compact />
            <Button variant="secondary" size="lg" asChild className="mt-auto">
              <Link href={href}>View {label}</Link>
            </Button>
          </article>
        ))}
      </div>
    </div>
  );
}
