import { expect, test } from "@playwright/test";
import { signIn } from "./helpers";

test("the logo is available before sign-in", async ({ request }) => {
  const response = await request.get("/docintel.svg", { maxRedirects: 0 });
  expect(response.status()).toBe(200);
  expect(response.headers()["content-type"]).toContain("image/svg+xml");
  expect(await response.text()).toContain("<svg");
});

test("pages carry a nonce CSP and the hardening headers", async ({ request }) => {
  const response = await request.get("/login");
  expect(response.status()).toBe(200);
  const headers = response.headers();
  const csp = headers["content-security-policy"] ?? "";
  expect(csp).toMatch(/script-src 'self' 'nonce-[A-Za-z0-9+/=]+' 'strict-dynamic'/);
  expect(csp).toContain("frame-ancestors 'none'");
  expect(csp).toContain("object-src 'none'");
  expect(headers["x-content-type-options"]).toBe("nosniff");
  expect(headers["referrer-policy"]).toBe("strict-origin-when-cross-origin");
  expect(headers["permissions-policy"]).toContain("camera=()");
  expect(headers.server).toBeUndefined();
  expect(headers["x-powered-by"]).toBeUndefined();
  const again = await request.get("/login");
  expect(again.headers()["content-security-policy"]).not.toBe(csp); // a fresh nonce each time
});

test("signed-out visitors are sent to sign in", async ({ page }) => {
  await page.goto("/documents?status=failed");
  await expect(page).toHaveURL(/\/login\?next=%2Fdocuments%3Fstatus%3Dfailed/);
});

test("signing out invalidates the session on the server", async ({ page, context }) => {
  await signIn(page);
  const cookie = (await context.cookies()).find((c) => c.name === "__Host-session");
  expect(cookie?.httpOnly && cookie.secure && cookie.sameSite === "Lax").toBe(true);
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page).toHaveURL(/\/login/);
  const replay = await page.request.get("/api/v1/auth/me", {
    headers: { cookie: `__Host-session=${cookie?.value}` },
  });
  expect(replay.status()).toBe(401);
});
