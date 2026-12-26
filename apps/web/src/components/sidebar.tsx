"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Activity,
  BarChart3,
  FolderGit2,
  LayoutDashboard,
  ShieldCheck,
} from "lucide-react";
import { Suspense } from "react";

const NAV_ITEMS = [
  { href: "/", label: "Overview", icon: LayoutDashboard },
  { href: "/repos", label: "Repositories", icon: FolderGit2 },
  { href: "/runs", label: "Runs", icon: Activity },
  { href: "/evals", label: "Benchmarks", icon: BarChart3 },
] as const;

function SidebarNavLinks({ pathname }: { pathname: string | null }) {
  return (
    <nav className="flex flex-1 flex-col gap-1 p-3">
      {NAV_ITEMS.map(({ href, label, icon: Icon }) => {
        const isActive =
          pathname !== null && (href === "/" ? pathname === "/" : pathname.startsWith(href));
        return (
          <Link
            key={href}
            href={href}
            className={`flex items-center gap-2.5 rounded-md px-3 py-2 text-sm transition-colors ${
              isActive
                ? "bg-zinc-800/90 font-medium text-zinc-50"
                : "text-zinc-400 hover:bg-zinc-900 hover:text-zinc-200"
            }`}
          >
            <Icon className="h-4 w-4 shrink-0" />
            <span>{label}</span>
          </Link>
        );
      })}
    </nav>
  );
}

function SidebarNavWithPathname() {
  const pathname = usePathname();
  return <SidebarNavLinks pathname={pathname} />;
}

export function Sidebar() {
  return (
    <aside className="flex w-60 shrink-0 flex-col border-r border-zinc-800 bg-zinc-950/90">
      <div className="flex h-14 items-center gap-2.5 border-b border-zinc-800 px-5">
        <div className="flex h-7 w-7 items-center justify-center rounded-md border border-emerald-500/30 bg-emerald-500/10 text-emerald-400">
          <ShieldCheck className="h-4 w-4" />
        </div>
        <div className="leading-tight">
          <div className="text-sm font-semibold tracking-tight text-zinc-100">RepoMedic</div>
          <div className="text-[11px] text-zinc-500">Issue-to-PR Control</div>
        </div>
      </div>

      <Suspense fallback={<SidebarNavLinks pathname={null} />}>
        <SidebarNavWithPathname />
      </Suspense>

      <div className="border-t border-zinc-800 px-4 py-3 text-[11px] text-zinc-500">
        <div className="flex items-center justify-between">
          <span>Phase</span>
          <span className="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-zinc-300">
            6 / 8
          </span>
        </div>
        <p className="mt-1.5 text-zinc-500">Phase 6 · Observability</p>
      </div>
    </aside>
  );
}
