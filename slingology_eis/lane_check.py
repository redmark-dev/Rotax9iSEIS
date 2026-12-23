"""Spec 01 §8.6.1. Retrospective evidence only. No CAS events or pass/fail."""
from __future__ import annotations

import pandas as pd

from .loader import native_sampling

OPPOSITE_DATA_LOST = 1 << 19


def detect(rows, origin, profile, takeoff):
    """Spec 01 §8.6.1 (v0.45, issue #31). Bit 19 is documented as *no data
    from the opposite lane*; reading a lane as switched off is an inference
    that needs bit 19 in exactly one word with both words valid. Each row in
    context is classed exclusive (per lane), mutual loss, unconfirmed (per
    reporter), clear or invalid; contiguous rows of one class form an
    interval, and only lane-off (exclusive) intervals count."""
    times = rows.elapsed_s
    cadence, _ = native_sampling(times)
    intervals, mutual, unconfirmed = [], [], []
    # v0.45: every fresh analysis writes both lists, possibly empty.
    result = dict(source="skyview_device_status", recording_interval_s=cadence, intervals=intervals,
                  mutual_loss=mutual, unconfirmed=unconfirmed)

    def unable(reason):
        return dict(result, outcome="unable_to_assess", reason=reason)

    if profile.get("ecu_status") != "rotax_is":
        return unable("no_decoder")
    if not {"A", "B"} & set(rows):
        return unable("no_status_channels")
    limits = profile["phase_detection"]
    stationary = (rows.gs < 2).where(rows.gs.notna(), rows.ias < 20)
    eligible = stationary & (rows.rpm > limits["idle_rpm_min"])
    if takeoff is not None:
        eligible &= times < takeoff
    if not eligible.any():
        return unable("no_stationary_run")
    step = cadence or 0.0
    # Never bridge missing samples, invalid words or changes of context.
    gap = times.diff().gt(max(step * 1.5, step + 0.05))
    incomplete = bool((gap & (eligible | eligible.shift(fill_value=False))).any())
    absent = pd.Series(float("nan"), index=rows.index)
    words = {lane: rows[lane] if lane in rows else absent for lane in ("A", "B")}
    if "A" not in rows or "B" not in rows:
        incomplete = True
    valid = {lane: eligible & w.notna() for lane, w in words.items()}
    incomplete |= any(bool((eligible & ~valid[lane]).any()) for lane in ("A", "B") if lane in rows)
    flagged = {lane: valid[lane] & ((w.fillna(0).astype("int64") & OPPOSITE_DATA_LOST) != 0)
               for lane, w in words.items()}
    both_valid = valid["A"] & valid["B"]
    fa, fb = flagged["A"], flagged["B"]
    # Row classes: lane B off (A reports), lane A off (B reports), mutual loss, unconfirmed.
    LANE_B_OFF, LANE_A_OFF, MUTUAL, UNCONFIRMED = 1, 2, 3, 4
    cls = pd.Series(0, index=rows.index)
    cls[both_valid & fa & ~fb] = LANE_B_OFF
    cls[both_valid & fb & ~fa] = LANE_A_OFF
    cls[(fa & ~valid["B"]) | (fb & ~valid["A"])] = UNCONFIRMED
    cls[fa & fb] = MUTUAL
    active = cls != 0

    def runs(mask, own_valid, kind):
        # An interval never extends or merges across a gap, a row whose own
        # word(s) are missing, or a row of another active class; a merge also
        # needs the time from the end of the last row's nominal coverage to
        # the next start to be under 3 s.
        segment = (gap | ~own_valid | (active & (cls != kind))).cumsum()
        indices = rows.index[mask]
        if not len(indices):
            return []
        stamps = times.loc[indices]
        starts = segment.loc[indices].diff().ne(0) | ((indices.to_series().diff() > 1) &
                                                       ((stamps.diff() - step).round(6) >= 3))
        out = []
        for _, run in rows.loc[indices].groupby(starts.cumsum()):
            start, last = float(run.elapsed_s.iloc[0]), float(run.elapsed_s.iloc[-1])
            rpm = float(run.rpm.median())
            end = last + step
            if run.index[-1] + 1 < len(times):
                end = min(end, float(times.iloc[run.index[-1] + 1]))
            if takeoff is not None:
                end = min(end, takeoff)
            out.append(dict(start_utc=(origin + pd.Timedelta(seconds=start)).isoformat() + "Z" if origin is not None else None,
                            elapsed_s=start, duration_s=round(end - start, 6), rows=len(run), rpm_median=rpm,
                            in_runup_band=limits["runup_rpm_min"] <= rpm <= limits["runup_rpm_max"]))
        return out

    for kind, reporter, off in ((LANE_A_OFF, "B", "A"), (LANE_B_OFF, "A", "B")):
        intervals += [dict(lane_off=off, reported_by=reporter, **r) for r in runs(cls == kind, both_valid, kind)]
    for reporter in ("B", "A"):
        for r in runs((cls == UNCONFIRMED) & flagged[reporter], valid[reporter], UNCONFIRMED):
            r.pop("in_runup_band")
            unconfirmed.append(dict(reported_by=reporter, **r))
    for r in runs(cls == MUTUAL, both_valid, MUTUAL):
        r.pop("in_runup_band")
        mutual.append(r)
    intervals.sort(key=lambda r: r["elapsed_s"])
    if len({r["lane_off"] for r in intervals}) == 2:
        return dict(result, outcome="both")
    if mutual and not intervals:
        return unable("simultaneous_loss")
    if cadence is None or cadence > 1:
        return unable("coarse_sampling")
    if incomplete:
        return unable("status_unavailable")
    if intervals:
        return dict(result, outcome="one")
    if takeoff is None:
        return unable("no_takeoff")
    coverage = (times.shift(-1) - times).fillna(step).clip(upper=step)
    if coverage[eligible].sum() < 30 - 1e-6:
        return unable("no_stationary_run")
    return dict(result, outcome="none")


