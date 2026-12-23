"""Issue 9. Synthetic status words, no aircraft data."""
import base64
import json
from pathlib import Path

import jsonschema
import pytest

from slingology_eis.lane_check import detect, summarize, summary_for, view
from slingology_eis.topics import ECU_ALERTS_NOT_RECORDED
from slingology_eis.investigations import mcp_tools as T
from slingology_eis.loader import DEVICE_WORDS, dynon_lane_rows
from slingology_eis.limits import load_engine_config
from .test_dynon_loader import NAME, COLS, _csv, _flight, _analysed, _session
from .test_server import _node_host, isolated_packaged_home, registry_server, rpc  # noqa: F401


def recording(flags=None, cadence=1, flight=False):
    lines = _flight() if flight else _session(80, cadence=cadence)
    for i, line in enumerate(lines):
        fields = line.split(",")
        for lane, column in DEVICE_WORDS.items():
            fields[COLS.index(column)] = "00080001" if lane in (flags or {}).get(i, "") else "00000001"
        if not flight or i < 12:
            for col, val in [("TACH (CAN)", "3450"), ("Ground Speed (knots)", "0"),
                             ("Indicated Airspeed (knots)", "0"), ("A VOLTS (CAN)", "13.5")]:
                fields[COLS.index(col)] = val
        lines[i] = ",".join(fields)
    return _csv(lines)


def read(flags=None, cadence=1, takeoff=60):
    return detect(*dynon_lane_rows(recording(flags, cadence), NAME), load_engine_config("912iS"), takeoff)


@pytest.mark.parametrize("flags,order,outcome", [
    ({2:"B", 9:"A"}, "AB", "both"), ({2:"A", 9:"B"}, "BA", "both"),
    ({2:"B", 6:"B"}, "AA", "one"), ({2:"B", 5:"B"}, "A", "one"),
    ({}, "", "none"), ({61:"A"}, "", "none")])
def test_intervals(flags, order, outcome):
    ev = read(flags)
    assert ev["outcome"] == outcome
    assert "".join(x["lane_off"] for x in ev["intervals"]) == order
    for x in ev["intervals"]:
        assert x["reported_by"] != x["lane_off"]
        assert x["rpm_median"] == 3450 and not x["in_runup_band"]
        assert x["start_utc"].endswith("Z")


def test_coverage():
    rows, origin = dynon_lane_rows(recording({2: "B"}), NAME)
    rows.loc[10, "A"] = float("nan")
    partial = detect(rows, origin, load_engine_config("912iS"), 60)
    assert partial["reason"] == "status_unavailable"
    assert [x["lane_off"] for x in partial["intervals"]] == ["A"]
    assert read({2:"B"}, 5)["reason"] == "coarse_sampling"
    assert read({2:"B", 5:"A"}, 5)["outcome"] == "both"
    assert read(takeoff=None)["reason"] == "no_takeoff"
    assert read({1:"A"}, takeoff=None)["outcome"] == "one"
    assert read(takeoff=29)["reason"] == "no_stationary_run"
    x = read({1:"A"}, .25)["intervals"][0]
    assert x["duration_s"] == .25 and x["rows"] == 1
    rows, origin = dynon_lane_rows(recording({3:"B", 5:"A"}), NAME)
    cfg = load_engine_config("912iS")
    assert detect(rows, origin, {}, 60)["reason"] == "no_decoder"
    assert detect(rows.drop(columns=["A","B"]), origin, cfg, 60)["reason"] == "no_status_channels"
    rows.loc[3, "gs"] = 2
    rows.loc[5, ["gs","ias"]] = [float("nan"),20]
    assert detect(rows, origin, cfg, 60)["outcome"] == "none"
    assert detect(rows.drop(index=10).reset_index(drop=True), origin, cfg, 60)["reason"] == "status_unavailable"


@pytest.mark.parametrize("word", [b"FFFFFFFF", b"", b"ERR"])
def test_unknown(word):
    data = recording().replace(b"00000001", word)
    assert detect(*dynon_lane_rows(data, NAME), load_engine_config("912iS"), 60)["reason"] == "status_unavailable"


def _topic_line(insight_set):
    return next(t for t in insight_set["topics"] if t["topic_id"] == "engine_ecu_inflight")["analysis"]["text"]


