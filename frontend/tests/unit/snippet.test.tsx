import { render } from "@testing-library/react";
import { expect, it } from "vitest";
import { Snippet } from "@/lib/snippet";

it("marks highlights and keeps document text as text", () => {
  const hostile = "pay <script>alert(1)</script> \u0002Acme\u0003 <img src=x onerror=alert(2)> now";
  const { container } = render(
    <p>
      <Snippet text={hostile} />
    </p>,
  );
  expect(container.querySelectorAll("script, img")).toHaveLength(0);
  expect(container.querySelector("mark")?.textContent).toBe("Acme");
  expect(container.textContent).toContain("<script>alert(1)</script>");
});

it("drops unbalanced markers", () => {
  const { container } = render(
    <p>
      <Snippet text={"a \u0003b \u0002c"} />
    </p>,
  );
  expect(container.textContent).toBe("a b c");
  expect(container.querySelector("mark")).toBeNull();
});
