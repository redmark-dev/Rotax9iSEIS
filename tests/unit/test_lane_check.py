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
    # C3: every fresh analysis writes both v0.45 lists.
    assert fa.lane_check_evidence["mutual_loss"] == [] and fa.lane_check_evidence["unconfirmed"] == []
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


def test_the_contract_names_every_reason_and_no_other():
    """Gemini I-03 (issue #33): the reasons are a closed list, the same in the
    engine, the schemas and web/src/types/contract.ts. A stored reason this
    version doesn't know is still worded, never an error."""
    import re
    from slingology_eis import lane_check as lc
    stored = set(re.findall(r'unable\("(\w+)"\)', Path(lc.__file__).read_text()))

    def enum(schema):
        text = Path(f"contract/schema/{schema}.schema.json").read_text()
        return set(json.loads(re.search(r'"reason": \{ "enum": (\[[^\]]*"no_decoder"[^\]]*\])', text)[1]))
    assert set(lc._REASON_TEXT) == stored | {"legacy_needs_reanalysis"}
    assert enum("ecu_analysis") == set(lc._REASON_TEXT) | {None}
    assert enum("flight_analysis") == stored
    web = re.search(r"export type LaneReason = ([^;]+);", Path("web/src/types/contract.ts").read_text())[1]
    assert set(re.findall(r'"(\w+)"', web)) == stored
    later = summarize({**_EV, "outcome": "unable_to_assess", "reason": "a_later_one", "intervals": []}, None, False)
    assert later["text"].startswith("can't tell — insufficient data")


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
    assert lane["rule"] == "v0.45" and lane["text"] == "both lanes"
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



# ── Spec 01 §8.6.1 v0.45 (issue #31, CR-002): test matrix L1–L34 ────────────
# EIS-Engineering workstreams/issue-031/test-matrix.md (design D2). Rows are
# edited on the loaded frame, as in the design's evidence script d2_cases.py,
# and each expectation is its "D2" column (A[10.06+5] = lane A off from
# 10.06 s for 5 s; M = mutual loss; UB/UA = unconfirmed, reported by B/A).

_SET, _CLR, _NAN = 0x00080001, 0x00000001, float("nan")
_P = load_engine_config("912iS")


def _rows(cadence=1):
    return dynon_lane_rows(recording({}, cadence), NAME)


def _put(rows, span, a=None, b=None):
    v = {"set": _SET, "clear": _CLR, "missing": _NAN}
    for i in rows.index[(rows.elapsed_s >= span[0]) & (rows.elapsed_s < span[1])]:
        if a:
            rows.loc[i, "A"] = v[a]
        if b:
            rows.loc[i, "B"] = v[b]
    return rows


def _a_off(r, s): return _put(r, s, a="clear", b="set")     # B reports no data from A
def _b_off(r, s): return _put(r, s, a="set", b="clear")
def _mutual(r, s): return _put(r, s, a="set", b="set")


def _short(ev):
    iv = "".join(f"{x['lane_off']}[{x['elapsed_s']:.2f}+{x['duration_s']:g}]" for x in ev["intervals"])
    ml = "".join(f"M[{x['elapsed_s']:.2f}+{x['duration_s']:g}]" for x in ev["mutual_loss"])
    un = "".join(f"U{x['reported_by']}[{x['elapsed_s']:.2f}+{x['duration_s']:g}]" for x in ev["unconfirmed"])
    return f"{ev['outcome']}{'/' + ev['reason'] if ev.get('reason') else ''} {iv or '-'} {ml} {un}".strip()


