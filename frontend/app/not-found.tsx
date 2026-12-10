import Link from "next/link";

export default function NotFound() {
  return (
    <main
      style={{ padding: "var(--space-7) var(--space-6)", display: "grid", gap: "var(--space-3)" }}
    >
      <h1>This page doesn't exist</h1>
      <p>
        Check the address, or go to the <Link href="/documents">documents list</Link>.
      </p>
    </main>
  );
}
