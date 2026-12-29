import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";
import { AuthStatus } from "@/components/AuthStatus";
import "./globals.css";

export const metadata: Metadata = {
  title: "Starter App",
  description: "Minimal Next.js frontend for the infra2-sdk starter template.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <main>
          <header>
            <Link href="/">
              <strong>Starter App</strong>
            </Link>
            <AuthStatus />
          </header>
          {children}
        </main>
      </body>
    </html>
  );
}
