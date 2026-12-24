"""
Dynon SkyView recordings: EMS identity and recorded channel capabilities
(issue #5, Spec 01 v0.48 §6.5.1). Read-only evidence, computed per recording
from its native rows before the 1-second grid; nothing here changes a value,
a limit result or an analysis.

Four independent facts, never derived from one another:
- display platform and firmware (a hint from the file name, never identity);
- EMS hardware identity, with its evidence status;
- engine identity: the workspace's engine profile, which this module never
  reads or sets;
- each recording's channel capabilities.

**Identity.** Confirmed only from verified evidence associated with the
recording (a network inventory or module label). Inference rules exist but are
inactive until qualified on representative hardware recordings (WO 82684):
missing CAN data never means SV-EMS-220, and configured CAN definitions never
mean SV-EMS-221 or a live ECU. A USER_LOG_DATA file carries no identity
evidence, so a recording on its own is *undetermined*.

**Capabilities.** For each engine quantity, every native column that can carry
it, in the loader's order of preference: absent (not in the header), empty
(no entries), invalid (entries, none a number), observed but unqualified
(numbers without a qualified binding, or a CAN column that reads only zero),
usable (numbers through the loader's existing binding). Which column supplied
how many rows is recorded as the loader takes them (row by row, the first
column with a number), so mirrored CAN and conventional columns are never
counted as two sensors, and a quantity the analysis received from an
unqualified column is never called usable.
"""
from __future__ import annotations

import re
from typing import Optional

import pandas as pd

RULES_VERSION = 1
MODELS = ("SV-EMS-220", "SV-EMS-221")
STATES = ("absent", "empty", "invalid", "observed_unqualified", "usable")
_RANK = {s: i for i, s in enumerate(STATES)}

# Evidence that can confirm a model when verified and associated with the recording.
IDENTITY_KINDS = ("network_inventory", "module_label")
# Evidence that never establishes a model.
NON_IDENTITY_KINDS = ("configured_can", "display_serial", "firmware", "engine_type", "configured_slots")
# Inference rules: each needs qualification on representative hardware recordings
# for its exporter and firmware before it may fire (WO 82684). None is qualified.
INFERENCE_RULES = {
    "can_signature": {"model": "SV-EMS-221", "qualified": False},
    "thermocouple_mapping": {"model": "SV-EMS-220", "qualified": False},
}

# Quantities the loader binds (loader.DYNON_ENGINE_SOURCES), plus the
# SkyView's raw thermocouple inputs, whose physical mapping (EGT or CHT,
# which cylinder) is set by the installation and not qualified.
_THERMOCOUPLE = re.compile(r"^Thermocouple (\d+)(?: \((deg [CF])\))?$")
_UNIT = re.compile(r"\(([^()]*)\)\s*$")
_CAN = re.compile(r"\(CAN[ )]")
_STATUS = re.compile(r"STS \(CAN|STATUS \(CAN")


def _unit(column: str) -> Optional[str]:
    m = _UNIT.search(column)
    return None if m is None or m.group(1).startswith("CAN") else m.group(1)


def _entries(raw: pd.Series) -> pd.Series:
    """Cells with something in them. Missing values are tested first: pandas
    versions differ in what astype(str) makes of them."""
    return raw.notna() & (raw.where(raw.notna(), "").astype(str).str.strip() != "")


def _column(sess: pd.DataFrame, column: str, can: bool, bound: bool, st: pd.Series) -> tuple[dict, pd.Series]:
    raw = sess[column]
    entries = _entries(raw)
    num = pd.to_numeric(raw, errors="coerce")
    finite = num.notna() & (num.abs() != float("inf"))
    rec = {"column": column, "source": "can" if can else "conventional", "unit": _unit(column),
           "entries": int(entries.sum()), "finite": int(finite.sum())}
    if not rec["entries"]:
        rec["state"] = "empty"
    elif not rec["finite"]:
        rec["state"] = "invalid"
    elif can and bool((num[finite] == 0).all()):
        rec["state"], rec["reason"] = "observed_unqualified", "all_zero"
    elif not bound:
        rec["state"], rec["reason"] = "observed_unqualified", "binding_unqualified"
    else:
        rec["state"] = "usable"
    if rec["finite"]:
        times = st[finite]
        rec["first_s"], rec["last_s"] = round(float(times.iloc[0] - st.iloc[0]), 2), round(float(times.iloc[-1] - st.iloc[0]), 2)
    return rec, finite