_NOPROFILE = {k: v for k, v in _P.items() if k != "ecu_status"}
MATRIX = [
    ("L1", lambda r: _b_off(_a_off(r, (10, 15)), (23, 28)), {}, "both A[10.06+5]B[23.06+5]"),
    ("L2", lambda r: _a_off(_b_off(r, (10, 15)), (23, 28)), {}, "both B[10.06+5]A[23.06+5]"),
    ("L3", lambda r: _b_off(_a_off(r, (10, 15)), (15, 20)), {}, "both A[10.06+5]B[15.06+5]"),
    ("L4", lambda r: _mutual(r, (10, 15)), {}, "unable_to_assess/simultaneous_loss - M[10.06+5]"),
    ("L5", lambda r: _mutual(r, (10, 11)), {}, "unable_to_assess/simultaneous_loss - M[10.06+1]"),
    ("L6", lambda r: _b_off(_mutual(_a_off(r, (10, 12)), (12, 15)), (15, 17)), {},
     "both A[10.06+2]B[15.06+2] M[12.06+3]"),
    ("L7", lambda r: _mutual(_a_off(r, (10, 15)), (30, 33)), {}, "one A[10.06+5] M[30.06+3]"),
    ("L8", lambda r: _mutual(_b_off(_a_off(r, (10, 15)), (23, 28)), (40, 42)), {},
     "both A[10.06+5]B[23.06+5] M[40.06+2]"),
    ("L9", lambda r: _a_off(r, (10, 15)), {}, "one A[10.06+5]"),
    ("L10", lambda r: _a_off(_a_off(r, (10, 15)), (25, 30)), {}, "one A[10.06+5]A[25.06+5]"),
    ("L11", lambda r: r, {}, "none -"),
    ("L12", lambda r: _mutual(r, (45, 50)), {"takeoff": 40}, "none -"),
    ("L14", lambda r: _b_off(_a_off(r, (10, 11)), (25, 26)), {"cadence": 5}, "both A[10.06+5]B[25.06+5]"),
    ("L15", lambda r: _mutual(r, (10, 11)), {"cadence": 5}, "unable_to_assess/simultaneous_loss - M[10.06+5]"),
    ("L16", lambda r: _a_off(r, (10, 11)), {"cadence": 5}, "unable_to_assess/coarse_sampling A[10.06+5]"),
    ("L17", lambda r: _put(_b_off(_a_off(r, (10, 15)), (23, 28)), (18, 20), a="missing"), {},
     "both A[10.06+5]B[23.06+5]"),
    ("L18", lambda r: _put(r, (10, 15), a="missing", b="set"), {},
     "unable_to_assess/status_unavailable -  UB[10.06+5]"),
    ("L18b", lambda r: _put(r, (10, 15), a="set", b="missing"), {},
     "unable_to_assess/status_unavailable -  UA[10.06+5]"),
    ("L19", lambda r: _put(_mutual(r, (10, 12)), (12, 15), a="missing", b="set"), {},
     "unable_to_assess/simultaneous_loss - M[10.06+2] UB[12.06+3]"),
    ("L20", lambda r: _a_off(r, (10, 15)), {"drop": ("A",)}, "unable_to_assess/status_unavailable -  UB[10.06+5]"),
    ("L21", lambda r: r, {"drop": ("A", "B")}, "unable_to_assess/no_status_channels -"),
    ("L22", lambda r: _a_off(r, (10, 15)), {"profile": _NOPROFILE}, "unable_to_assess/no_decoder -"),
    ("L23", lambda r: _b_off(_a_off(r, (10, 15)), (23, 28)), {"takeoff": None}, "both A[10.06+5]B[23.06+5]"),
    ("L24", lambda r: _mutual(r, (10, 15)), {"takeoff": None}, "unable_to_assess/simultaneous_loss - M[10.06+5]"),
    ("L26", lambda r: _mutual(_mutual(r, (10, 12)), (14, 16)), {}, "unable_to_assess/simultaneous_loss - M[10.06+6]"),
    ("L27", lambda r: _a_off(_mutual(_a_off(r, (10, 12)), (12, 13)), (13, 15)), {},
     "one A[10.06+2]A[13.06+2] M[12.06+1]"),
    ("L29", lambda r: _put(_put(r, (10, 15), a="missing", b="set"), (23, 28), a="set", b="missing"), {},
     "unable_to_assess/status_unavailable -  UB[10.06+5]UA[23.06+5]"),
    ("L29b", lambda r: _a_off(_put(_put(r, (10, 15), a="missing", b="set"), (23, 28), a="set", b="missing"), (35, 40)),
     {}, "unable_to_assess/status_unavailable A[35.06+5]  UB[10.06+5]UA[23.06+5]"),
    ("L30a", lambda r: _mutual(_mutual(r, (10, 10.2)), (13, 13.2)), {"cadence": 0.25},
     "unable_to_assess/simultaneous_loss - M[10.06+3.25]"),
    ("L30b", lambda r: _mutual(_mutual(r, (10, 10.2)), (13.25, 13.45)), {"cadence": 0.25},
     "unable_to_assess/simultaneous_loss - M[10.06+0.25]M[13.31+0.25]"),
    ("L30c", lambda r: _mutual(_mutual(_mutual(r, (10, 11)), (13, 14)), (17, 18)), {},
     "unable_to_assess/simultaneous_loss - M[10.06+4]M[17.06+1]"),
    ("L31", lambda r: _a_off(_mutual(_a_off(r, (10, 11)), (12, 13)), (14, 15)), {},
     "one A[10.06+1]A[14.06+1] M[12.06+1]"),
    ("L32", lambda r: _mutual(r, (15, 16)), {"takeoff": 15.5}, "unable_to_assess/simultaneous_loss - M[15.06+0.44]"),
    ("L32b", lambda r: _a_off(r, (15, 16)), {"takeoff": 15.5}, "one A[15.06+0.44]"),
]


