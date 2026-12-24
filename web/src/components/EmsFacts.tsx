import type { FlightAnalysis } from "../types/contract";
import { emsLine, emsReasons } from "../lib/ems";

const STATE: Record<string, string> = {
  absent: "not in the log", empty: "no entries", invalid: "no readable values",
  observed_unqualified: "readings, not qualified", usable: "usable",
};

const NAMES: Record<string, string> = {
  rpm: "RPM", map_inhg: "Manifold pressure", oil_press_psi: "Oil pressure", oil_temp_f: "Oil temperature",
  coolant_temp_f: "Coolant temperature", fuel_flow_gph: "Fuel flow", fuel_press_psi: "Fuel pressure",
};
const quantityName = (q: string) =>
  NAMES[q] ?? q.replace(/^egt(\d)_f$/, "EGT $1").replace(/^thermocouple_(\d+)$/, "Thermocouple input $1");

// Issue #5: beside the recording's sampling line. Details give the reasons and each
// channel's source, so recorded data and hardware identity are never confused.
export function EmsFacts({ flight }: { flight: FlightAnalysis }) {
  const line = emsLine(flight);
  if (!line) return null;
  const { ems, capabilities } = flight.header;
  return (
    <details data-testid="flight-ems" style={{ fontSize: 11, color: "var(--text-tertiary)", marginTop: 2 }}>
      <summary style={{ cursor: "pointer" }}>{line}</summary>
      {ems && capabilities && (
        <div style={{ marginTop: 4 }}>
          <div>{emsReasons(ems).join("; ")}.{ems.platform.firmware_hint ? ` SkyView firmware ${ems.platform.firmware_hint} (from the file name).` : ""}</div>
          <ul style={{ margin: "4px 0 0 16px", padding: 0 }}>
            {capabilities.quantities.map((q) => (
              <li key={q.quantity}>
                {quantityName(q.quantity)}: {STATE[q.state]}
                {q.columns.filter((c) => c.state !== "absent").map((c) => (
                  <span key={c.column}> · {c.column} ({c.source === "can" ? "ECU" : "sensor"}, {STATE[c.state]}{c.reason === "all_zero" ? ", only zero" : ""}{c.rows_used ? `, ${c.rows_used} rows used` : ""})</span>
                ))}
              </li>
            ))}
          </ul>
        </div>
      )}
    </details>
  );
}
