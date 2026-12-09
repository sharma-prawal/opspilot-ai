"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { Badge, Button, Card, Empty, ErrorNote, KV, PageHeader, SeverityBadge } from "@/components/ui";
import { api, getSession } from "@/lib/api";
import { hasRole } from "@/lib/roles";
import { ALERT_STATE, canOpen, openHref } from "@/lib/alerts";
import { utcTime } from "@/lib/format";
import type { AlertIntakeStatus, AlertRecord, AlertState } from "@/lib/types";

const FILTERS: { key: "all" | AlertState; label: string }[] = [
  { key: "all", label: "All" },
  { key: "inbox", label: "Inbox" },
  { key: "unmapped", label: "Unmapped" },
  { key: "incident", label: "Incident" },
  { key: "investigating", label: "Investigating" },
  { key: "failed", label: "Failed" },
  { key: "dismissed", label: "Dismissed" },
];

const MODE_LABEL: Record<AlertIntakeStatus["mode"], string> = {
  inbox: "Inbox only — alerts are stored; a person opens incidents",
  snapshot: "Snapshot — a read-only snapshot and incident for each mapped firing alert",
  investigate: "Investigate — snapshot, incident and a read-only investigation",
};

function IntakeStatus({ status }: { status: AlertIntakeStatus }) {
  const snap = status.routing.snapshot;
  if (!status.enabled) {
    return (
      <Card title="Alert intake is off">
        <p className="max-w-prose text-xs leading-relaxed text-muted">
          Set <code className="font-mono">ALERTS_ENABLED=true</code> and a separate{" "}
          <code className="font-mono">ALERTMANAGER_WEBHOOK_TOKEN</code> (at least 32 characters) in the API&apos;s
          environment, point an Alertmanager webhook receiver at{" "}
          <code className="font-mono">{status.webhook_path}</code>, and restart the API. See{" "}
          <Link className="underline" href="/guide">the Guide</Link> (section 13) and docs/integrations/ALERTS.md.
        </p>
      </Card>
    );
  }
  return (
    <Card title="Alert intake" actions={<Badge tone={status.problems.length ? "warn" : "success"}>{status.problems.length ? "Needs attention" : "Receiving"}</Badge>}>
      <div className="grid gap-5 lg:grid-cols-2">
        <KV
          dense
          items={[
            ["Mode", MODE_LABEL[status.mode]],
            ["Webhook", <code key="w">POST {status.webhook_path}</code>],
            ["Webhook token", status.token_configured ? "configured (never shown)" : "missing — every request is refused"],
            ["Oldest accepted", `${status.max_age_hours} h`],
            ["Rate limit", `${status.rate_limit_per_minute} notifications / min`],
          ]}
        />
        <KV
          dense
          items={[
            ["Routing file", status.routing.file ?? "none — every alert is unmapped"],
            ["Service label", status.routing.service_label ?? "—"],
            ["Services", status.routing.services.length ? status.routing.services.join(", ") : "—"],
            ["Rules", String(status.routing.rules)],
            ["Merge window", status.routing.merge_minutes ? `${status.routing.merge_minutes} min` : "off"],
            [
              "Snapshot",
              snap ? (
                <span key="s">
                  {snap.before_minutes} min before to {snap.after_minutes} min after ·{" "}
                  {snap.sources.map((s) => (
                    <Badge key={s.connector} tone={s.configured ? "info" : "neutral"} className="mr-1">
                      {s.connector}{s.configured ? "" : " (not configured)"}
                    </Badge>
                  ))}
                </span>
              ) : (
                "none"
              ),
            ],
          ]}
        />
      </div>
      {status.problems.length > 0 && (
        <ul className="mt-4 space-y-1 text-xs text-warn" aria-label="Intake problems">
          {status.problems.map((p) => <li key={p}>{p}</li>)}
        </ul>
      )}
    </Card>
  );
}

