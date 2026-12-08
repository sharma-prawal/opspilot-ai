import { AlertsView } from "./view";

export const metadata = { title: "Alerts · OpsPilot AI" };

// v0.16 alert inbox: alerts received from Alertmanager, what the intake did with each, and one click to the
// connected-incident form pre-filled from an alert.
export default function AlertsPage() {
  return <AlertsView />;
}