def _case(build, cadence=1, takeoff=60, profile=_P, drop=()):
    rows, origin = _rows(cadence)
    rows = build(rows).drop(columns=list(drop))
    return detect(rows, origin, profile, takeoff)


@pytest.mark.parametrize("label,build,kw,want", MATRIX, ids=[m[0] for m in MATRIX])
def test_matrix(label, build, kw, want):
    ev = _case(build, **kw)
    assert _short(ev) == want
    # Only lane-off intervals carry in_runup_band; mutual items no reporter; key order fixed.
    for x in ev["intervals"]:
        assert list(x) == ["lane_off", "reported_by", "start_utc", "elapsed_s", "duration_s", "rows",
                           "rpm_median", "in_runup_band"]
    for x in ev["mutual_loss"]:
        assert list(x) == ["start_utc", "elapsed_s", "duration_s", "rows", "rpm_median"]
    for x in ev["unconfirmed"]:
        assert list(x) == ["reported_by", "start_utc", "elapsed_s", "duration_s", "rows", "rpm_median"]
    # C1: every result validates against the contract.
    schema = json.loads(Path("contract/schema/flight_analysis.schema.json").read_text())
    jsonschema.validate(ev, schema["properties"]["lane_check_evidence"])


def test_unconfirmed_both_lanes_is_never_both():
    """ID-01: no row has both words, so nothing confirms a lane off (L29)."""
    ev = _case(MATRIX[[m[0] for m in MATRIX].index("L29")][1])
    assert ev["outcome"] != "both" and ev["intervals"] == []


def test_inferred_clock_on_every_class():
    """L28 extended: an inferred clock leaves start_utc null on every interval class."""
    rows, _ = _rows()
    rows = _put(_mutual(_a_off(rows, (10, 12)), (20, 22)), (30, 32), a="missing", b="set")
    ev = detect(rows, None, _P, 60)
    items = ev["intervals"] + ev["mutual_loss"] + ev["unconfirmed"]
    assert len(items) == 3 and all(x["start_utc"] is None for x in items)


