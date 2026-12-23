import { describe, it, expect } from "vitest";
import { syncSummary } from "./drive";

const at = new Date(2026, 11, 16, 12, 30);

describe("syncSummary", () => {
  it("says which flights another computer extended (a promoted SkyView recording)", () => {
    const text = syncSummary({ pull: { pulled: [], flights_added: [], flights_updated: ["f1"], flights_removal_deferred: [] } }, at);
    expect(text).toContain("1 flight updated from another computer");
    expect(text).not.toContain("added");
  });

  it("says a flight removed on another computer stays here", () => {
    expect(syncSummary({ pull: { flights_removal_deferred: ["f1", "f2"] } }, at)).toContain("2 flights removed on another computer, kept here");
  });

  it("says nothing about updates when there are none", () => {
    expect(syncSummary({ pull: { flights_added: ["f1"] } }, at)).not.toContain("updated");
  });
});
