import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { SkyViewConfiguration } from "./SkyViewConfiguration";

const request = vi.hoisted(() => vi.fn());
vi.mock("../../lib/engineClient", () => ({ getEngineClient: () => ({ aircraftConfig: request }) }));

beforeEach(() => { request.mockReset(); });

it("hides configuration in a Garmin-only workspace", async () => {
  request.mockResolvedValue({ groups: [] });
  const { container } = render(<SkyViewConfiguration />);
  await waitFor(() => expect(request).toHaveBeenCalled());
  expect(container.textContent).toBe("");
});

it("freezes a selected range and keeps it inside one aircraft group", async () => {
  const group = {
    aircraft_idents: ["Sample"],
    configurations: [{ config_id: "cfg", problems: [], assignments: [] }],
    observations: [], assignments: [],
    recordings: ["f1", "f2", "f3", "f4"].map(flight_id => ({
      flight_id, date: "2026-01-02T00:00:00", recorded: true, pressure: { requires_manifold: true },
    })),
  };
  request.mockResolvedValue({ groups: [group, { ...group, aircraft_idents: ["Other"] }] });
  render(<SkyViewConfiguration />);
  const boxes = await screen.findAllByRole("checkbox");
  fireEvent.click(boxes[0]); fireEvent.click(boxes[2]);
  fireEvent.click(screen.getByText("Select between two"));
  fireEvent.change(screen.getByLabelText("Configuration to assign"), { target: { value: "cfg" } });
  fireEvent.click(screen.getByText("Assign selected (3)"));
  await screen.findByRole("status");
  expect(request).toHaveBeenLastCalledWith({ action: "assign", aircraft_idents: ["Sample"],
    config_id: "cfg", flight_ids: ["f1", "f2", "f3"] }, undefined);
  fireEvent.submit(screen.getByText("Add configuration…").closest("form")!);
  expect((await screen.findByRole("alert")).textContent).toContain("Select one DFG and one SFG");
});

const definition = (id: string, differential: number) => ({ config_id: id, problems: [], assignments: [
  { block: "ems1", slot: "c37_p8", sensor: { names: ["FUEL"], function: "PRESSURE", differential } }] });
const settled = {
  aircraft_idents: ["A", "B"], configurations: [definition("plain", 0), definition("diff", 1)],
  observations: [], assignments: [] as { config_id: string; flight_ids: string[] }[],
  recordings: [{ flight_id: "f1", date: "2026-01-02T00:00:00", recorded: true, pressure: { requires_manifold: true } }],
};
const nothing = { detached: [], time_disputes: [] };

it.each([
  [{ result: "added" }, "Configuration added."],
  [{ result: "already_present" }, "This export is already imported. Its export time was not changed. To set it, use Save time on that export."],
  [{ result: "already_present", exported_at_ignored: true }, "use Save time on that export"],
  [{ result: "unchanged" }, "Nothing changed."],
  [{ result: "updated" }, "Configuration saved."],
])("says what %j did", async (outcome, text) => {
  request.mockResolvedValue({ groups: [settled], held: nothing });
  render(<SkyViewConfiguration />);
  await screen.findByText("Add configuration…");
  request.mockResolvedValue({ groups: [settled], held: nothing, outcome });
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByText("Reset to automatic"));
  expect((await screen.findByRole("status")).textContent).toContain(text);
});

it("lists what isn't settled, each with its own action", async () => {
  const at = (exported_at: string) => ({ observation_id: "o1", config_id: "diff", imported_at: exported_at, exported_at });
  const group = { ...settled, assignments: [{ config_id: "plain", flight_ids: ["f1"] }, { config_id: "diff", flight_ids: ["f1"] }] };
  request.mockResolvedValue({ groups: [group], held: {
    detached: [{ detached_id: "dt-1", detached_from: ["A", "C"], configurations: [], observations: [at("2026-01-01T00:00+00:00")] }],
    time_disputes: [
      { observation_id: "o1", config_id: "diff", group: ["A", "B"], definition: definition("diff", 1), candidates: [at("2026-01-01T00:00+00:00"), at("2026-02-01T00:00+00:00")] },
      { observation_id: "o2", config_id: "diff", group: ["Other"], definition: definition("diff", 1), candidates: [] }],
  } });
  vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<SkyViewConfiguration />);
  const box = await screen.findByTestId("held-configuration");
  expect(box.textContent!.match(/recorded with two times/g)).toHaveLength(1);
  const sent = async (button: string | RegExp, index = 0) => {
    fireEvent.click(within(screen.getByTestId("held-configuration")).getAllByText(button)[index]);
    await waitFor(() => expect(request.mock.lastCall![0]).toHaveProperty("action"));
    const [params] = request.mock.lastCall!;
    await screen.findByRole("status");
    return params;
  };
  expect(await sent("Attach to A, B")).toEqual({ action: "attach", detached_id: "dt-1", aircraft_idents: ["A", "B"] });
  expect(await sent("Remove")).toEqual({ action: "remove_detached", detached_id: "dt-1", aircraft_idents: ["A", "B"] });
  expect(await sent(new Date("2026-02-01T00:00+00:00").toLocaleString())).toEqual(
    { action: "resolve_time", observation_id: "o1", exported_at: "2026-02-01T00:00+00:00", aircraft_idents: ["A", "B"] });
  expect(await sent(/^Use diff · DIFF/)).toEqual({ action: "assign", config_id: "diff", flight_ids: ["f1"], aircraft_idents: ["A", "B"] });
  expect(await sent("Reset to automatic")).toEqual({ action: "assign", flight_ids: ["f1"], aircraft_idents: ["A", "B"] });
});

it("shows a damaged file's state and sets it aside only when confirmed", async () => {
  const damaged = Object.assign(new Error("aircraft_config.json can't be read (it isn't complete JSON). It has been left as it is."), { code: "CONFIG_DAMAGED" });
  request.mockRejectedValue(damaged);
  render(<SkyViewConfiguration />);
  expect((await screen.findByRole("alert")).textContent).toBe(damaged.message);
  expect(screen.queryByText("Add configuration…")).toBeNull();
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  fireEvent.click(screen.getByText("Set aside and start again…"));
  expect(request).toHaveBeenCalledTimes(1);
  confirm.mockReturnValue(true);
  request.mockResolvedValue({ groups: [settled], held: nothing, outcome: { result: "set_aside", filename: "aircraft_config.damaged-x.json" } });
  fireEvent.click(screen.getByText("Set aside and start again…"));
  expect((await screen.findByRole("status")).textContent).toContain("aircraft_config.damaged-x.json");
  expect(request).toHaveBeenLastCalledWith({ action: "set_aside" });
  expect(screen.getByText("Add configuration…")).toBeTruthy();
});

it("offers nothing for a file from a newer version", async () => {
  request.mockRejectedValue(Object.assign(new Error("This configuration was written by a newer version of SlingologyEIS. Update the app to change it."), { code: "CONFIG_UNSUPPORTED" }));
  render(<SkyViewConfiguration />);
  expect((await screen.findByRole("alert")).textContent).toContain("newer version");
  expect(screen.queryByRole("button")).toBeNull();
});