def test_transport(registry_server):
    def call(op, **params):
        reply = rpc(registry_server, op, params)
        assert reply["ok"], reply
        return reply["result"]

    data = recording({2:"B", 8:"A"}, flight=True)
    fa = _analysed(data)
    assert fa.lane_check_evidence["outcome"] == "both"
    schema = Path("contract/schema/flight_analysis.schema.json")
    jsonschema.validate(fa.to_dict(), json.loads(schema.read_text()))
    call("create_workspace", name="Synthetic", engine_model="912iS")
    fid = call("import_files", files=[dict(filename=NAME, content_base64=base64.b64encode(data).decode())])["results"][0]["flight_id"]
    got = call("get_flight", flight_id=fid)
    assert got["flight_analysis"]["lane_check_evidence"] == fa.lane_check_evidence
    # Spec 01 §7 / §8.5 v0.45 (issue #31): one summary, the same in every host,
    # and the topic line, the MCP flight tool and the ECU result read it.
    lane = got["lane_check"]
    assert lane == summarize(fa.lane_check_evidence, fa.ecu_lane_check, False)
    assert lane["source"] == "skyview_device_status" and lane["ecu_alerts_recorded"] is False
    line = _topic_line(got["insight_set"])
    assert line == f"{ECU_ALERTS_NOT_RECORDED} Lane check: {lane['text']}."
    assert T.shape_flight({}, got)["lane_check"]["text"] == lane["text"]
    ecu = call("analyze_ecu_workspace")
    jsonschema.validate(ecu, json.loads(Path("contract/schema/ecu_analysis.schema.json").read_text()))
    assert [f["lane_check_summary"] for f in ecu["flights"]] == [lane]
    for key, bad in (("start_s", False), ("end_s", True), ("offset", True), ("offset", 0.5)):
        params = dict(flight_id=fid, start_s=0, end_s=400, offset=0)
        params[key] = bad
        assert rpc(registry_server, "lane_samples", params)["error"]["code"] == "BAD_PARAMS"
    page = call("lane_samples", flight_id=fid, start_s=0, end_s=400)
    assert len(page["samples"]) == 200 and page["total"] > 200
    assert page["samples"][2]["B"] == "00080001"
    assert page["samples"][2]["volts_a"] == 13.5
    assert call("lane_samples", flight_id=fid, start_s=0, end_s=400, offset=200)["samples"][0]["elapsed_s"] > 200


def test_missing_rpm_channel_and_inferred_clock():
    from math import isnan
    from slingology_eis.loader import DYNON_ENGINE_SOURCES

    data = recording({1: "A"})
    for column, _ in DYNON_ENGINE_SOURCES["rpm"]:
        data = data.replace(column.encode(), b"unused " + column.encode())
    rows, origin = dynon_lane_rows(data, NAME)
    assert isnan(rows.rpm.iloc[0])
    cfg = load_engine_config("912iS")
    assert detect(rows, origin, cfg, 60)["reason"] == "no_stationary_run"
    rows, _ = dynon_lane_rows(recording({1: "A"}), NAME)
    assert detect(rows, None, cfg, 60)["intervals"][0]["start_utc"] is None


def test_context_breaks_a_pulse():
    rows, origin = dynon_lane_rows(recording({2: "A", 3: "A", 4: "A"}), NAME)
    cfg = load_engine_config("912iS")
    rows.loc[3, "rpm"] = cfg["phase_detection"]["idle_rpm_min"]
    ev = detect(rows, origin, cfg, 60)
    assert ev["outcome"] == "one"
    assert [x["duration_s"] for x in ev["intervals"]] == [1, 1]


@pytest.mark.parametrize("depart", [True, False])
def test_runup_roll_before_lane_checks(depart):
    # Use the real phase detector, including its five-second RPM smoothing.
    def values(i, _):
        rpm = 1600 if i < 12 else 2500 if i < 35 else 4900 if i < 43 else 2300
        if 48 <= i < 59:
            rpm = 3450
        airborne = depart and i >= 70
        return {
            "TACH (CAN)": 5600 if depart and i >= 65 else rpm,
            "Indicated Airspeed (knots)": 80 if airborne else 12 if 15 <= i < 35 or 60 <= i else 0,
            "Ground Speed (knots)": 0 if i == 68 else "",
            "Pressure Altitude (ft)": 100 + max(0, i - 70) * 10 if airborne else 100,
            "Vertical Speed (ft/min)": 600 if airborne else 0,
            DEVICE_WORDS["B"]: "00080000" if i in (49, 68) else "00000000",
            DEVICE_WORDS["A"]: "00080000" if i == 55 else "00000000",
        }

    fa = _analysed(_csv(_session(100, values=values)))
    phases = [s["phase"] for s in fa.phases]
    first = phases.index("TAKEOFF_ROLL")
    assert phases[first+1] == "TAXI"
    assert ("CLIMB" in phases) == depart
    assert fa.lane_check_evidence["outcome"] == "both"
    # A stationary-looking sample during the real roll is excluded from
    # its start, even before CLIMB. A ground recording retains that sample.
    assert len(fa.lane_check_evidence["intervals"]) == (2 if depart else 3)
    clear = _analysed(_csv(_session(100, values=values)).replace(b"00080000", b"00000000"))
    if depart:
        assert clear.lane_check_evidence["outcome"] == "none"
    else:
        assert clear.lane_check_evidence["reason"] == "no_takeoff"


# ── Spec 01 §8.5 / §8.6.1 v0.45 (issue #31, CR-004): one summary ─────────────

_EV = {"source": "skyview_device_status", "recording_interval_s": 1}


def _iv(lane, start, dur=5):
    return {"lane_off": lane, "reported_by": "B" if lane == "A" else "A", "start_utc": None,
            "elapsed_s": start, "duration_s": dur, "rows": dur, "rpm_median": 3450, "in_runup_band": False}