# ── Spec 01 §8.5 / §8.6.1 (v0.45, issue #31): one summary, built on read ──
# The only place the lane-check result becomes words. The ECU topic line,
# get_flight, the Flight page, Claude Desktop's flight tool, the bench and
# the CLI all read it, so no surface can say something another doesn't.

_OUTCOME_TEXT = {"both": "both lanes", "one": "one lane", "none": "no check found"}
_REASON_TEXT = {
    "no_status_channels": "no device status channels", "no_decoder": "no supported decoder",
    "coarse_sampling": "sampling too coarse", "status_unavailable": "missing status or gaps",
    "no_stationary_run": "insufficient stationary running", "no_takeoff": "no takeoff recorded",
    "simultaneous_loss": "simultaneous loss between lanes",
    "legacy_needs_reanalysis": "assessed by an earlier version — re-analyse",
}
_CAS_OUTCOME = {"both": "both", "single": "one", "none": "none"}
LEGACY_NOTE = "assessed by an earlier version — re-analyse to apply the current rule"
MUTUAL_NOTE = "also loss of data between lanes"
UNCONFIRMED_NOTE = "also flags with the other lane's status missing"


def _overlaps(a: dict, b: dict) -> bool:
    return a["elapsed_s"] < b["elapsed_s"] + b["duration_s"] and b["elapsed_s"] < a["elapsed_s"] + a["duration_s"]


def summarize(evidence: dict | None, ecu_lane_check: str | None, ecu_alerts_recorded: bool) -> dict:
    """Spec 01 §8.6.1 v0.45. `evidence` is lane_check_evidence (SkyView) or
    None; `ecu_lane_check` the CAS result; `ecu_alerts_recorded` whether the
    log has a CAS alert channel at all."""
    out = {"source": None, "rule": None, "outcome": None, "reason": None, "mutual_loss": None,
           "unconfirmed": None, "ecu_alerts_recorded": bool(ecu_alerts_recorded), "text": "—"}
    if evidence:
        legacy = "mutual_loss" not in evidence
        outcome, reason = evidence["outcome"], evidence.get("reason")
        if legacy and outcome == "both":
            a = [x for x in evidence.get("intervals") or [] if x["lane_off"] == "A"]
            b = [x for x in evidence.get("intervals") or [] if x["lane_off"] == "B"]
            # Every A/B pair overlapping is the signature of shared rows: the
            # earlier rule may have over-qualified it (Spec 01 v0.45).
            if a and b and all(_overlaps(x, y) for x in a for y in b):
                outcome, reason = "unable_to_assess", "legacy_needs_reanalysis"
        out.update(source="skyview_device_status", rule="legacy" if legacy else "v0.45",
                   outcome=outcome, reason=reason,
                   mutual_loss=None if legacy else bool(evidence.get("mutual_loss")),
                   unconfirmed=None if legacy else bool(evidence.get("unconfirmed")))
    elif ecu_alerts_recorded and ecu_lane_check in _CAS_OUTCOME:
        out.update(source="cas", outcome=_CAS_OUTCOME[ecu_lane_check])
    else:
        return out
    o = out["outcome"]
    text = _OUTCOME_TEXT.get(o) or "can't tell — " + _REASON_TEXT.get(out["reason"] or "", "insufficient data")
    if out["mutual_loss"]:
        text += " · " + MUTUAL_NOTE
    if out["unconfirmed"]:
        text += " · " + UNCONFIRMED_NOTE
    if out["rule"] == "legacy" and out["reason"] != "legacy_needs_reanalysis":
        text += f" ({LEGACY_NOTE})"
    out["text"] = text
    return out


def ecu_alerts_recorded(metrics: dict, available_channels) -> bool:
    """Whether the log records ENGINE ECU alerts (a CAS alert channel)."""
    m = (metrics or {}).get("cas_engine_ecu_events")
    if m is not None:
        return m.get("missing") is None
    return "cas_alert" in (available_channels or [])


def summary_for(fa) -> dict:
    """The summary of a FlightAnalysis (object or its dict)."""
    get = fa.get if isinstance(fa, dict) else (lambda k, d=None: getattr(fa, k, d))
    return summarize(get("lane_check_evidence"), get("ecu_lane_check"),
                     ecu_alerts_recorded(get("metrics") or {}, get("available_channels")))


def view(fa, summary: dict | None = None) -> dict:
    """The summary plus its evidence intervals (times as recorded): what
    the MCP flight tool and eis.flight_info return (Spec 16 §4.2)."""
    s = dict(summary or summary_for(fa))
    get = fa.get if isinstance(fa, dict) else (lambda k, d=None: getattr(fa, k, d))
    ev = get("lane_check_evidence") or {}
    keep = ("lane_off", "reported_by", "elapsed_s", "duration_s", "rpm_median", "in_runup_band")
    s["intervals"] = [{k: x[k] for k in keep if k in x} for x in ev.get("intervals") or []]
    s["mutual_loss_intervals"] = [{k: x[k] for k in keep if k in x} for x in ev.get("mutual_loss") or []] \
        if "mutual_loss" in ev else None
    s["unconfirmed_intervals"] = [{k: x[k] for k in keep if k in x} for x in ev.get("unconfirmed") or []] \
        if "unconfirmed" in ev else None
    return s