function AlertRow({ a, operator }: { a: AlertRecord; operator: boolean }) {
  const qc = useQueryClient();
  const dismiss = useMutation({
    mutationFn: () => api.dismissAlert(a.id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["alerts"] }),
  });
  const state = ALERT_STATE[a.state];
  const summary = a.annotations.summary || a.annotations.description || "";
  return (
    <tr>
      <td>
        <strong className="block text-text">{a.alertname}</strong>
        {summary && <small className="block max-w-md text-muted">{summary}</small>}
        <small className="block font-mono text-[10px] text-muted">fingerprint {a.fingerprint}</small>
      </td>
      <td>{a.service ?? <span className="text-muted">unmapped</span>}</td>
      <td>
        <SeverityBadge severity={a.severity} />
        {a.severity_label && <small className="ml-1 text-muted">{a.severity_label}</small>}
      </td>
      <td>
        <time dateTime={a.starts_at}>{utcTime(a.starts_at)}</time>
        <small className="block text-muted">
          {a.status === "resolved"
            ? `resolved ${utcTime(a.resolved_at)} (reported, not verified)`
            : "firing"}
          {a.notifications > 1 ? ` · ${a.notifications} notifications` : ""}
        </small>
      </td>
      <td>
        <span title={state.hint}><Badge tone={state.tone}>{state.label}</Badge></span>
        {a.problem && <small className="block max-w-xs text-danger">{a.problem}</small>}
      </td>
      <td>
        <div className="flex flex-wrap items-center gap-1.5">
          {a.incident_id && (
            <Link className="text-link text-xs" href={`/incidents/${a.incident_id}`}>Incident</Link>
          )}
          {a.investigation_id && (
            <Link className="text-link text-xs" href={`/investigations/${a.investigation_id}`}>Investigation</Link>
          )}
          {operator && canOpen(a) && (
            <Link
              href={openHref(a)}
              aria-label={`Investigate ${a.alertname}`}
              className="inline-flex h-7 items-center rounded-[3px] border border-accent-hover bg-accent px-2.5 text-xs font-semibold text-white"
            >
              Investigate
            </Link>
          )}
          {operator && a.state !== "dismissed" && a.state !== "processing" && (
            <Button size="sm" variant="ghost" disabled={dismiss.isPending} onClick={() => dismiss.mutate()}
              aria-label={`Dismiss ${a.alertname}`}>
              Dismiss
            </Button>
          )}
        </div>
        <ErrorNote error={dismiss.error} />
      </td>
    </tr>
  );
}

export function AlertsView() {
  const [filter, setFilter] = useState<(typeof FILTERS)[number]["key"]>("all");
  const session = useQuery({ queryKey: ["session"], queryFn: () => getSession(), staleTime: 60_000 });
  const operator = hasRole(session.data, "operator");
  const status = useQuery({ queryKey: ["alerts", "status"], queryFn: api.alertStatus, refetchInterval: 15_000 });
  const alerts = useQuery({
    queryKey: ["alerts", filter],
    queryFn: () => api.alerts(filter === "all" ? { limit: 200 } : { state: filter, limit: 200 }),
    refetchInterval: 5000,
  });
  const rows = alerts.data ?? [];

  return (
    <div className="space-y-6">
      <PageHeader
        title="Alerts"
        badge={<Badge tone="cyan">Alertmanager</Badge>}
        subtitle={
          <span>
            Alerts received from Prometheus Alertmanager. An alert is a starting point, not evidence: its text is stored as
            reported and never verified. Each investigation runs on a read-only telemetry snapshot, and a
            &ldquo;resolved&rdquo; notification is recorded but never treated as verified recovery.
          </span>
        }
        actions={
          <div role="group" aria-label="Filter alerts" className="flex flex-wrap items-center gap-1 rounded-lg border border-border bg-panel p-1">
            {FILTERS.map((f) => (
              <button
                key={f.key}
                aria-pressed={filter === f.key}
                onClick={() => setFilter(f.key)}
                className={`rounded-md px-2.5 py-1 text-xs font-semibold transition-all cursor-pointer ${
                  filter === f.key ? "bg-accent text-white shadow-xs" : "text-muted hover:text-text"
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>
        }
      />
      <ErrorNote error={status.error ?? alerts.error} />
      {status.data && <IntakeStatus status={status.data} />}
      <Card title="Received alerts">
        {alerts.isLoading ? (
          <Empty>Loading alerts…</Empty>
        ) : rows.length ? (
          <div className="overflow-x-auto" tabIndex={0} aria-label="Scrollable alert list">
            <table className="incident-roster">
              <thead>
                <tr>
                  <th scope="col">Alert</th>
                  <th scope="col">Service</th>
                  <th scope="col">Severity</th>
                  <th scope="col">Fired (UTC)</th>
                  <th scope="col">Intake</th>
                  <th scope="col">Actions</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((a) => <AlertRow key={a.id} a={a} operator={operator} />)}
              </tbody>
            </table>
          </div>
        ) : (
          !alerts.error && (
            <Empty>
              {filter === "all"
                ? "No alerts received yet. When Alertmanager sends a notification to the webhook, its alerts appear here."
                : "No alerts in this state."}
            </Empty>
          )
        )}
      </Card>
    </div>
  );
}
