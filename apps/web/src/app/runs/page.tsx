import { Loader2 } from "lucide-react";
import { Suspense } from "react";

import { RunsView } from "@/components/runs-view";

function RunsLoadingFallback() {
  return (
    <div className="mx-auto max-w-6xl space-y-6">
      <div className="space-y-1.5">
        <h1 className="text-2xl font-semibold tracking-tight text-zinc-50">Runs</h1>
        <p className="text-sm text-zinc-400">Loading run queue...</p>
      </div>
      <div className="flex items-center gap-2 rounded-xl border border-zinc-800 bg-zinc-900/40 p-8 text-sm text-zinc-400">
        <Loader2 className="h-4 w-4 animate-spin" />
        Initializing filters...
      </div>
    </div>
  );
}

export default function RunsPage() {
  return (
    <Suspense fallback={<RunsLoadingFallback />}>
      <RunsView />
    </Suspense>
  );
}
