import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import type { EmsModuleIdentity, FlightAnalysis, RecordingCapabilities } from "../types/contract";
import { emsLine } from "../lib/ems";
import { EmsFacts } from "./EmsFacts";

// Issue #5 (Spec 03 v0.60 §5.2). Synthetic headers only.
const q = (quantity: string, state: RecordingCapabilities["quantities"][0]["state"]) =>
  ({ quantity, state, rows: state === "usable" ? 10 : 0,
     columns: [{ column: quantity.toUpperCase(), source: "can" as const, unit: null, state, rows_used: state === "usable" ? 10 : 0 }] });
const caps = (ecu: "absent" | "empty" | "recorded", ...qs: ReturnType<typeof q>[]): RecordingCapabilities =>
  ({ rules: 1, rows: 10, quantities: qs, ecu_can: { columns: 3, columns_with_data: ecu === "recorded" ? 3 : 0, status_columns: 0, status_columns_with_entries: 0, state: ecu } });
const mod = (m: Partial<EmsModuleIdentity>): EmsModuleIdentity => ({ module: "EMS", model: null, status: "undetermined", reasons: ["no_identity_evidence"], ...m });
function flight(header: Partial<FlightAnalysis["header"]>): FlightAnalysis {
  return { header: { date: "2026-01-01", start_utc: null, engine_hours_start: null, ...header } } as unknown as FlightAnalysis;
}
const skyview = (modules: EmsModuleIdentity[], c: RecordingCapabilities) => flight({
  ems: { platform: { family: "SkyView", variant: null, variant_status: "undetermined", firmware_hint: "16.7.8", firmware_source: "file_name" },
         identity: { rules: 1, inference: "inactive", modules } }, capabilities: c });
const usable = caps("recorded", q("rpm", "usable"), q("oil_temp_f", "usable"), q("egt1_f", "usable"));

it("undetermined hardware, with what was recorded said apart", () => {
  expect(emsLine(skyview([mod({})], usable))).toBe("EMS model undetermined · RPM, oil and EGT recorded · ECU data recorded");
});

it("confirmed and inferred are named as such, never mixed up", () => {
  expect(emsLine(skyview([mod({ model: "SV-EMS-221", status: "confirmed", reasons: [] })], usable))).toMatch(/^SV-EMS-221 \(confirmed\) · /);
  expect(emsLine(skyview([mod({ model: "SV-EMS-220", status: "inferred", reasons: [] })], usable))).toMatch(/^SV-EMS-220 \(inferred\) · /);
});

it("conflicting evidence is visible and conventional channels are still reported", () => {
  const line = emsLine(skyview([mod({ status: "conflicting", candidates: ["SV-EMS-220", "SV-EMS-221"], reasons: ["contradictory_evidence"] })],
    caps("absent", q("rpm", "usable"), q("oil_press_psi", "usable"))));
  expect(line).toBe("EMS model conflicting (SV-EMS-220 or SV-EMS-221) · RPM and oil recorded · no ECU data");
});

it("empty ECU columns and unqualified readings are never called recorded", () => {
  expect(emsLine(skyview([mod({})], caps("empty", q("egt1_f", "empty"), q("thermocouple_3", "observed_unqualified")))))
    .toBe("EMS model undetermined · no engine readings recorded · 1 more with readings not qualified · ECU columns empty");
});

it("two modules each get their own identity", () => {
  expect(emsLine(skyview([mod({ module: "EMS 1", model: "SV-EMS-220", status: "confirmed" }), mod({ module: "EMS 2" })], usable)))
    .toMatch(/^EMS 1: SV-EMS-220 \(confirmed\) · EMS 2: EMS model undetermined · /);
});

it("a SkyView flight analysed before it says so; a Garmin flight shows nothing", () => {
  expect(emsLine(flight({ recording_time: { time_source: "gps", date_source: "gps", start_recorded: true, start_utc: null, end_utc: null } })))
    .toBe("EMS model undetermined · not recorded by the version that analysed this flight");
  const { container } = render(<EmsFacts flight={flight({})} />);
  expect(container.textContent).toBe("");
});

it("details give the reason and each column's source", () => {
  render(<EmsFacts flight={skyview([mod({})], usable)} />);
  const details = screen.getByTestId("flight-ems");
  expect(details.textContent).toContain("a SkyView log doesn't say which EMS recorded it");
  expect(details.textContent).toContain("SkyView firmware 16.7.8 (from the file name)");
  expect(details.textContent).toContain("RPM (ECU, usable, 10 rows used)");
  expect(details.textContent).toContain("Oil temperature: usable");
  expect(details.textContent).toContain("EGT 1: usable");
});
