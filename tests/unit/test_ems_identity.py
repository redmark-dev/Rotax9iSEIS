"""
Issue #5 (WO 82687): SkyView EMS identity and recorded channel capabilities
(Spec 01 v0.48 §6.5.1). Synthetic logs and evidence only: these establish the
software's behaviour, not hardware qualification.
"""
import json
from pathlib import Path

import jsonschema
import pytest

from slingology_eis import dynon_ems as E
from slingology_eis import loader as L

from .test_dynon_loader import COLS, NAME, _analysed, _csv, _flight, _session
from .test_server import _flying_log_bytes

SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "contract/schema/flight_analysis.schema.json").read_text())
CAN_ENGINE = [c for c in COLS if "(CAN" in c and "STS" not in c and "STATUS" not in c]


def inventory(model, module=None, verified=True, association="recording", kind="network_inventory"):
    return {"kind": kind, "model": model, "verified": verified, "association": association,
            **({"module": module} if module else {})}


def only(identity):
    [m] = identity["modules"]
    return m


# ── Identity ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("model", E.MODELS)
@pytest.mark.parametrize("kind", E.IDENTITY_KINDS)
def test_verified_recording_evidence_confirms_either_model(model, kind):
    m = only(E.resolve_identity([inventory(model, kind=kind)]))
    assert (m["model"], m["status"]) == (model, "confirmed")


@pytest.mark.parametrize("item, reason", [
    (inventory("SV-EMS-221", association="aircraft"), "association_unverified"),   # an aircraft inventory, not this recording
    (inventory("SV-EMS-221", association="none"), "association_unverified"),
    (inventory("SV-EMS-220", verified=False), "evidence_unverified"),
    (inventory("SV-EMS-999"), "unknown_model"),
    ({"kind": "configured_can", "model": "SV-EMS-221", "verified": True, "association": "recording"},
     "configured_can_not_identity"),
    ({"kind": "display_serial", "verified": True, "association": "recording"}, "display_serial_not_identity"),
    ({"kind": "engine_type", "verified": True, "association": "recording"}, "engine_type_not_identity"),
])
def test_what_does_not_confirm_a_model(item, reason):
    m = only(E.resolve_identity([item]))
    assert (m["model"], m["status"]) == (None, "undetermined") and reason in m["reasons"]


def test_no_evidence_is_undetermined_and_inference_is_inactive():
    got = E.resolve_identity([])
    assert got["inference"] == "inactive" and only(got) == {
        "module": "EMS", "model": None, "status": "undetermined", "reasons": ["no_identity_evidence"]}
    assert not any(r["qualified"] for r in E.INFERENCE_RULES.values())


@pytest.mark.parametrize("kind", list(E.INFERENCE_RULES))
def test_inference_rules_never_fire_until_qualified(kind):
    m = only(E.resolve_identity([{"kind": kind, "verified": True, "association": "recording"}]))
    assert (m["model"], m["status"]) == (None, "undetermined") and m["reasons"] == ["inference_inactive"]


def test_a_qualified_rule_infers_and_never_overrides_a_confirmation(monkeypatch):
    monkeypatch.setitem(E.INFERENCE_RULES, "can_signature", {"model": "SV-EMS-221", "qualified": True})
    sig = {"kind": "can_signature", "verified": True, "association": "recording"}
    assert E.resolve_identity([sig])["inference"] == "active"
    m = only(E.resolve_identity([sig]))
    assert (m["model"], m["status"]) == ("SV-EMS-221", "inferred")
    m = only(E.resolve_identity([sig, inventory("SV-EMS-220")]))
    assert (m["model"], m["status"], m["candidates"]) == (None, "conflicting", list(E.MODELS))
    assert only(E.resolve_identity([sig, inventory("SV-EMS-221")]))["status"] == "confirmed"


def test_contradictory_evidence_for_one_module_is_conflicting_with_its_reasons():
    m = only(E.resolve_identity([inventory("SV-EMS-220"), inventory("SV-EMS-221", kind="module_label")]))
    assert (m["model"], m["status"]) == (None, "conflicting") and m["candidates"] == list(E.MODELS)
    assert "contradictory_evidence" in m["reasons"]


def test_two_modules_are_two_identities_not_a_conflict():
    got = E.resolve_identity([inventory("SV-EMS-220", "EMS 1"), inventory("SV-EMS-221", "EMS 2")])
    assert [(m["module"], m["model"], m["status"]) for m in got["modules"]] == [
        ("EMS 1", "SV-EMS-220", "confirmed"), ("EMS 2", "SV-EMS-221", "confirmed")]


# ── Capabilities, through the loader ─────────────────────────────────────────

def _drop(data: bytes, columns) -> bytes:
    """The same log with whole columns removed from header and rows."""
    lines = data.decode().split("\r\n")
    head = lines[0].split(",")
    keep = [i for i, c in enumerate(head) if c not in set(columns)]
    return "\r\n".join(",".join(line.split(",")[i] for i in keep) if line else line for line in lines).encode()


def _caps(data, name=NAME):
    fa = _analysed(data, name)
    jsonschema.validate(fa.to_dict(), SCHEMA)
    return fa, {q["quantity"]: q for q in fa.header["capabilities"]["quantities"]}


