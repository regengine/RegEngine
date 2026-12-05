import type { Metadata } from 'next';
import { AtfConcept } from '@/components/preview/AtfConcept';
import { atfConcepts } from '@/content/atf-preview';

export const metadata: Metadata = {
  title: 'Concept C | ATF Preview/Beta',
  robots: { index: false, follow: false },
};

export default function ConceptCPage() {
  const concept = atfConcepts.find(({ id }) => id === 'c')!;
  return <AtfConcept content={concept.content} label={concept.label} />;
}
