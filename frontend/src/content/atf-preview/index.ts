import { conceptA } from './concept-a';
import { conceptB } from './concept-b';
import { conceptC } from './concept-c';

export { conceptA, conceptB, conceptC };
export { concept10 } from './concept-10';
export { atfPreviewChrome } from './chrome';
export type {
  AtfConceptContent,
  Concept10Content,
  Concept10FileCard,
  Concept10GapRow,
  Concept10GapState,
  Concept10SortDirection,
  Concept10SortKey,
} from './types';

export const atfConcepts = [
  { id: 'a', label: '1. The request and the files', href: '/preview/atf/a', content: conceptA },
  { id: 'b', label: '2. Watch a file move through the workbench', href: '/preview/atf/b', content: conceptB },
  { id: 'c', label: '3. Show the path', href: '/preview/atf/c', content: conceptC },
] as const;
