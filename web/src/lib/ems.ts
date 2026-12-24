import type { EmsEvidence, EmsModuleIdentity, FlightAnalysis, RecordingCapabilities } from "../types/contract";

// Issue #5 (Spec 03 v0.60 §5.2): the EMS line in a SkyView flight's facts. Hardware
// identity and recorded data are said apart; an inference is never called confirmed.

const REASONS: Record<string, string> = {
  no_identity_evidence: "a SkyView log doesn't say which EMS recorded it",
  inference_inactive: "identification from the recorded channels isn't qualified yet",
  association_unverified: "the hardware evidence isn't tied to this recording",
  evidence_unverified: "the hardware evidence isn't verified",
  configured_can_not_identity: "configured CAN definitions don't identify the EMS",
  contradictory_evidence: "the evidence names different models",
  unknown_model: "the evidence names an unknown model",
};

export function emsModuleText(m: EmsModuleIdentity): string {
  if (m.status === "confirmed" || m.status === "inferred") return `${m.model} (${m.status})`;
  if (m.status === "conflicting") return `EMS model conflicting (${(m.candidates ?? []).join(" or ")})`;
  return "EMS model undetermined";
}

export function emsIdentityText(ems: EmsEvidence): string {
  const ms = ems.identity.modules;
  return ms.length === 1 ? emsModuleText(ms[0]) : ms.map((m) => `${m.module}: ${emsModuleText(m)}`).join(" · ");
}

export function emsReasons(ems: EmsEvidence): string[] {
  return [...new Set(ems.identity.modules.flatMap((m) => m.reasons))].map((r) => REASONS[r] ?? r.replace(/_/g, " "));
}

const GROUPS: [string, RegExp][] = [
  ["RPM", /^rpm$/], ["MAP", /^map_inhg$/], ["oil", /^oil_/], ["coolant", /^coolant_/], ["fuel", /^fuel_/], ["EGT", /^egt\d_f$/],
];

/** "RPM, oil, fuel and EGT recorded". Unqualified readings are counted, never called recorded. */
export function channelsText(c: RecordingCapabilities): string {
  const usable = GROUPS.filter(([, re]) => c.quantities.some((q) => re.test(q.quantity) && q.state === "usable")).map(([g]) => g);
  const listed = usable.length > 1 ? `${usable.slice(0, -1).join(", ")} and ${usable.at(-1)}` : usable[0];
  const unqualified = c.quantities.filter((q) => q.state === "observed_unqualified").length;
  return [listed ? `${listed} recorded` : "no engine readings recorded",
    unqualified ? `${unqualified} more with readings not qualified` : null].filter(Boolean).join(" · ");
}

export function ecuText(c: RecordingCapabilities): string {
  return c.ecu_can.state === "recorded" ? "ECU data recorded" : c.ecu_can.state === "empty" ? "ECU columns empty" : "no ECU data";
}

/** The line, or null for a log that isn't a SkyView recording. */
export function emsLine(fa: FlightAnalysis): string | null {
  const h = fa.header;
  if (h.ems && h.capabilities) return [emsIdentityText(h.ems), channelsText(h.capabilities), ecuText(h.capabilities)].join(" · ");
  if (h.skyview_pressure || h.recording_time) return "EMS model undetermined · not recorded by the version that analysed this flight";
  return null;
}