def test_contract_legacy_and_unknown_fields():
    """C1: unknown item fields are rejected. C2: a stored pre-1.3.10 analysis
    (no mutual_loss / unconfirmed) validates, loads and presents as legacy."""
    from slingology_eis.host import _dataclass_from_dict
    from slingology_eis.operations import FlightAnalysis
    schema = json.loads(Path("contract/schema/flight_analysis.schema.json").read_text())
    fa = _analysed(recording({2: "B", 8: "A"}, flight=True)).to_dict()
    bad = json.loads(json.dumps(fa))
    bad["lane_check_evidence"]["mutual_loss"] = [{"start_utc": None, "elapsed_s": 1, "duration_s": 1, "rows": 1,
                                                  "rpm_median": 1, "lane_off": "A"}]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, schema)
    legacy = json.loads(json.dumps(fa))
    for key in ("mutual_loss", "unconfirmed"):
        del legacy["lane_check_evidence"][key]
    jsonschema.validate(legacy, schema)
    loaded = _dataclass_from_dict(FlightAnalysis, legacy)
    s = summary_for(loaded)
    assert (s["rule"], s["mutual_loss"], s["unconfirmed"]) == ("legacy", None, None)
    assert s["text"] == "both lanes (assessed by an earlier version — re-analyse to apply the current rule)"


def _with_words(data, edits):
    """Rewrite status words in a recording: {row: (a, b)} with "set", "clear" or "" (missing)."""
    lines = data.decode().split("\n")
    header = next(i for i, l in enumerate(lines) if DEVICE_WORDS["A"] in l)
    word = {"set": "00080001", "clear": "00000001", "": ""}
    for row, (a, b) in edits.items():
        fields = lines[header + 1 + row].split(",")
        fields[COLS.index(DEVICE_WORDS["A"])] = word[a]
        fields[COLS.index(DEVICE_WORDS["B"])] = word[b]
        lines[header + 1 + row] = ",".join(fields)
    return "\n".join(lines).encode()


def test_transport_v045(registry_server):
    """Every engine row runs in every host (Spec 04): partial overlap (L6) and
    an unconfirmed flag (L18) give the same evidence and summary in-process,
    over HTTP and under Pyodide."""
    def call(op, **params):
        reply = rpc(registry_server, op, params)
        assert reply["ok"], reply
        return reply["result"]

    call("create_workspace", name="Synthetic", engine_model="912iS")
    overlap = recording({2: "B", 3: "B", 4: "AB", 5: "AB", 6: "A", 7: "A"}, flight=True)
    missing = _with_words(recording(flight=True), {2: ("", "set"), 3: ("", "set")})
    for data, outcome, reason, other in ((overlap, "both", None, "mutual_loss"),
                                         (missing, "unable_to_assess", "status_unavailable", "unconfirmed")):
        fa = _analysed(data)
        ev = fa.lane_check_evidence
        assert (ev["outcome"], ev.get("reason")) == (outcome, reason)
        assert len(ev[other]) == 1
        res = call("import_files", files=[dict(filename=NAME, content_base64=base64.b64encode(data).decode())])
        fid = res["results"][0]["flight_id"]
        got = call("get_flight", flight_id=fid)
        assert got["flight_analysis"]["lane_check_evidence"] == ev
        assert got["lane_check"] == summary_for(fa)
        assert _topic_line(got["insight_set"]).endswith(f"Lane check: {got['lane_check']['text']}.")


# ── Presentation parity (test matrix §2, L33/L33b/L34) ──────────────────────

_NOT_RECORDED = "This log doesn't record ENGINE ECU alerts, so in-flight ECU alerts can't be assessed."
_LEGACY_BOTH = {"source": "skyview_device_status", "outcome": "both", "recording_interval_s": 1,
                "intervals": [_iv("A", 10), _iv("B", 23)]}
_LEGACY_SHARED = dict(_LEGACY_BOTH, intervals=[_iv("A", 10), _iv("B", 10)])
_BY = {m[0]: m for m in MATRIX}


def _ev(label):
    _, build, kw, _ = _BY[label]
    return _case(build, **kw)


