"use client";

import { useSearchParams } from "next/navigation";
import { ConnectedView } from "./connected";
import { UploadView } from "./view";

/** Picks the evidence source from ?source= (rendered inside <Suspense> because it reads the search params). */
export function NewIncidentView() {
  const params = useSearchParams();
  // v0.16: ?alert=<id> pre-fills the connected form from an inbox alert (only the ID travels in the URL)
  return params.get("source") === "connected" ? <ConnectedView alertId={params.get("alert")} /> : <UploadView />;
}
