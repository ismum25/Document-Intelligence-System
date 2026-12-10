import { fileURLToPath } from "node:url";
import { expect, type Page } from "@playwright/test";

/** Credentials of a user created for the run (`make create-admin`); never defaults. */
export function credentials(): { email: string; password: string } {
  const email = process.env.E2E_EMAIL;
  const password = process.env.E2E_PASSWORD;
  if (!email || !password) throw new Error("Set E2E_EMAIL and E2E_PASSWORD (see README, e2e)");
  return { email, password };
}

export const FIXTURES = fileURLToPath(new URL("../../../backend/tests/fixtures", import.meta.url));

export async function signIn(page: Page): Promise<void> {
  const { email, password } = credentials();
  await page.goto("/login");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Inbox" })).toBeVisible();
}
