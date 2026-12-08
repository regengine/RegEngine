import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import HomePage from "@/app/page";
import { capabilities } from "@/lib/capabilities";
import { concept10 } from "@/content/atf-preview";

describe("HomePage", () => {
  it("leads with the Concept 10 headline as the only h1 and keeps the disclaimer", () => {
    render(<HomePage />);

    expect(screen.getByRole("heading", { name: concept10.headline, level: 1 })).toBeInTheDocument();
    expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
    const disclaimer = screen.getByText(/does not imply FDA endorsement or certification/i).textContent ?? "";
    for (const clause of [
      "not a readiness score",
      "does not claim that any workspace meets the 24-hour request",
      "not a recall clock product",
      "shows no live customer metrics",
      "not legal advice",
    ]) {
      expect(disclaimer).toContain(clause);
    }
    expect(disclaimer).toMatch(/Live today: CSV upload\./);
    expect(disclaimer).toMatch(/In preview: EPCIS 2\.0 intake and export\./);
  });

  it("sends the primary call to action to the free tool and renders the verify CTA in both hero and tools section", () => {
    render(<HomePage />);

    // The hero has the two CTAs from concept10
    const ctaGroup = screen.getByRole("group", { name: concept10.ctaGroupLabel });
    expect(within(ctaGroup).getByRole("link", { name: concept10.primaryCta.label })).toHaveAttribute("href", concept10.primaryCta.href);
    expect(within(ctaGroup).getByRole("link", { name: concept10.verifyCta.label })).toHaveAttribute("href", concept10.verifyCta.href);

    // identical destinations carry identical accessible names (hero and free tools)
    const checklistLinks = screen.getAllByRole("link", { name: /^see the fields your records need/i });
    expect(checklistLinks).toHaveLength(2);
    for (const link of checklistLinks) expect(link).toHaveAttribute("href", "/tools/kde-checker");
    const verifyLinks = screen.getAllByRole("link", { name: /^verify an evidence bundle/i });
    expect(verifyLinks).toHaveLength(2);
    for (const link of verifyLinks) expect(link).toHaveAttribute("href", "/verify");
    expect(screen.getByRole("link", { name: /email the founder/i })).toHaveAttribute("href", "mailto:christopher@regengine.co");
    expect(screen.queryByRole("link", { name: /demo workspace/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /check a supplier file/i })).not.toBeInTheDocument();
  });

  it("renders the Concept 10 hero with before and after split screen", () => {
    render(<HomePage />);

    expect(screen.getByRole("region", { name: concept10.before.ariaLabel })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: concept10.after.ariaLabel })).toBeInTheDocument();
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByText(concept10.subhead)).toBeInTheDocument();
  });

  it("lists ingest paths from the capabilities registry, each under its own status", () => {
    const { container } = render(<HomePage />);

    expect(capabilities.live.length).toBeGreaterThan(0);
    expect(capabilities.preview.length).toBeGreaterThan(0);

    const liveList = screen.getByRole("heading", { name: "Live", level: 3 }).nextElementSibling as HTMLElement;
    const previewList = screen.getByRole("heading", { name: "Preview", level: 3 }).nextElementSibling as HTMLElement;
    for (const name of capabilities.live) {
      expect(within(liveList).getByText(name)).toBeInTheDocument();
      expect(within(previewList).queryByText(name)).not.toBeInTheDocument();
    }
    for (const name of capabilities.preview) {
      expect(within(previewList).getByText(name)).toBeInTheDocument();
      expect(within(liveList).queryByText(name)).not.toBeInTheDocument();
    }
    // every preview row carries a Preview badge; live rows carry none
    expect(within(previewList).getAllByText("Preview")).toHaveLength(capabilities.preview.length);
    expect(within(liveList).queryByText("Preview")).not.toBeInTheDocument();

    const text = container.textContent ?? "";
    expect(text).not.toMatch(/\bEDI\b|\bSFTP\b/);
    expect(screen.queryByText("No data yet")).not.toBeInTheDocument();
  });

  it("does not say pre-revenue and contains no retired invented data", () => {
    const { container } = render(<HomePage />);
    const text = container.textContent ?? "";

    expect(text).not.toMatch(/pre-revenue/i);
    expect(text).not.toContain("RE-DEMO-PKG");
    expect(text).not.toMatch(/FreshPack Central|Valley Farms|Cold Dock 7/);
    expect(text).not.toMatch(/sandbox/i);
  });

  it("renders the Concept 10 hero above the fold with sortable table", () => {
    render(<HomePage />);

    expect(screen.getByRole("heading", { level: 1, name: concept10.headline })).toBeInTheDocument();
    expect(screen.getByText(concept10.subhead)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: concept10.before.ariaLabel })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: concept10.after.ariaLabel })).toBeInTheDocument();

    const table = screen.getByRole("table");
    expect(table).toBeInTheDocument();
    expect(within(table).getAllByRole("columnheader")).toHaveLength(concept10.after.columns.length);
    expect(within(table).getAllByRole("row").length).toBeGreaterThan(concept10.after.rows.length);
  });
});
