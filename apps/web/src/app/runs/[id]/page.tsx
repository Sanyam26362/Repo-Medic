import { Loader2 } from "lucide-react";
import { Suspense } from "react";

import { RunDetailView } from "@/components/run-detail-view";

function RunDetailFallback() {
  return (
    <div className="mx-auto max-w-6xl space-y-4">
      <div className="flex items-center gap-2 rounded-xl border border-zinc-800 bg-zinc-900/40 p-8 text-sm text-zinc-400">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading run trace...
      </div>
    </div>
  );
}

export default function RunDetailPage() {
  return (
    <Suspense fallback={<RunDetailFallback />}>
      <RunDetailView />
    </Suspense>
  );
}
