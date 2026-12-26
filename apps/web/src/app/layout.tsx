import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import type { ReactNode } from "react";

import { Providers } from "@/components/providers";
import { Sidebar } from "@/components/sidebar";

import "./globals.css";

const geistSans = Geist({
  variable: "--font-geist-sans",
  subsets: ["latin"],
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

export const metadata: Metadata = {
  title: "RepoMedic — Issue-to-PR Observability",
  description:
    "Thin Next.js 16 dashboard for the RepoMedic autonomous Python Issue-to-PR engine.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html
      lang="en"
      className={`${geistSans.variable} ${geistMono.variable} dark h-full antialiased`}
    >
      <body className="flex min-h-full bg-zinc-950 font-sans text-zinc-100">
        <Providers>
          <Sidebar />
          <main className="flex-1 overflow-y-auto px-8 py-8">{children}</main>
        </Providers>
      </body>
    </html>
  );
}
