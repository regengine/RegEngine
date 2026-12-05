import Link from 'next/link';
import { ArrowRight, FileWarning } from 'lucide-react';
import { BookCallLink } from '@/components/conversion/BookCallLink';
import { Container } from '@/components/layout/container';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import type { Concept10Content } from '@/content/atf-preview';
import { cn } from '@/lib/utils';
import { Concept10SortableTable } from './Concept10SortableTable';

/** Static tilt and offset per card. No animation, so reduced motion needs no override. */
const CARD_PLACEMENT = [
  '-rotate-3 self-start',
  'rotate-2 self-end sm:mt-8',
  'rotate-1 self-start',
  '-rotate-2 self-end sm:mt-6',
  'rotate-3 self-start sm:-mt-2',
];

const CTA_CLASS = 'h-auto min-h-11 max-w-full whitespace-normal py-3 text-center';
const EYEBROW_CLASS = 'font-mono text-label uppercase text-re-text-tertiary';

export function Concept10Hero({ content }: { content: Concept10Content }) {
  const { before, after, sampleLabel } = content;

  return (
    <div className="bg-re-surface-base">
      <Container as="section" width="marketing" aria-labelledby="concept-10-headline" className="py-12 text-center sm:py-16">
        <h1 id="concept-10-headline" className="mx-auto max-w-[22ch] text-balance font-display text-display text-re-text-primary">
          {content.headline}
        </h1>
        <p className="mx-auto mt-6 max-w-[68ch] text-body text-re-text-secondary">{content.subhead}</p>
        <div role="group" aria-label={content.ctaGroupLabel} className="mt-8 flex flex-wrap items-center justify-center gap-x-6 gap-y-3">
          <Button asChild size="lg" className={CTA_CLASS}>
            <Link href={content.primaryCta.href}>{content.primaryCta.label}</Link>
          </Button>
          <Button asChild variant="link" size="lg" className={CTA_CLASS}>
            <Link href={content.verifyCta.href}>{content.verifyCta.label}</Link>
          </Button>
          <Button asChild variant="secondary" size="lg" className={CTA_CLASS}>
            <BookCallLink href={content.bookCallCta.href} placement={content.bookCallCta.placement}>
              {content.bookCallCta.label}
            </BookCallLink>
          </Button>
        </div>
      </Container>

      <div className="relative grid border-y border-re-border xl:grid-cols-[5fr_7fr]">
        <section aria-label={before.ariaLabel} className="flex min-w-0 flex-col overflow-hidden bg-re-surface-inset px-5 py-10 sm:px-8 xl:px-10 xl:py-12">
          <div className="flex flex-wrap items-center gap-3">
            <h2 className={EYEBROW_CLASS}>{before.heading}</h2>
            <Badge tone="neutral" size="sm">{sampleLabel}</Badge>
          </div>
          <ul className="mt-8 flex flex-1 flex-col gap-5 sm:flex-row sm:flex-wrap sm:content-start sm:justify-center sm:gap-6">
            {before.files.map((file, index) => (
              <li
                key={file.id}
                className={cn(
                  'w-56 max-w-full rounded-lg border border-re-border bg-re-surface-card p-4 xl:w-52 2xl:w-56',
                  CARD_PLACEMENT[index % CARD_PLACEMENT.length],
                )}
              >
                <p className="break-words font-mono text-ui text-re-text-primary">{file.fileName}</p>
                <span className="mt-3 block h-1.5 w-3/5 rounded-full bg-re-border" aria-hidden="true" />
                <Badge tone="danger" className="mt-3">
                  <FileWarning className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  {file.gap}
                </Badge>
                <p className="mt-3 font-mono text-label uppercase text-re-text-tertiary">{sampleLabel}</p>
              </li>
            ))}
          </ul>
          <p className="mt-8 text-small text-re-text-tertiary">{before.caption}</p>
        </section>

        <div
          aria-hidden="true"
          className="z-10 -my-6 flex h-12 w-12 items-center justify-center justify-self-center rounded-full border border-re-border bg-re-surface-card text-re-brand xl:absolute xl:left-5/12 xl:top-1/2 xl:my-0 xl:-translate-x-1/2 xl:-translate-y-1/2"
        >
          <ArrowRight className="h-5 w-5 rotate-90 xl:rotate-0" strokeWidth={1.75} />
        </div>

        <section aria-label={after.ariaLabel} className="flex min-w-0 flex-col bg-re-success-bg px-5 py-10 sm:px-8 xl:px-10 xl:py-12">
          <div className="flex flex-wrap items-center gap-3">
            <h2 className={EYEBROW_CLASS}>{after.heading}</h2>
            <Badge tone="neutral" size="sm">{sampleLabel}</Badge>
          </div>
          <div className="mt-8 min-w-0 flex-1">
            <Concept10SortableTable table={after} sampleLabel={sampleLabel} />
          </div>
          <p className="mt-8 text-small text-re-text-secondary xl:text-right">{after.disclaimer}</p>
        </section>
      </div>
    </div>
  );
}