@pytest.mark.parametrize("ev,cas,recorded,want", [
    # current-rule evidence
    ({**_EV, "outcome": "both", "intervals": [], "mutual_loss": [], "unconfirmed": []}, None, False,
     ("skyview_device_status", "v0.45", "both", None, False, False, "both lanes")),
    ({**_EV, "outcome": "one", "intervals": [], "mutual_loss": [{}], "unconfirmed": [{}]}, None, False,
     ("skyview_device_status", "v0.45", "one", None, True, True,
      "one lane · also loss of data between lanes · also flags with the other lane's status missing")),
    ({**_EV, "outcome": "unable_to_assess", "reason": "simultaneous_loss", "intervals": [], "mutual_loss": [{}],
      "unconfirmed": []}, None, False,
     ("skyview_device_status", "v0.45", "unable_to_assess", "simultaneous_loss", True, False,
      "can't tell — simultaneous loss between lanes · also loss of data between lanes")),
    ({**_EV, "outcome": "none", "intervals": [], "mutual_loss": [], "unconfirmed": []}, "both", True,
     ("skyview_device_status", "v0.45", "none", None, False, False, "no check found")),
    # legacy evidence (no mutual_loss key): null, never false, and a re-analysis note
    ({**_EV, "outcome": "both", "intervals": [_iv("A", 10), _iv("B", 30)]}, None, False,
     ("skyview_device_status", "legacy", "both", None, None, None,
      "both lanes (assessed by an earlier version — re-analyse to apply the current rule)")),
    ({**_EV, "outcome": "unable_to_assess", "reason": "coarse_sampling", "intervals": []}, None, False,
     ("skyview_device_status", "legacy", "unable_to_assess", "coarse_sampling", None, None,
      "can't tell — sampling too coarse (assessed by an earlier version — re-analyse to apply the current rule)")),
    # legacy both on shared rows: every A interval overlaps every B interval
    ({**_EV, "outcome": "both", "intervals": [_iv("A", 10), _iv("B", 12)]}, None, False,
     ("skyview_device_status", "legacy", "unable_to_assess", "legacy_needs_reanalysis", None, None,
      "can't tell — assessed by an earlier version — re-analyse")),
    # CAS sources
    (None, "both", True, ("cas", None, "both", None, None, None, "both lanes")),
    (None, "single", True, ("cas", None, "one", None, None, None, "one lane")),
    (None, "none", True, ("cas", None, "none", None, None, None, "no check found")),
    # neither: no CAS channel and no evidence
    (None, "none", False, (None, None, None, None, None, None, "—")),
])
def test_summary(ev, cas, recorded, want):
    s = summarize(ev, cas, recorded)
    assert tuple(s[k] for k in ("source", "rule", "outcome", "reason", "mutual_loss", "unconfirmed", "text")) == want
    assert s["ecu_alerts_recorded"] is recorded
    assert "✓" not in s["text"] and "pass" not in s["text"]


def test_every_surface_says_the_same(tmp_path, capsys):
    """Spec 01 §8.5 v0.45: the summary, the topic line, get_flight, the MCP
    flight tool, eis.flight_info and the CLI ecu output carry one wording."""
    from slingology_eis import cli, workspace as ws
    from slingology_eis.investigations.bench_namespace import Workspace
    from slingology_eis.operations import analyze_ecu, evaluate_insights
    from slingology_eis.host import _default_rules
    from slingology_eis.operations import FleetAnalysis
    fa = _analysed(recording({2: "B", 8: "A"}, flight=True))
    lane = summary_for(fa)
    # Engine 1.3.9 evidence carries no mutual_loss: presented as legacy until 1.3.10.
    assert lane["text"] == "both lanes (assessed by an earlier version — re-analyse to apply the current rule)"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    ws.save_flight_analysis(ws_dir, fa)
    info = Workspace({"ws_dir": str(ws_dir), "files_dir": str(tmp_path)}).flight_info(fa.flight_id)["lane_check"]
    assert info == view(fa)
    got = {"flight_analysis": fa.to_dict(), "lane_check": lane}
    mcp = T.shape_flight({}, got)["lane_check"]
    assert {k: v for k, v in mcp.items() if k not in ("intervals",)} == \
        {k: v for k, v in info.items() if k not in ("intervals",)}
    assert [{k: v for k, v in x.items() if k != "when"} for x in mcp["intervals"]] == info["intervals"]
    assert analyze_ecu([fa]).to_dict()["flights"][0]["lane_check_summary"] == lane
    iset = evaluate_insights(fa, FleetAnalysis(fleet_key="t", flight_ids=[fa.flight_id]), _default_rules()).to_dict()
    assert _topic_line(iset) == f"{ECU_ALERTS_NOT_RECORDED} Lane check: {lane['text']}."
    log = tmp_path / NAME
    log.write_bytes(recording({2: "B", 8: "A"}, flight=True))
    capsys.readouterr()
    assert cli.main(["ecu", "--engine", "912iS", "--logs", str(tmp_path), str(log)]) == 0
    assert f"lane check  flight={fa.flight_id}  {lane['text']}" in capsys.readouterr().out
