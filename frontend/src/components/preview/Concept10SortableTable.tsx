'use client';

import { useMemo, useState } from 'react';
import { ArrowDown, ArrowUp, ChevronsUpDown } from 'lucide-react';
import { StatusBadge } from '@/components/ui/status-badge';
import {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import type { Concept10Content } from '@/content/atf-preview';
import {
  formatSortAnnouncement,
  nextSort,
  sortGapRows,
  type Concept10Sort,
} from './concept10-sort';

interface Concept10SortableTableProps {
  table: Concept10Content['after'];
  sampleLabel: string;
}

export function Concept10SortableTable({ table, sampleLabel }: Concept10SortableTableProps) {
  const [sort, setSort] = useState<Concept10Sort | null>(null);
  const rows = useMemo(
    () => sortGapRows(table.rows, sort, table.stateLabels),
    [table.rows, table.stateLabels, sort],
  );
  const activeColumn = sort && table.columns.find(({ key }) => key === sort.key);
  const announcement = sort && activeColumn
    ? formatSortAnnouncement(table.sortAnnouncement, activeColumn.label, table.directionLabels[sort.direction])
    : null;

  return (
    <div className="overflow-hidden rounded-lg border border-re-border bg-re-surface-card">
      <Table className="min-w-[36rem]">
        <TableCaption className="mt-0 border-t border-re-border-subtle px-4 py-3 text-left">
          {table.tableCaption}
        </TableCaption>
        <TableHeader>
          <TableRow className="hover:bg-transparent focus-within:bg-transparent">
            {table.columns.map(({ key, label }) => {
              const direction = sort?.key === key ? sort.direction : undefined;
              const Icon = direction === 'ascending' ? ArrowUp : direction === 'descending' ? ArrowDown : ChevronsUpDown;
              return (
                <TableHead key={key} scope="col" aria-sort={direction} className="h-auto px-1 first:pl-2 last:pr-2">
                  <button
                    type="button"
                    onClick={() => setSort((current) => nextSort(current, key))}
                    className="inline-flex min-h-11 w-full items-center gap-1.5 rounded-md px-2 text-left font-mono text-label uppercase text-re-text-tertiary transition-colors duration-120 hover:text-re-text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-re-focus-ring motion-reduce:transition-none"
                  >
                    {label}
                    <Icon
                      className={direction ? 'h-3.5 w-3.5 shrink-0 text-re-text-primary' : 'h-3.5 w-3.5 shrink-0'}
                      strokeWidth={1.75}
                      aria-hidden="true"
                    />
                  </button>
                </TableHead>
              );
            })}
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => (
            <TableRow key={row.id}>
              <TableCell>
                <span className="block whitespace-nowrap">{row.record}</span>
                <span className="mt-0.5 block font-mono text-label uppercase text-re-text-tertiary">{sampleLabel}</span>
              </TableCell>
              <TableCell className="text-re-text-primary">{row.gap}</TableCell>
              <TableCell>{row.owner}</TableCell>
              <TableCell>
                <StatusBadge state={row.state} label={table.stateLabels[row.state]} className="whitespace-nowrap" />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <p role="status" aria-live="polite" className="sr-only">{announcement}</p>
    </div>
  );
}
