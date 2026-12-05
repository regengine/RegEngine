import type { Metadata } from 'next';
import { AtfConcept } from '@/components/preview/AtfConcept';
import { conceptB } from '@/content/atf-preview';

export const metadata: Metadata = {
  title: 'Concept B | ATF Preview/Beta',
  robots: { index: false, follow: false },
};

export default function ConceptBPage() {
  return <AtfConcept content={conceptB} label="Concept B" />;
}