PARITY = [
    # label, evidence (callable), CAS (ecu_lane_check, recorded), lane text, ECU part
    ("L1", lambda: _ev("L1"), ("none", False), "both lanes", _NOT_RECORDED),
    ("L4", lambda: _ev("L4"), ("none", False), "can't tell — simultaneous loss between lanes · also loss of data between lanes",
     _NOT_RECORDED),
    ("L6", lambda: _ev("L6"), ("none", False), "both lanes · also loss of data between lanes", _NOT_RECORDED),
    ("L7", lambda: _ev("L7"), ("none", False), "one lane · also loss of data between lanes", _NOT_RECORDED),
    ("L9", lambda: _ev("L9"), ("none", False), "one lane", _NOT_RECORDED),
    ("L11", lambda: _ev("L11"), ("none", False), "no check found", _NOT_RECORDED),
    ("L16", lambda: _ev("L16"), ("none", False), "can't tell — sampling too coarse", _NOT_RECORDED),
    ("L18", lambda: _ev("L18"), ("none", False),
     "can't tell — missing status or gaps · also flags with the other lane's status missing", _NOT_RECORDED),
    ("L21", lambda: _ev("L21"), ("none", False), "can't tell — no device status channels", _NOT_RECORDED),
    ("L24", lambda: _ev("L24"), ("none", False), "can't tell — simultaneous loss between lanes · also loss of data between lanes",
     _NOT_RECORDED),
    ("L29", lambda: _ev("L29"), ("none", False),
     "can't tell — missing status or gaps · also flags with the other lane's status missing", _NOT_RECORDED),
    ("L33", lambda: _LEGACY_BOTH, ("none", False),
     "both lanes (assessed by an earlier version — re-analyse to apply the current rule)", _NOT_RECORDED),
    ("L33b", lambda: _LEGACY_SHARED, ("none", False), "can't tell — assessed by an earlier version — re-analyse",
     _NOT_RECORDED),
    ("G3X CAS paired", lambda: None, ("both", True), "both lanes", "No ENGINE ECU alerts this flight."),
    ("G3X CAS single", lambda: None, ("single", True), "one lane", "No ENGINE ECU alerts this flight."),
    ("G3X CAS none", lambda: None, ("none", True), "no check found", "No ENGINE ECU alerts this flight."),
    ("G3X no CAS", lambda: None, ("none", False), "—", _NOT_RECORDED),
]


@pytest.mark.parametrize("label,evidence,cas,text,ecu_part", PARITY, ids=[p[0] for p in PARITY])
def test_presentation_parity(label, evidence, cas, text, ecu_part, tmp_path):
    """L34: one lane_check on every surface — summary, topic line, get_flight
    (as the host builds it), MCP flight_get, eis.flight_info; no tick, no pass."""
    from slingology_eis import topics, workspace as ws
    from slingology_eis.investigations.bench_namespace import Workspace
    fa = _analysed(recording({}, flight=True))
    fa.lane_check_evidence = evidence()
    fa.ecu_lane_check = cas[0]
    fa.ecu_runs = []
    fa.metrics["cas_engine_ecu_events"] = ({"id": "cas_engine_ecu_events", "value": 0} if cas[1] else
                                           {"id": "cas_engine_ecu_events", "value": None, "missing": "CHANNEL_MISSING"})
    lane = summary_for(fa)
    assert lane["text"] == text and lane["ecu_alerts_recorded"] is cas[1]
    if label.startswith("L33"):
        assert (lane["rule"], lane["mutual_loss"], lane["unconfirmed"]) == ("legacy", None, None)
    line = topics.engine_ecu_inflight(fa.ecu_runs, summary=lane)["analysis"]
    assert line == f"{ecu_part} Lane check: {text}."
    got = {"flight_analysis": fa.to_dict(), "lane_check": lane}
    mcp = T.shape_flight({}, got)["lane_check"]
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    ws.save_flight_analysis(ws_dir, fa)
    info = Workspace({"ws_dir": str(ws_dir), "files_dir": str(tmp_path)}).flight_info(fa.flight_id)["lane_check"]
    strip = lambda v: {k: ([{kk: vv for kk, vv in x.items() if kk != "when"} for x in val] if isinstance(val, list) else val)
                       for k, val in v.items()}
    assert strip(mcp) == info == view(fa)
    assert {k: info[k] for k in lane} == lane
    for out in (line, json.dumps(mcp, ensure_ascii=False)):
        assert "✓" not in out and "passed" not in out
