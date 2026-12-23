import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { createElement } from "react";
import { FLIGHT_FACT_IDS, admitFacts, flightFacts } from "./flightFacts";
import { FlightFacts } from "../components/FlightFacts";
import eventsFlight from "../fixtures/flight-events-analysis.json";
import type { FlightAnalysis, LaneCheckSummary } from "../types/contract";

const fa = eventsFlight as unknown as FlightAnalysis;

// Spec 10 §4.3 (D20): the Flight facts row admits exactly the §4.3 table.
describe("Flight facts allow-list", () => {
  it("is the §4.3 table: fuel burned, cruise nm/gal, cruise fuel flow, lane check", () => {
    expect([...FLIGHT_FACT_IDS]).toEqual(["fuel_burned", "cruise_nmpg", "cruise_fuel_flow", "lane_check"]);
    expect(flightFacts(fa).map((f) => f.id)).toEqual([...FLIGHT_FACT_IDS]);
  });

  it("drops anything not on the list, wherever it was built", () => {
    const admitted = admitFacts([
      { id: "fuel_burned", label: "Fuel burned", value: "3.0 gal" },
      { id: "egt_spread", label: "EGT spread", value: "40 °F" },
    ]);
    expect(admitted.map((f) => f.id)).toEqual(["fuel_burned"]);
    render(createElement(FlightFacts, {
      facts: [...flightFacts(fa), { id: "oil_temp_peak", label: "Oil temp peak", value: "255 °F" }] as never,
      engine: "916iS", units: "imperial",
    }));
    expect(screen.queryByText(/Oil temp peak/)).toBeNull();
    expect(screen.getByTestId("flight-facts").querySelectorAll("[data-fact]")).toHaveLength(4);
  });

  it("shows plain values and — when unavailable", () => {
    const bare = { ...fa, metrics: {}, ecu_lane_check: undefined } as unknown as FlightAnalysis;
    expect(flightFacts(bare).map((f) => f.value)).toEqual(["—", "—", "—", "—"]);
  });
});

// Spec 10 §4.3 (v0.18): the Lane check fact is the engine's summary text
// (get_flight.lane_check) — no wording is rebuilt in the UI.
it("shows the engine's lane-check summary as the fact, unchanged", () => {
  const lane = (text: string, outcome: LaneCheckSummary["outcome"]): LaneCheckSummary => ({
    source: "skyview_device_status", rule: "v0.45", outcome, reason: null, mutual_loss: false, unconfirmed: false,
    ecu_alerts_recorded: false, text });
  const fact = (s: LaneCheckSummary | null) => flightFacts(fa, s).find(f => f.id === "lane_check")?.value;
  expect(fact(lane("both lanes", "both"))).toBe("both lanes");
  expect(fact(lane("can't tell — sampling too coarse", "unable_to_assess"))).toBe("can't tell — sampling too coarse");
  expect(fact(lane("both lanes · also loss of data between lanes", "both"))).toBe("both lanes · also loss of data between lanes");
  // Stored fields alone never produce a lane fact: the engine's summary does.
  expect(fact(null)).toBe("—");
  expect(flightFacts({ ...fa, ecu_lane_check: "both" }).find(f => f.id === "lane_check")?.value).toBe("—");
});
