import type { Metadata } from 'next';
import { AtfConcept } from '@/components/preview/AtfConcept';
import { atfConcepts } from '@/content/atf-preview';

export const metadata: Metadata = {
  title: 'Concept B | ATF Preview/Beta',
  robots: { index: false, follow: false },
};

export default function ConceptBPage() {
  const concept = atfConcepts.find(({ id }) => id === 'b')!;
  return <AtfConcept content={concept.content} label={concept.label} />;
}
