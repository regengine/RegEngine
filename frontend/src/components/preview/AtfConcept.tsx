import Image from 'next/image';
import Link from 'next/link';
import { Button } from '@/components/ui/button';
import type { AtfConceptContent } from '@/content/atf-preview';
import { cn } from '@/lib/utils';

interface AtfConceptProps {
  content: AtfConceptContent;
  label: string;
  compact?: boolean;
}

export function AtfConcept({ content, label, compact = false }: AtfConceptProps) {
  const Heading = compact ? 'h2' : 'h1';
  const ctaHref = content.cta.href.trim();
  const ctaIsPlaceholder = !ctaHref || ctaHref.startsWith('[');
  const ctaClassName = 'h-auto min-h-11 max-w-full whitespace-normal break-words py-3 text-center';

  return (
    <div className={cn('grid min-w-0 gap-8', !compact && 'lg:grid-cols-2 lg:items-center')}>
      <div className="min-w-0 space-y-6">
        <p className="text-subheading text-re-text-muted">{label}</p>
        <Heading className={cn('break-words font-display text-re-text-primary', compact ? 'text-heading-lg' : 'text-display')}>
          {content.headline}
        </Heading>
        <p className="break-words text-body text-re-text-secondary">{content.subhead}</p>
        {ctaIsPlaceholder ? (
          <Button size="lg" disabled className={ctaClassName}>{content.cta.label}</Button>
        ) : (
          <Button size="lg" asChild className={ctaClassName}>
            <Link href={ctaHref}>{content.cta.label}</Link>
          </Button>
        )}
      </div>
      <div className="flex min-h-64 min-w-0 flex-col items-center justify-center gap-4 rounded-lg border-2 border-dashed border-re-border-strong bg-re-surface-inset p-6 text-center">
        {content.visual.src && (
          <Image
            src={content.visual.src}
            alt={content.visual.label}
            width={960}
            height={540}
            sizes={compact ? '(min-width: 1280px) 33vw, 100vw' : '(min-width: 1024px) 50vw, 100vw'}
            className="h-auto w-full object-contain"
          />
        )}
        <p className="break-words text-subheading text-re-text-primary">{content.visual.label}</p>
        <p className="break-words text-ui text-re-text-secondary">{content.visual.description}</p>
      </div>
    </div>
  );
}
