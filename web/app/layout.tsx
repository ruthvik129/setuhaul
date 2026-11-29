import type { Metadata } from "next";
import { Barlow, Barlow_Condensed, Cousine, Noto_Sans_Devanagari } from "next/font/google";
import "./globals.css";

const barlow = Barlow({ subsets: ["latin"], weight: ["400", "500", "600"], variable: "--font-ui" });
const condensed = Barlow_Condensed({ subsets: ["latin"], weight: ["500", "600", "700"], variable: "--font-chart" });
const cousine = Cousine({ subsets: ["latin"], weight: ["400", "700"], variable: "--font-data" });
const deva = Noto_Sans_Devanagari({ subsets: ["devanagari"], weight: ["400", "500", "600"], variable: "--font-deva" });

export const metadata: Metadata = {
  title: "SetuHaul Dock Desk",
  description: "Delay reporting for drivers and dock decisions for coordinators.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className={`${barlow.variable} ${condensed.variable} ${cousine.variable} ${deva.variable}`}>
      <body>{children}</body>
    </html>
  );
}
