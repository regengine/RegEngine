import type { Metadata } from 'next';
import { AtfConcept } from '@/components/preview/AtfConcept';
import { conceptA } from '@/content/atf-preview';

export const metadata: Metadata = {
  title: 'Concept A | ATF Preview/Beta',
  robots: { index: false, follow: false },
};

export default function ConceptAPage() {
  return <AtfConcept content={conceptA} label="Concept A" />;
}
