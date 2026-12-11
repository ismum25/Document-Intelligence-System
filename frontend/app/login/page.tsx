import type { Metadata } from "next";
import { Suspense } from "react";
import { Logo } from "@/components/ui/Logo";
import styles from "./login.module.css";
import { LoginForm } from "./login-form";
import { Specimen } from "./specimen";

export const metadata: Metadata = { title: "Sign in" };

export default function LoginPage() {
  return (
    <main className={styles.page}>
      <div className={styles.column}>
        <p className={styles.brand}>
          <Logo />
        </p>
        <h1 className={styles.title}>Sign in to review invoices</h1>
        <Suspense>
          <LoginForm />
        </Suspense>
        <p className={styles.note}>
          Accounts are created by an administrator. Ask yours if you don't have one.
        </p>
      </div>
      <div className={styles.aside}>
        <Specimen />
      </div>
    </main>
  );
}
