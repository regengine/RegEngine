import { conceptA } from './concept-a';
import { conceptB } from './concept-b';
import { conceptC } from './concept-c';

export { conceptA, conceptB, conceptC };
export type { AtfConceptContent } from './types';

export const atfConcepts = [
  { id: 'a', label: 'Concept A', href: '/preview/atf/a', content: conceptA },
  { id: 'b', label: 'Concept B', href: '/preview/atf/b', content: conceptB },
  { id: 'c', label: 'Concept C', href: '/preview/atf/c', content: conceptC },
] as const;
