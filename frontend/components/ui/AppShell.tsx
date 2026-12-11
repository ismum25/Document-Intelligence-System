"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";
import { Logo } from "@/components/ui/Logo";
import { api, goToLogin, setCsrfToken } from "@/lib/api/client";
import { SessionProvider, useSession } from "@/lib/session";
import styles from "./AppShell.module.css";

const NAV = [
  { href: "/inbox", label: "Inbox" },
  { href: "/documents", label: "Documents" },
  { href: "/search", label: "Search" },
  { href: "/overview", label: "Overview" },
] as const;

async function signOut() {
  await api.POST("/api/v1/auth/logout").catch(() => undefined);
  setCsrfToken(null);
  goToLogin();
}

function Bar() {
  const pathname = usePathname();
  const me = useSession();
  return (
    <header className={styles.bar}>
      <Link href="/inbox" className={styles.brand}>
        <Logo />
      </Link>
      <nav aria-label="Main" className={styles.nav}>
        {NAV.map((item) => (
          <Link
            key={item.href}
            href={item.href}
            className={styles.link}
            aria-current={pathname.startsWith(item.href) ? "page" : undefined}
          >
            {item.label}
          </Link>
        ))}
      </nav>
      <div className={styles.user}>
        <span className={styles.email}>
          {me.email}
          {me.role === "admin" ? <span className={styles.role}>admin</span> : null}
        </span>
        <button type="button" className="button" data-variant="quiet" onClick={signOut}>
          Sign out
        </button>
      </div>
    </header>
  );
}

const loading = (
  <div className={styles.loading} aria-busy="true">
    <div className={`skeleton ${styles.loadingBar}`} />
  </div>
);

export function AppShell({ children }: { children: ReactNode }) {
  return (
    <SessionProvider fallback={loading}>
      <Bar />
      <main className={styles.main}>{children}</main>
    </SessionProvider>
  );
}
