import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import DemoWorkspacePage from '@/app/demo/page';
import { metadata } from '@/app/demo/layout';
import { CSV_HEADER, scenarios } from '@/lib/demo-workspace/model';

vi.mock('@/lib/conversion-events', () => ({
  trackScenarioTab: vi.fn(),
  trackRowClick: vi.fn(),
  trackSendCorrectionLink: vi.fn(),
  trackResetDemo: vi.fn(),
  trackToggleRows: vi.fn(),
  trackBookCallClick: vi.fn(),
}));

const all = scenarios();

function nav() {
  return within(screen.getByRole('navigation', { name: /demo workspace/i }));
}

describe('/demo public workspace', () => {
  beforeEach(() => {
    window.history.replaceState({}, '', '/demo');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('declares its own metadata and open graph card', () => {
    expect(metadata.title).toMatch(/demo workspace/i);
    expect(metadata.alternates?.canonical).toBe('/demo');
    const og = metadata.openGraph as { url?: string; images?: unknown[] };
    expect(og.url).toBe('https://regengine.co/demo');
    expect(og.images).toHaveLength(1);
  });

  it('opens on the overview with every chain needing one fix', () => {
    render(<DemoWorkspacePage />);
    expect(screen.getByRole('heading', { level: 1, name: 'Overview' })).toBeInTheDocument();
    expect(screen.getByText('Open fixes').nextElementSibling).toHaveTextContent('5');
    expect(nav().getByRole('button', { name: /fix queue/i })).toHaveTextContent('5');
    expect(screen.getAllByText('Needs correction')).toHaveLength(all.length);
    expect(screen.getByText(/demo workspace\./i)).toBeInTheDocument();
    expect(screen.getByText('Live: CSV upload')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /book a 30-min call/i })).toHaveAttribute('href', '/contact');
  });

  it('switches views from the sidebar and mirrors the view to the location hash', () => {
    render(<DemoWorkspacePage />);
    fireEvent.click(nav().getByRole('button', { name: /ledger/i }));
    expect(screen.getByRole('heading', { level: 1, name: 'Evidence ledger' })).toBeInTheDocument();
    expect(window.location.hash).toBe('#ledger');
    const total = all.reduce((sum, s) => sum + s.chain.length, 0);
    expect(screen.getByText(`${total - all.length} entries · hash-chained`)).toBeInTheDocument();
  });

  it('keeps the current view when the skip link changes the hash', () => {
    render(<DemoWorkspacePage />);
    fireEvent.click(nav().getByRole('button', { name: /ledger/i }));
    expect(screen.getByRole('heading', { level: 1, name: 'Evidence ledger' })).toBeInTheDocument();

    // The root layout's skip link targets #main-content, which is not a view id.
    window.history.replaceState(null, '', '#main-content');
    fireEvent(window, new Event('hashchange'));
    expect(screen.getByRole('heading', { level: 1, name: 'Evidence ledger' })).toBeInTheDocument();

    window.history.replaceState(null, '', '#export');
    fireEvent(window, new Event('hashchange'));
    expect(screen.getByRole('heading', { level: 1, name: 'Export packages' })).toBeInTheDocument();
  });

  it('jumps from an attention row to the import view with that record selected', () => {
    render(<DemoWorkspacePage />);
    const rows = screen.getAllByRole('row').filter((row) => within(row).queryByText('Needs correction'));
    fireEvent.click(within(rows[1]).getByRole('button'));
    expect(screen.getByRole('heading', { level: 1, name: /import/i })).toBeInTheDocument();
    expect(screen.getAllByRole('tab')[1]).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('button', { name: /send correction link to supplier/i })).toBeInTheDocument();
  });

  it('decrements the fix count and clears the attention row once a correction link is sent', () => {
    render(<DemoWorkspacePage />);
    fireEvent.click(nav().getByRole('button', { name: /fix queue/i }));
    const sendButtons = screen.getAllByRole('button', { name: /^send correction link$/i });
    expect(sendButtons).toHaveLength(all.length);
    fireEvent.click(sendButtons[0]);
    expect(screen.getByText('✓ Committed')).toBeInTheDocument();
    expect(nav().getByRole('button', { name: /fix queue/i })).toHaveTextContent('4');

    fireEvent.click(nav().getByRole('button', { name: /overview/i }));
    expect(screen.getAllByText('Needs correction')).toHaveLength(all.length - 1);
    expect(screen.getByText('Open fixes').nextElementSibling).toHaveTextContent('4');

    fireEvent.click(screen.getByRole('button', { name: /reset demo/i }));
    expect(screen.getAllByText('Needs correction')).toHaveLength(all.length);
  });

  it('shows the all-clear state when every chain is fixed', () => {
    render(<DemoWorkspacePage />);
    fireEvent.click(nav().getByRole('button', { name: /fix queue/i }));
    for (const button of screen.getAllByRole('button', { name: /^send correction link$/i })) fireEvent.click(button);
    fireEvent.click(nav().getByRole('button', { name: /overview/i }));
    expect(screen.getByText(/nothing needs attention/i)).toBeInTheDocument();
    expect(nav().getByRole('button', { name: /fix queue/i })).not.toHaveTextContent(/\d/);
  });

  it('hands the visitor a CSV from the export view', async () => {
    const createObjectURL = vi.fn((_blob: Blob) => 'blob:demo');
    const revokeObjectURL = vi.fn();
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL, revokeObjectURL }));
    const downloads: string[] = [];
    const attachedAtClick: boolean[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloads.push(this.download);
      attachedAtClick.push(this.isConnected);
    });

    render(<DemoWorkspacePage />);
    fireEvent.click(screen.getByRole('button', { name: /export packages/i }));
    expect(screen.getByRole('heading', { level: 1, name: 'Export packages' })).toBeInTheDocument();
    expect(screen.getAllByText(`${all[0].chain.length - 1} OF ${all[0].chain.length} READY`).length).toBeGreaterThan(0);

    fireEvent.click(screen.getAllByRole('button', { name: /download csv/i })[0]);
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    const blob = createObjectURL.mock.calls[0][0];
    expect(blob.type).toBe('text/csv');
    expect(downloads).toEqual([`fda_sortable_${all[0].id}.csv`]);
    // The anchor is in the document while it is clicked and removed afterwards.
    expect(attachedAtClick).toEqual([true]);
    expect(document.querySelectorAll('a[download]')).toHaveLength(0);
    const text = await blob.text();
    expect(text.split('\n')[0]).toBe(CSV_HEADER);
    expect(text.split('\n')).toHaveLength(all[0].chain.length + 1);
    click.mockRestore();
  });
});
