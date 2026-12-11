import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { FieldEditor } from "@/components/review/FieldEditor";
import { FieldList, fieldState } from "@/components/review/FieldList";
import { buildTape, ReconciliationTape } from "@/components/review/ReconciliationTape";
import { invoice } from "./fixtures";

describe("ReconciliationTape", () => {
  it("ticks what adds up and shows the exact difference in red", () => {
    render(<ReconciliationTape invoice={invoice()} selected={null} onSelect={() => {}} />);
    expect(screen.getByRole("button", { name: /Printed minus computed/ })).toHaveTextContent(
      "+20.00",
    );
    expect(screen.getByRole("button", { name: /Printed minus computed/ })).toHaveAttribute(
      "data-tone",
      "error",
    );
    expect(screen.getByTitle("Doesn't add up")).toBeInTheDocument();
    expect(screen.getByTitle("Adds up")).toBeInTheDocument(); // lines = subtotal
    expect(screen.getByText(/doesn't add up/)).toBeInTheDocument();
  });

  it("has no difference row when the invoice reconciles", () => {
    const clean = invoice({
      total: "240.0000",
      tape: { ...invoice().tape, total: "240.0000", total_difference: "0.0000" },
    });
    const rows = buildTape(clean);
    expect(rows.some((r) => r.kind === "entry" && r.key === "diff")).toBe(false);
    render(<ReconciliationTape invoice={clean} selected={null} onSelect={() => {}} />);
    expect(screen.queryByTitle("Doesn't add up")).toBeNull();
  });

  it("shows receipt lines priced with tax as matching the total, not as a mismatch", () => {
    const receipt = invoice({
      subtotal: "103.2500",
      tax: "23.7500",
      total: "127.0000",
      tape: {
        ...invoice().tape,
        lines_total: "127.0000",
        subtotal: "103.2500",
        tax: "23.7500",
        computed_total: "127.0000",
        total: "127.0000",
        lines_vs_subtotal: "23.7500",
        lines_include_tax: true,
        total_difference: "0.0000",
      },
    });
    const rows = buildTape(receipt);
    expect(rows.some((r) => r.kind === "entry" && r.key === "lines-diff")).toBe(false);
    render(<ReconciliationTape invoice={receipt} selected={null} onSelect={() => {}} />);
    expect(screen.getByText("Lines incl. tax = total")).toBeInTheDocument();
    expect(screen.queryByTitle("Doesn't add up")).toBeNull();
    expect(screen.getByText(/adds up/)).toBeInTheDocument();
  });

  it("selects a row's field on click", async () => {
    const onSelect = vi.fn();
    render(<ReconciliationTape invoice={invoice()} selected={null} onSelect={onSelect} />);
    await userEvent.click(screen.getByRole("button", { name: /Printed total/ }));
    expect(onSelect).toHaveBeenCalledWith("total");
  });
});

describe("FieldEditor", () => {
  it("refuses a value the API would reject and saves a valid one", async () => {
    const onSave = vi.fn();
    render(
      <FieldEditor label="Total" kind="amount" initial="260" onSave={onSave} onCancel={() => {}} />,
    );
    const input = screen.getByRole("textbox", { name: "Total" });
    await userEvent.clear(input);
    await userEvent.type(input, "1,240.00{Enter}");
    expect(onSave).not.toHaveBeenCalled();
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("alert")).toHaveTextContent("1234.56");
    await userEvent.clear(input);
    await userEvent.type(input, "240.00{Enter}");
    expect(onSave).toHaveBeenCalledWith("240.00");
  });

  it("cancels on Escape and clears with an empty value", async () => {
    const onSave = vi.fn();
    const onCancel = vi.fn();
    render(
      <FieldEditor label="Tax" kind="amount" initial="40" onSave={onSave} onCancel={onCancel} />,
    );
    const input = screen.getByRole("textbox", { name: "Tax" });
    fireEvent.keyDown(input, { key: "Escape" });
    expect(onCancel).toHaveBeenCalled();
    await userEvent.clear(input);
    await userEvent.type(input, "{Enter}");
    expect(onSave).toHaveBeenCalledWith(null);
  });
});

describe("FieldList", () => {
  it("marks errors, evidence and missing values", () => {
    const inv = invoice({ customer_name: null });
    expect(fieldState(inv, "total")).toBe("error");
    expect(fieldState(inv, "subtotal")).toBe("ok");
    expect(fieldState(inv, "customer_name")).toBe("empty");
    render(
      <FieldList
        invoice={inv}
        selected={null}
        editing={null}
        onSelect={() => {}}
        onEdit={() => {}}
        onSave={() => {}}
      />,
    );
    expect(screen.getByText("“TOTAL USD 260.00”, page 1")).toBeInTheDocument();
    expect(screen.getByText("Not printed")).toBeInTheDocument();
  });
});
