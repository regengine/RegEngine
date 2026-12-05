import type { Metadata } from 'next';
import { Concept10Hero } from '@/components/preview/Concept10Hero';
import { concept10 } from '@/content/atf-preview';

export const metadata: Metadata = {
  title: 'Concept 10 | ATF Preview/Beta',
  robots: { index: false, follow: false },
};

export default function AtfConcept10Page() {
  return <Concept10Hero content={concept10} />;
}