def test_a_recording_alone_is_undetermined_and_mirrored_columns_count_once():
    fa, q = _caps(_csv(_flight()))
    assert only(fa.header["ems"]["identity"])["status"] == "undetermined"
    assert fa.header["ems"]["platform"] == {"family": "SkyView", "variant": None, "variant_status": "undetermined",
                                            "firmware_hint": "17.6.0.30385", "firmware_source": "file_name"}
    rpm = q["rpm"]
    used = {c["column"]: c["rows_used"] for c in rpm["columns"]}
    assert rpm["state"] == "usable" and used["TACH (CAN)"] == rpm["rows"] and used["RPM L"] == 0
    assert sum(used.values()) == rpm["rows"] == fa.header["capabilities"]["rows"]
    assert fa.header["capabilities"]["ecu_can"]["state"] == "recorded"
    # The synthetic status columns are blank: counted as columns, never as entries.
    assert fa.header["capabilities"]["ecu_can"]["status_columns"] == 9
    assert fa.header["capabilities"]["ecu_can"]["status_columns_with_entries"] == 0


def test_status_entries_are_counted():
    fa = _analysed(_csv(_session(20, values=lambda i, st: {"A DEVICE STS (CAN 1508)": "00080001"})))
    assert fa.header["capabilities"]["ecu_can"]["status_columns_with_entries"] == 1


def test_missing_can_is_not_ems_220_and_conventional_sensors_stay_usable():
    fa, q = _caps(_drop(_csv(_flight()), CAN_ENGINE))
    assert only(fa.header["ems"]["identity"])["status"] == "undetermined"
    assert fa.header["capabilities"]["ecu_can"]["state"] == "absent"
    assert all(c["state"] == "absent" for c in q["egt1_f"]["columns"]) and q["egt1_f"]["state"] == "absent"
    for name, column in (("rpm", "RPM L"), ("oil_temp_f", "Oil Temp (deg C)"), ("oil_press_psi", "Oil Pressure (PSI)"),
                         ("fuel_press_psi", "Fuel Pressure (PSI)")):
        got = {c["column"]: c for c in q[name]["columns"]}
        assert q[name]["state"] == "usable" and got[column]["rows_used"] == q[name]["rows"] > 0, name
    assert fa.metrics, "the analysis still runs"


def test_empty_invalid_and_zero_can_columns():
    def values(i, _st):
        return {"EGT 1 (CAN)": None, "EGT 2 (CAN)": "---", "EGT 3 (CAN)": 0, "OIL TEMP (CAN)": None, "TACH (CAN)": None}
    fa, q = _caps(_csv(_session(40, values=values)))
    state = lambda n: q[n]["columns"][0]["state"]                                                   # noqa: E731
    assert (state("egt1_f"), state("egt2_f"), state("egt3_f")) == ("empty", "invalid", "observed_unqualified")
    assert q["egt3_f"]["columns"][0]["reason"] == "all_zero" and q["egt3_f"]["state"] == "observed_unqualified"
    # The loader still takes the zeros (unchanged analysis); the record says so rather than calling them usable.
    assert q["egt3_f"]["columns"][0]["rows_used"] == 40
    oil = {c["column"]: c for c in q["oil_temp_f"]["columns"]}
    assert oil["OIL TEMP (CAN)"]["state"] == "empty" and oil["Oil Temp (deg C)"]["rows_used"] == 40
    assert q["egt1_f"]["rows"] == 0 and q["egt1_f"]["state"] == "empty"   # missing is never zero


def test_raw_thermocouples_are_readings_without_a_qualified_binding():
    fa, q = _caps(_csv(_session(30, values=lambda i, st: {"Thermocouple 3 (deg C)": 180})))
    assert q["thermocouple_3"]["state"] == "observed_unqualified"
    assert q["thermocouple_3"]["columns"][0]["reason"] == "binding_unqualified"
    assert "thermocouple_4" not in q          # an empty input isn't listed


def test_each_recording_and_aircraft_has_its_own_capabilities():
    one = _session(40, anchor="2026-12-12 13:00:00")
    two = _session(40, anchor="2026-12-12 15:00:00", values=lambda i, st: {"EGT 1 (CAN)": None})
    data = _csv(one, two)
    a, b = (L.load_log_bytes(data, f"{NAME}#s{k:02d}")[1].raw["ems_evidence"]["capabilities"] for k in (1, 2))
    egt = lambda c: next(q for q in c["quantities"] if q["quantity"] == "egt1_f")["state"]   # noqa: E731
    assert (egt(a), egt(b)) == ("usable", "empty")
    other = NAME.replace("N000DY", "N000ZZ").replace("SN00001", "SN00002").replace("17.6.0.30385", "16.7.8")
    assert L.load_log_bytes(_csv(one), other)[1].raw["ems_evidence"]["ems"]["platform"]["firmware_hint"] == "16.7.8"


def test_garmin_has_no_dynon_evidence():
    from slingology_eis.limits import load_engine_config
    from slingology_eis.operations import analyze_flight
    fa = analyze_flight(_flying_log_bytes(), "log_20260101_120000_TEST.csv", load_engine_config("912iS"), "912iS")
    assert "ems" not in fa.header and "capabilities" not in fa.header


def test_an_analysis_from_before_issue_5_loads_and_validates_unchanged():
    from slingology_eis.host import _dataclass_from_dict
    from slingology_eis.operations import FlightAnalysis
    legacy = _analysed(_csv(_flight())).to_dict()
    del legacy["header"]["ems"], legacy["header"]["capabilities"]
    jsonschema.validate(legacy, SCHEMA)
    assert "ems" not in _dataclass_from_dict(FlightAnalysis, legacy).header


def test_the_evidence_changes_no_analytical_result():
    """Everything else in the analysis is as without the evidence."""
    import slingology_eis.loader as loader
    data = _csv(_flight())
    with_it = _analysed(data).to_dict()
    real = loader._dynon_evidence
    try:
        loader._dynon_evidence = lambda sess, names: {}
        without = _analysed(data).to_dict()
    finally:
        loader._dynon_evidence = real
    for k in ("ems", "capabilities"):
        del with_it["header"][k]
    assert with_it == without
