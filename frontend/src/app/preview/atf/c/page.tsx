import type { Metadata } from 'next';
import { AtfConcept } from '@/components/preview/AtfConcept';
import { conceptC } from '@/content/atf-preview';

export const metadata: Metadata = {
  title: 'Concept C | ATF Preview/Beta',
  robots: { index: false, follow: false },
};

export default function ConceptCPage() {
  return <AtfConcept content={conceptC} label="Concept C" />;
}
