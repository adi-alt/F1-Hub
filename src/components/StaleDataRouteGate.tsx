"use client";

import type { ReactNode } from "react";
import { usePathname } from "next/navigation";

const LIVE_DATA_PREFIXES = ["/season", "/race", "/communities", "/models"];

export function isLiveDataPathname(pathname: string | null): boolean {
  if (!pathname) return false;
  if (pathname === "/") return true;
  return LIVE_DATA_PREFIXES.some((prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`));
}

/** Keeps RootLayout static-friendly (no server headers() read) while scoping the stale-data notice
 * strictly to pages that render live-season pipeline output rather than historical archive or account views. */
export function StaleDataRouteGate({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  if (!isLiveDataPathname(pathname)) return null;
  return <>{children}</>;
}
