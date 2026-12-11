import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SPECIMEN, Specimen } from "@/app/login/specimen";
import { buildTape, ReconciliationTape } from "@/components/review/ReconciliationTape";

const cents = (value: string | null) => Math.round(Number(value) * 100);

describe("sign-in specimen", () => {
  it("is an invoice whose sums really add up", () => {
    const lines = SPECIMEN.line_items.reduce((sum, line) => sum + cents(line.amount), 0);
    expect(lines).toBe(cents(SPECIMEN.subtotal));
    expect(cents(SPECIMEN.subtotal) + cents(SPECIMEN.tax)).toBe(cents(SPECIMEN.total));
    expect(buildTape(SPECIMEN).some((r) => r.kind === "entry" && r.mark === "cross")).toBe(false);
  });

  it("lights up where a tape line is printed while it is pointed at", () => {
    vi.stubGlobal("matchMedia", () => ({ matches: true })); // reduced motion: final state at once
    const { container } = render(<Specimen />);
    fireEvent.pointerEnter(screen.getByRole("button", { name: /Tax/ }));
    const lit = [...container.querySelectorAll("[data-active]")].map((el) => el.textContent);
    expect(lit).toEqual(["116.24"]);
  });
});

describe("ReconciliationTape preview", () => {
  it("reports the hovered row and clears it on leave", () => {
    const onPreview = vi.fn();
    render(
      <ReconciliationTape
        invoice={SPECIMEN}
        selected={null}
        onSelect={() => {}}
        onPreview={onPreview}
      />,
    );
    const total = screen.getByRole("button", { name: /Printed total/ });
    fireEvent.pointerEnter(total);
    fireEvent.pointerLeave(total);
    expect(onPreview.mock.calls).toEqual([["total"], [null]]);
  });
});
