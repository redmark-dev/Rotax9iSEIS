import type { FlightAnalysis, LaneInterval, LaneCheckSummary } from "../types/contract";

export function laneLabel(x: LaneInterval) {
  return "Lane " + x.lane_off + " off — reported by lane " + x.reported_by;
}

// Spec 10 §4.3 (D20): the Flight view header's *Flight facts* row carries
// per-flight figures a pilot records rather than judges. This list IS the
// §4.3 table — the one place a fact is admitted. Anything not listed here
// is dropped by flightFacts(), whatever a caller builds; adding a fact
// means adding a §4.3 row first.
export const FLIGHT_FACT_IDS = ["fuel_burned", "cruise_nmpg", "cruise_fuel_flow", "lane_check"] as const;
export type FlightFactId = (typeof FLIGHT_FACT_IDS)[number];

export interface FlightFact {
  id: FlightFactId;
  label: string;
  value: string; // plain value, "—" when unavailable — no badge, no severity
}

// Spec 01 §8.6.1 / Spec 10 §4.3 (v0.18): the lane-check wording is the
// engine's (`get_flight.lane_check`), never rebuilt here.
export function laneCardSummary(summary: LaneCheckSummary): string {
  return summary.text
    .replace(/^both lanes/, "Both lanes detected")
    .replace(/^one lane/, "One lane detected")
    .replace(/^no check found/, "No check found")
    .replace(/^can't/, "Can't");
}

function num(v: unknown, digits: number, unit: string): string {
  return typeof v === "number" ? `${v.toFixed(digits)} ${unit}` : "—";
}

// Every candidate the Flight view knows how to compute. Only ids in
// FLIGHT_FACT_IDS survive admitFacts().
function candidateFacts(fa: FlightAnalysis, lane?: LaneCheckSummary | null): { id: string; label: string; value: string }[] {
  const m = fa.metrics;
  return [
    { id: "fuel_burned", label: "Fuel burned", value: num(m.fadec_gallons?.value, 1, "gal") },
    { id: "cruise_nmpg", label: "Cruise", value: num(m.cruise_nmpg?.value, 1, "nm/gal") },
    { id: "cruise_fuel_flow", label: "Cruise fuel flow", value: num(m.cruise_fuel_flow_gph?.value, 1, "gal/hr") },
    { id: "lane_check", label: "Lane check", value: lane?.text ?? "—" },
  ];
}

export function admitFacts(facts: { id: string; label: string; value: string }[]): FlightFact[] {
  const allowed = new Set<string>(FLIGHT_FACT_IDS);
  return facts.filter((f): f is FlightFact => allowed.has(f.id));
}

export function flightFacts(fa: FlightAnalysis, lane?: LaneCheckSummary | null): FlightFact[] {
  return admitFacts(candidateFacts(fa, lane));
}
