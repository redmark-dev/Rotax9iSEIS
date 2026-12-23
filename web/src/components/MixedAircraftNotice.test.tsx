import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MixedAircraftNotice } from "./MixedAircraftNotice";

const state = {
  aliases: [] as string[][],
  changes: undefined as number | undefined,
  raw: ["N117ZS", "N456CD"],
};

vi.mock("../lib/engineClient", () => ({
  getEngineClient: () => ({
    getAircraftSummary: async () => ({
      // As op_get_aircraft_summary: every grouped tail counts as its group's first.
      idents: [...new Set(state.raw.map((i) => state.aliases.find((g) => g.includes(i))?.[0] ?? i))],
      raw_idents: state.raw,
      aliases: state.aliases,
    }),
    getWorkspaceSettings: async () => ({ active_engine_profile: "916iS", aircraft_aliases: state.aliases }),
    saveWorkspaceSettings: async (s: { aircraft_aliases: string[][] }) => {
      state.aliases = s.aircraft_aliases;
      return { ...s, configuration_changes: state.changes };
    },
  }),
}));

describe("MixedAircraftNotice", () => {
  beforeEach(() => {
    state.aliases = [];
    state.changes = undefined;
    state.raw = ["N117ZS", "N456CD"];
  });

  it("says how many recordings' SkyView configuration the grouping changed, until dismissed", async () => {
    state.changes = 3;
    const { container } = render(<MixedAircraftNotice usingFixture={false} />);
    fireEvent.click(await screen.findByText("These are the same aircraft…"));
    fireEvent.click(screen.getByLabelText("N117ZS"));
    fireEvent.click(screen.getByLabelText("N456CD"));
    fireEvent.click(screen.getByText("Confirm same aircraft"));
    expect((await screen.findByRole("status")).textContent).toContain("The SkyView configuration of 3 recordings changed");
    await waitFor(() => expect(screen.queryByText(/This workspace contains flights/)).toBeNull());
    fireEvent.click(screen.getByText("dismiss"));
    expect(container.textContent).toBe("Grouped as the same aircraft: N117ZS = N456CD ungroup");
  });

  it("shows the notice with both tail numbers when there are two distinct aircraft", async () => {
    render(<MixedAircraftNotice usingFixture={false} />);
    await screen.findByText(/This workspace contains flights from 2 aircraft/);
    expect(screen.getByText(/N117ZS, N456CD/)).toBeTruthy();
  });

  // AZ32-P1-02: with two tail numbers, grouping them left no way back.
  it("two tail numbers: grouped, still there after a refresh, ungrouped", async () => {
    state.changes = 2;
    const first = render(<MixedAircraftNotice usingFixture={false} />);
    fireEvent.click(await screen.findByText("These are the same aircraft…"));
    fireEvent.click(screen.getByLabelText("N117ZS"));
    fireEvent.click(screen.getByLabelText("N456CD"));
    fireEvent.click(screen.getByText("Confirm same aircraft"));
    await screen.findByText("ungroup");
    expect(state.aliases).toEqual([["N117ZS", "N456CD"]]);
    first.unmount();

    render(<MixedAircraftNotice usingFixture={false} />);
    fireEvent.click(await screen.findByText("ungroup"));
    await screen.findByText(/This workspace contains flights from 2 aircraft/);
    expect(state.aliases).toEqual([]);
    expect(screen.queryByText("ungroup")).toBeNull();
    expect(screen.getByRole("status").textContent).toContain("The SkyView configuration of 2 recordings changed");
    expect(screen.getByText("These are the same aircraft…")).toBeTruthy();       // and can be grouped again
  });

  it("one aircraft left after grouping: the grouping is shown, a new one isn't offered", async () => {
    state.aliases = [["N117ZS", "N456CD"]];
    render(<MixedAircraftNotice usingFixture={false} />);
    await screen.findByText("ungroup");
    expect(screen.queryByText("These are the same aircraft…")).toBeNull();
    expect(screen.queryByText(/This workspace contains flights/)).toBeNull();
  });

  it("a third aircraft: the grouping and a new one are both offered, and ungroup removes only its own", async () => {
    state.raw = ["N117ZS", "N456CD", "N000CC", "N000DD", "N000EE"];
    state.aliases = [["N117ZS", "N456CD"], ["N000CC", "N000DD"]];
    render(<MixedAircraftNotice usingFixture={false} />);
    await screen.findByText(/flights from 3 aircraft/);
    expect(screen.getByText("These are the same aircraft…")).toBeTruthy();
    fireEvent.click(screen.getAllByText("ungroup")[0]);
    await screen.findByText(/flights from 4 aircraft/);
    expect(state.aliases).toEqual([["N000CC", "N000DD"]]);
  });

  it("nothing grouped and one tail number: renders nothing", async () => {
    state.raw = ["N117ZS"];
    const { container } = render(<MixedAircraftNotice usingFixture={false} />);
    await new Promise((r) => setTimeout(r, 0));
    expect(container.textContent).toBe("");
  });

  it("groups two idents and the mixed-aircraft text disappears once they count as one aircraft", async () => {
    render(<MixedAircraftNotice usingFixture={false} />);
    await screen.findByText(/This workspace contains flights from 2 aircraft/);

    fireEvent.click(screen.getByText("These are the same aircraft…"));
    fireEvent.click(screen.getByLabelText("N117ZS"));
    fireEvent.click(screen.getByLabelText("N456CD"));
    fireEvent.click(screen.getByText("Confirm same aircraft"));

    await waitFor(() => {
      expect(screen.queryByText(/This workspace contains flights from 2 aircraft/)).toBeNull();
    });
  });

  it("renders nothing for a single-aircraft fixture workspace", () => {
    const { container } = render(<MixedAircraftNotice usingFixture={true} />);
    expect(container.textContent).toBe("");
  });
});