def capabilities(sess: pd.DataFrame, sources: dict) -> dict:
    """The recording's channel capabilities from its native rows. `sources`
    is the loader's {quantity: [(column, converter), ...]}."""
    st = sess["Session Time"].astype(float).reset_index(drop=True)
    sess = sess.reset_index(drop=True)
    quantities = []
    for quantity, cols in sources.items():
        records, taken = [], pd.Series(False, index=sess.index)
        for column, _conv in cols:
            if column not in sess.columns:
                records.append({"column": column, "source": "can" if _CAN.search(column) else "conventional",
                                "unit": _unit(column), "state": "absent", "rows_used": 0})
                continue
            rec, finite = _column(sess, column, bool(_CAN.search(column)), True, st)
            # As the loader takes it: row by row, the first column with a number.
            rec["rows_used"] = int((finite & ~taken).sum())
            taken |= finite
            records.append(rec)
        # What the analysis received: the worst state among the columns that
        # supplied rows; with none, the best state seen.
        used = [r["state"] for r in records if r["rows_used"]]
        state = min(used, key=_RANK.get) if used else max((r["state"] for r in records), key=_RANK.get, default="absent")
        quantities.append({"quantity": quantity, "state": state, "rows": int(taken.sum()), "columns": records})
    for column in sess.columns:
        m = _THERMOCOUPLE.match(column)
        if m:
            rec, _ = _column(sess, column, False, False, st)
            if rec["state"] != "empty":
                rec["rows_used"] = 0
                quantities.append({"quantity": f"thermocouple_{m.group(1)}", "state": rec["state"], "rows": 0,
                                   "columns": [rec]})
    can_cols = [c for c in sess.columns if _CAN.search(c) and not _STATUS.search(c)]
    with_data = 0
    for c in can_cols:
        num = pd.to_numeric(sess[c], errors="coerce").dropna()
        with_data += bool(len(num)) and bool((num != 0).any())
    status_cols = [c for c in sess.columns if _STATUS.search(c)]
    status_text = sum(bool(_entries(sess[c]).any()) for c in status_cols)
    can = {"columns": len(can_cols), "columns_with_data": int(with_data),
           "status_columns": len(status_cols), "status_columns_with_entries": int(status_text),
           "state": "absent" if not can_cols else "recorded" if with_data else "empty"}
    return {"rules": RULES_VERSION, "rows": int(len(sess)), "quantities": quantities, "ecu_can": can}


def _resolve_module(items: list[dict]) -> dict:
    reasons, confirmed, inferred = [], set(), set()
    for e in items:
        kind, model = e.get("kind"), e.get("model")
        if kind in IDENTITY_KINDS:
            if model not in MODELS:
                reasons.append("unknown_model")
            elif not e.get("verified"):
                reasons.append("evidence_unverified")
            elif e.get("association") != "recording":
                reasons.append("association_unverified")
            else:
                confirmed.add(model)
        elif kind in INFERENCE_RULES:
            rule = INFERENCE_RULES[kind]
            if not rule["qualified"]:
                reasons.append("inference_inactive")
            elif e.get("verified"):
                inferred.add(rule["model"])
        elif kind in NON_IDENTITY_KINDS:
            reasons.append(f"{kind}_not_identity")
        else:
            reasons.append("unknown_evidence")
    if len(confirmed) > 1 or (confirmed and inferred and inferred != confirmed) or len(inferred) > 1:
        return {"model": None, "status": "conflicting", "candidates": sorted(confirmed | inferred),
                "reasons": sorted(set(reasons)) + ["contradictory_evidence"]}
    if confirmed:
        return {"model": next(iter(confirmed)), "status": "confirmed", "reasons": sorted(set(reasons))}
    if inferred:
        return {"model": next(iter(inferred)), "status": "inferred", "reasons": sorted(set(reasons))}
    return {"model": None, "status": "undetermined", "reasons": sorted(set(reasons)) or ["no_identity_evidence"]}


def resolve_identity(evidence: list[dict]) -> dict:
    """EMS identity from evidence items {kind, model?, verified?, association?,
    module?}. Each module is resolved on its own: two modules with different
    models are two identities, not a conflict."""
    modules: dict = {}
    for e in evidence or []:
        modules.setdefault(e.get("module") or "EMS", []).append(e)
    resolved = [{"module": m, **_resolve_module(items)} for m, items in sorted(modules.items())]
    if not resolved:
        resolved = [{"module": "EMS", **_resolve_module([])}]
    return {"rules": RULES_VERSION, "inference": "inactive" if not any(r["qualified"] for r in INFERENCE_RULES.values())
            else "active", "modules": resolved}


def platform(name_info: dict) -> dict:
    """The display platform. The file name gives a firmware hint only; it
    doesn't say Classic or HDX and is never EMS identity."""
    fw = name_info.get("firmware") or None
    return {"family": "SkyView", "variant": None, "variant_status": "undetermined",
            "firmware_hint": fw, "firmware_source": "file_name" if fw else None}


def evidence(sess: pd.DataFrame, sources: dict, name_info: dict) -> dict:
    """header["ems"] and header["capabilities"] for one SkyView recording."""
    return {"ems": {"platform": platform(name_info), "identity": resolve_identity([])},
            "capabilities": capabilities(sess, sources)}
