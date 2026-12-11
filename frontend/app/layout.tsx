import type { Metadata } from "next";
import localFont from "next/font/local";
import { connection } from "next/server";
import type { ReactNode } from "react";
import "./globals.css";
import { Providers } from "./providers";

// Self-hosted (no runtime calls to a font CDN): Public Sans, variable weight, SIL OFL.
const publicSans = localFont({
  src: "./fonts/PublicSans-Variable.woff2",
  weight: "100 900",
  variable: "--font-public-sans",
  display: "swap",
});

export const metadata: Metadata = {
  title: { default: "DocIntel", template: "%s | DocIntel" },
  description: "Invoice extraction, checking and review",
  icons: { icon: { url: "/docintel.svg", type: "image/svg+xml" } },
};

export default async function RootLayout({ children }: { children: ReactNode }) {
  await connection(); // render per request: every response carries a fresh CSP nonce
  return (
    <html lang="en" className={publicSans.variable}>
      <body>
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
