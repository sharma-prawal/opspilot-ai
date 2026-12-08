// v0.16 alert inbox: pure presentation helpers (unit-tested in lib/alerts.test.ts).
import type { Tone } from "./format";
import type { AlertRecord, AlertState } from "./types";

export const ALERT_STATE: Record<AlertState, { label: string; tone: Tone; hint: string }> = {
  inbox: { label: "In inbox", tone: "warn", hint: "Stored only. Open an incident from it when you want an analysis." },
  unmapped: {
    label: "Unmapped",
    tone: "neutral",
    hint: "Its labels name no service in ALERT_SOURCES_FILE, so nothing runs automatically. You choose the service.",
  },
  pending: { label: "Snapshot queued", tone: "info", hint: "A read-only snapshot is collected shortly." },
  processing: { label: "Collecting snapshot", tone: "info", hint: "Querying the configured connectors (read-only)." },
  incident: { label: "Incident opened", tone: "success", hint: "Linked to an incident with stored evidence." },
  investigating: { label: "Investigating", tone: "info", hint: "A read-only investigation was started." },
  waiting: {
    label: "Waiting for a slot",
    tone: "warn",
    hint: "The incident exists; the investigation starts when the queue has room.",
  },
  failed: { label: "Snapshot failed", tone: "danger", hint: "No incident was opened. The reason is shown." },
  dismissed: { label: "Dismissed", tone: "neutral", hint: "Dismissed by an operator." },
};

/** States in which the intake is still working on the alert: a person must not open a second incident. */
const AUTOMATIC: AlertState[] = ["pending", "processing", "waiting"];

/** Whether a person can open an incident from this alert (the API enforces the same rule). */
export function canOpen(a: AlertRecord): boolean {
  return !AUTOMATIC.includes(a.state) && !a.incident_id;
}

/** The connected-incident form for this alert. Only the alert's ID goes in the URL, never its text. */
export function openHref(a: Pick<AlertRecord, "id">): string {
  return `/incidents/new?source=connected&alert=${encodeURIComponent(a.id)}`;
}

/** A UTC datetime-local value (YYYY-MM-DDTHH:MM) for an ISO time, or "" if it is not one. */
export function localMinute(iso: string | null | undefined): string {
  if (!iso) return "";
  const t = Date.parse(iso);
  return Number.isNaN(t) ? "" : new Date(t).toISOString().slice(0, 16);
}

/** UTC minute values for the default snapshot window around the alert: 3 h before, 30 min after, never in the future. */
export function alertWindow(startsAt: string, now = Date.now()): { time: string; start: string; end: string } {
  const t = Date.parse(startsAt);
  if (Number.isNaN(t)) return { time: "", start: "", end: "" };
  const end = Math.min(t + 30 * 60_000, now);
  return {
    time: localMinute(startsAt),
    start: localMinute(new Date(t - 180 * 60_000).toISOString()),
    end: localMinute(new Date(end).toISOString()),
  };
}

export interface AlertPrefill {
  title: string; description: string; service: string; severity: string; time: string; start: string; end: string;
}

/** What the connected form starts with for an alert. The alert text is reported by Alertmanager, never verified. */
export function alertPrefill(a: AlertRecord, now = Date.now()): AlertPrefill {
  const summary = (a.annotations.summary ?? "").trim();
  const detail = (a.annotations.description ?? "").trim();
  const title = (summary ? `${a.alertname}: ${summary}` : a.alertname).slice(0, 300);
  const labels = Object.entries(a.labels).sort(([x], [y]) => x.localeCompare(y)).map(([k, v]) => `${k}=${v}`).join(", ");
  const description = [
    `Opened from an Alertmanager alert (fingerprint ${a.fingerprint}, fired ${a.starts_at}). The alert text below was reported by Alertmanager and is not verified.`,
    summary && `Summary: ${summary}`,
    detail && `Description: ${detail}`,
    labels && `Labels: ${labels.slice(0, 1200)}`,
  ].filter(Boolean).join("\n").slice(0, 4000);
  return {
    title: title.length >= 3 ? title : `Alert ${title}`,
    description,
    service: a.service ?? "",
    severity: a.severity,
    ...alertWindow(a.starts_at, now),
  };
}
