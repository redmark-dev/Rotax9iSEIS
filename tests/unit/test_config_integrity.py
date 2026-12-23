"""
Issue #32 Part 1 — SkyView configuration integrity (Spec 19 v0.9). Row ids
(A1, D12a, …) are those of the acceptance matrix in EIS-Engineering,
workstreams/issue-032/test-matrix.md. Synthetic recordings and exports only.

A test that takes `both` runs three ways (in-process, HTTP, Pyodide in
Node), like the operations tests; one that takes `two` runs in-process.
"""
import base64
import copy
import hashlib
import itertools
import json
import os
import random
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import jsonschema
import pytest

from slingology_eis import __build__, __version__, aircraft_config as ac, aircraft_reconcile as ar
from slingology_eis import workspace as ws, workspace_export as wx
from .test_aircraft_config import NAME, _csv, _flight, pair
from .test_server import InProcess, _flying_log_bytes, _node_host, isolated_packaged_home, registry_server, rpc  # noqa: F401

A, B, C = "N000DY", "N000ZZ", "N000CC"
B_NAME = NAME.replace(A, B).replace("SN00001", "SN00002")
LOGS = [(NAME, _csv(_flight())), (B_NAME, _csv(_flight()).replace(b"2026-12-12", b"2026-12-13"))]
SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "contract" / "schema" / "aircraft_config.schema.json").read_text())
BEFORE, AFTER = "2026-12-01T12:00Z", "2026-12-30T12:00Z"
USABLE = {"bracketed", "confirmed"}


def up(name, content):
    return {"filename": name, "content_base64": base64.b64encode(content).decode()}


def files(flag="", alarm="OFF"):
    dfg, sfg = pair(flag, alarm=alarm)
    return [up("U.dfg", dfg), up("S.sfg", sfg)]


class Two:
    """A workspace with one SkyView recording of each of two aircraft."""
    def __init__(self, handle, home):
        self.h = handle
        self.ok("create_workspace", name="Synthetic", engine_model="912iS")
        got = self.ok("import_files", files=[up(n, c) for n, c in LOGS])["results"]
        self.fid = {A: got[0]["flight_id"], B: got[1]["flight_id"]}
        [self.dir] = [p for p in (Path(home) / "workspaces").iterdir() if (p / "manifest.json").is_file()]
        self.path = self.dir / ac.DOCUMENT

    def call(self, op, **p):
        return rpc(self.h, op, p)

    def ok(self, op, **p):
        r = self.call(op, **p)
        assert r["ok"], (op, r)
        return r["result"]

    def error(self, op, **p):
        r = self.call(op, **p)
        assert not r["ok"], (op, r)
        return r["error"]["code"], r["error"]["message"]

    def cfg(self, action, idents=None, **p):
        return self.ok("aircraft_config", action=action, **({"aircraft_idents": idents} if idents else {}), **p)

    def add(self, idents, flag="", when=None, alarm="OFF"):
        r = self.cfg("import", idents, files=files(flag, alarm), **({"exported_at": when} if when else {}))
        return r["outcome"]

    def bracket(self, idents, flag=""):
        """The same configuration exported before and after both recordings."""
        self.add(idents, flag, BEFORE, "OFF")
        self.add(idents, flag, AFTER, "SELF-CLEAR")

    def group(self, idents):
        return next(g for g in self.ok("aircraft_config")["groups"] if g["aircraft_idents"] == idents)

    def aliases(self, groups):
        s = self.ok("get_workspace_settings")
        s["aircraft_aliases"] = groups
        return self.ok("save_workspace_settings", settings=s)

    def assessment(self, tail):
        fa = self.ok("get_flight", flight_id=self.fid[tail])["flight_analysis"]
        return fa["header"]["skyview_pressure"].get("assessment")

    def state(self, tail):
        a = self.assessment(tail)
        return a and a["applicability"]

    def stored(self, tail):
        return json.loads((self.dir / "flights" / self.fid[tail] / "analysis.json").read_text())

    def doc(self):
        return json.loads(self.path.read_text())

    def refs(self):
        return {e["ref_id"]: e for e in self.ok("get_journal")["entries"] if e["ref_id"].startswith(ac.REF)}

    def tree(self):
        return {p.relative_to(self.dir).as_posix(): p.read_bytes() for p in self.dir.rglob("*") if p.is_file()}


@pytest.fixture
def two(isolated_packaged_home):  # noqa: F811
    return Two(InProcess(), isolated_packaged_home)


@pytest.fixture
def both(registry_server, isolated_packaged_home):  # noqa: F811
    return Two(registry_server, isolated_packaged_home)


def config_id(flag=""):
    return ac.parse(*pair(flag))[0]["config_id"]


def v1(*groups):
    """A document as engines 1.3.8–1.3.10 write it."""
    out = []
    for idents, exports, assigned in groups:
        defs, obs = {}, []
        for flag, alarm, when in exports:
            d, o = ac.parse(*pair(flag, alarm=alarm))
            defs[d["config_id"]] = d
            obs.append({**o, **({"exported_at": when, "exported_at_source": "pilot"} if when else {})})
        out.append({"aircraft_idents": idents, "configurations": list(defs.values()), "observations": obs,
                    "assignments": [{"config_id": config_id(f), "flight_ids": list(ids)} for f, ids in assigned]})
    return {"groups": out}


T0, T1, T2 = "2026-12-01T12:00+00:00", "2026-12-30T12:00+00:00", "2026-12-05T12:00+00:00"


# ── A. Ownership and reconciliation ─────────────────────────────────────────

def test_a1_a2_an_alias_keeps_the_assignment(both):
    w = both
    w.add([A])
    key = config_id()
    w.cfg("assign", [A], config_id=key, flight_ids=[w.fid[A]])
    [ref] = w.refs()
    entry = w.refs()[ref]
    out = w.aliases([[B, A]])
    assert "aircraft_config" in json.dumps(ref) and out["configuration_changes"] == 0
    assert w.state(A) == "confirmed" and w.state(B) == "unknown"
    g = w.group([A, B])
    assert [ac.REF + a["assignment_id"] for a in g["assignments"]] == [ref]
    assert w.refs()[ref] == entry
    w.add([A, B], when=BEFORE)                                  # A2: importing for the pair
    assert w.state(A) == "confirmed"
    assert [g["aircraft_idents"] for g in w.ok("aircraft_config")["groups"]] == [[A, B]]
    assert w.doc()["alias_basis"] == [[A, B]]


def test_a3_alias_before_any_configuration(two):
    two.aliases([[A, B]])
    two.bracket([A, B])
    assert two.state(A) == two.state(B) == "bracketed"


def test_a4_a6b_merge_of_two_configured_aircraft(both):
    """Both aircraft carry the same configuration; only A's exports are dated."""
    w = both
    w.bracket([A])
    w.add([B])
    key = config_id()
    w.cfg("assign", [A], config_id=key, flight_ids=[w.fid[A]])
    w.cfg("assign", [B], config_id=key, flight_ids=[w.fid[B]])
    [b_ref] = [r for r in w.refs() if w.refs()[r]["ref_id"] in {ac.REF + a["assignment_id"] for a in w.group([B])["assignments"]}]
    w.ok("reset_setting", ref_id=b_ref)
    assert w.state(B) == "unknown"
    out = w.aliases([[A, B]])
    assert out["configuration_changes"] == 1                     # B: unknown -> bracketed by the aircraft's exports (OD-1)
    assert w.state(A) == "confirmed" and w.state(B) == "bracketed"
    assert len(w.group([A, B])["configurations"]) == 1
    # A6b: one recording assigned to the same configuration by both groups.
    w.path.write_text(json.dumps(v1(([A], [("", "OFF", None)], [("", [w.fid[A]])]),
                                    ([B], [("", "OFF", None)], [("", [w.fid[A], w.fid[B]])]))))
    assert w.state(A) == "confirmed" and len(w.refs()) == 2
    first = sorted(w.refs())[0]
    w.ok("reset_setting", ref_id=first)
    assert w.state(A) == "confirmed" and len(w.refs()) == 1


def test_a5_one_export_recorded_with_two_times(both):
    w = both
    w.add([A], "", BEFORE, "OFF")
    w.add([A], "", AFTER, "SELF-CLEAR")
    w.add([A], "differential=1", "2026-11-01T12:00Z")
    w.add([B], "differential=1", "2026-12-05T12:00Z")
    assert w.state(A) == "bracketed"
    w.aliases([[A, B]])
    view = w.ok("aircraft_config")
    [t] = view["held"]["time_disputes"]
    assert [c["exported_at"] for c in t["candidates"]] == ["2026-11-01T12:00+00:00", T2]
    assert w.state(A) == w.state(B) == "unknown"                 # nothing is bracketed across either time
    assert not any(o["observation_id"].startswith(ar.HELD) for g in view["groups"] for o in g["observations"])
    held = [o for o in w.doc()["groups"][0]["observations"] if o["observation_id"].startswith(ar.HELD)]
    assert len(held) == 4 and len({o["config_id"] for o in held}) == 4
    assert w.error("aircraft_config", action="resolve_time", aircraft_idents=[A, B], observation_id=t["observation_id"],
                   exported_at="2026-12-06T12:00Z") == ("BAD_PARAMS", "Choose one of the times recorded for this export.")
    w.cfg("resolve_time", [A, B], observation_id=t["observation_id"], exported_at="2026-11-01T12:00Z")
    assert w.state(A) == w.state(B) == "bracketed"
    assert w.doc()["held"]["time_disputes"] == [] and "held-barrier" not in w.path.read_text()


def test_a6_one_recording_assigned_to_two_configurations(two):
    w = two
    w.path.write_text(json.dumps(v1(([A], [("", "OFF", None)], [("", [w.fid[A]])]),
                                    ([B], [("differential=1", "OFF", None)], [("differential=1", [w.fid[A]])]))))
    w.aliases([[A, B]])
    assert w.state(A) == "conflicting" and w.assessment(A)["state"] == "Unverified"
    w.cfg("assign", [A, B], config_id=config_id(), flight_ids=[w.fid[A]])
    assert w.state(A) == "confirmed" and len(w.refs()) == 1


def test_a7_a8_split_detaches_exports_and_attach_brings_them_back(both):
    w = both
    w.aliases([[A, B]])
    w.bracket([A, B])
    assert w.state(A) == w.state(B) == "bracketed"
    w.cfg("assign", [A, B], config_id=config_id(), flight_ids=[w.fid[A]])
    [entry] = w.refs().values()
    out = w.aliases([])
    assert out["configuration_changes"] == 1                     # B only: A's own assignment stands
    assert w.state(A) == "confirmed" and w.state(B) == "unknown"
    view = w.ok("aircraft_config")
    [r] = view["held"]["detached"]
    assert r["detached_from"] == [A, B] and len(r["observations"]) == 2
    assert w.group([A])["observations"] == [] and len(w.group([A])["configurations"]) == 1
    assert list(w.refs().values()) == [entry]
    assert w.group([B])["configurations"] == []
    # A8: attached to A, they bracket again; B is unchanged.
    w.cfg("attach", [A], detached_id=r["detached_id"])
    assert w.ok("aircraft_config")["held"]["detached"] == []
    w.ok("reset_setting", ref_id=entry["ref_id"])
    assert w.state(A) == "bracketed" and w.state(B) == "unknown"
    assert w.error("aircraft_config", action="attach", aircraft_idents=[A], detached_id=r["detached_id"])[0] == "NOT_FOUND"


def test_a7b_split_of_one_assignment_over_both_aircraft(two):
    w = two
    w.aliases([[A, B]])
    w.add([A, B])
    w.cfg("assign", [A, B], config_id=config_id(), flight_ids=[w.fid[A], w.fid[B]])
    [(ref, entry)] = w.refs().items()
    ws.upsert_journal_entry(w.dir, kind="changed_setting", ref_id=ref, what=entry["what"], note="DIFF fitted in March")
    w.aliases([])
    assert w.state(A) == w.state(B) == "confirmed"
    after = w.refs()
    ids = {t: ac.REF + w.group([t])["assignments"][0]["assignment_id"] for t in (A, B)}
    assert ids[A] == ref and ids[B] != ref and set(after) == set(ids.values())
    assert after[ref]["id"] == entry["id"] and after[ids[B]]["created_at"] == entry["created_at"]
    assert {e["note"] for e in after.values()} == {"DIFF fitted in March"}
    assert after[ref]["what"].endswith("applies to 1 recording(s)")
    w.ok("reset_setting", ref_id=ids[B])
    assert w.state(A) == "confirmed" and w.state(B) == "unknown" and set(w.refs()) == {ref}


def test_a8b_a17_detached_records_are_separate_and_keep_a_dispute(two):
    w = two
    w.add([A], "differential=1", "2026-11-01T12:00Z")
    w.add([B], "differential=1", "2026-12-05T12:00Z")
    w.aliases([[A, B]])
    w.aliases([])                                                # A17: the disputed export is detached with both times
    [first] = w.ok("aircraft_config")["held"]["detached"]
    assert len(first["observations"]) == 2 and w.ok("aircraft_config")["held"]["time_disputes"] == []
    w.aliases([[A, B]])
    w.add([A, B], "")
    w.aliases([])
    held = {r["detached_id"] for r in w.ok("aircraft_config")["held"]["detached"]}
    assert len(held) == 2 and first["detached_id"] in held
    [other] = held - {first["detached_id"]}
    w.cfg("remove_detached", detached_id=other)
    assert [r["detached_id"] for r in w.ok("aircraft_config")["held"]["detached"]] == [first["detached_id"]]
    w.cfg("attach", [A], detached_id=first["detached_id"])       # raises the dispute again
    [t] = w.ok("aircraft_config")["held"]["time_disputes"]
    assert t["group"] == [A] and w.state(A) == "unknown"


def test_a10_v1_document_with_an_ident_in_two_groups(two):
    w = two
    w.aliases([[A, B]])
    w.path.write_text(json.dumps(v1(([A], [], []), ([A, B], [("", "OFF", T0), ("", "SELF-CLEAR", T1)], []))))
    before = w.path.read_bytes()
    assert w.state(A) == w.state(B) == "bracketed"               # merged in memory
    w.ok("get_journal"), w.ok("get_fleet"), w.ok("aircraft_config")
    assert w.path.read_bytes() == before                         # a read never writes it
    w.ok("scan_workspace")
    assert w.doc()["version"] == 2 and [g["aircraft_idents"] for g in w.doc()["groups"]] == [[A, B]]
    assert w.state(A) == w.state(B) == "bracketed"


def test_a11_nothing_to_reconcile_writes_nothing(two):
    w = two
    w.bracket([A])
    w.aliases([[A, B]])
    before = w.tree()
    stamp = w.path.stat().st_mtime_ns
    w.aliases([[B, A]])
    ac.settle(w.dir)
    assert ac.persist(w.dir) is False
    assert w.path.stat().st_mtime_ns == stamp
    after = w.tree()
    assert {k for k in after if after[k] != before.get(k)} <= {"settings.json"}


def test_a13_only_the_pilots_statements_make_a_recording_usable(two):
    """Conversion, repeated reads, and re-reading an older engine's write
    never do; an alias, an attach and an assignment do."""
    w = two
    docs = [v1(([A], [("", "OFF", T0), ("", "SELF-CLEAR", T1)], []), ([B], [], [])),
            v1(([A], [("", "OFF", T0), ("", "OFF", T2), ("", "SELF-CLEAR", T1)], [])),
            v1(([A], [("", "OFF", T0)], [("", [w.fid[B]])]))]
    for doc in docs:
        w.path.write_text(json.dumps(doc))
        # What 1.3.10 itself makes of the stored groups.
        old = {t: ac.applicable(g, w.fid[t], w.stored(t)["header"]["recording_time"])[0]
               if (g := ac.group_for(doc, t)) else "unknown" for t in (A, B)}
        for _ in range(3):
            new = {t: w.state(t) for t in (A, B)}
            assert all(new[t] not in USABLE or old[t] in USABLE for t in new), (old, new)
            ac.settle(w.dir)


def test_a14_reconciliation_that_cannot_be_stored(two, monkeypatch):
    w = two
    w.add([A])
    w.cfg("assign", [A], config_id=config_id(), flight_ids=[w.fid[A]])
    before = w.path.read_bytes()
    replace = ws.replace_bytes
    with monkeypatch.context() as m:
        m.setattr(ws, "replace_bytes", lambda p, d: (_ for _ in ()).throw(OSError("disk full")) if p.name == ac.DOCUMENT else replace(p, d))
        w.aliases([[A, B]])
    assert w.ok("get_workspace_settings")["aircraft_aliases"] == [[A, B]]
    assert w.path.read_bytes() == before
    assert w.group([A, B]) and w.state(A) == "confirmed"
    w.add([A, B], when=BEFORE)
    assert w.doc()["alias_basis"] == [[A, B]] and w.state(A) == "confirmed"


def test_a15_reads_never_wait_or_write(two):
    w = two
    w.aliases([[A, B]])
    w.path.write_text(json.dumps(v1(([A], [("", "OFF", None)], [("", [w.fid[A]])]))))
    w.ok("get_journal")                                          # its own entries are written by the first read of them
    before = w.tree()
    with ac.config_lock(w.dir):
        got = []

        def read():
            t = time.monotonic()
            for op in ("get_fleet", "get_trends_panels", "get_journal", "aircraft_config"):
                w.ok(op)
            got.append((w.state(A), time.monotonic() - t))
        th = threading.Thread(target=read)
        th.start()
        th.join(10)
        assert got and got[0][0] == "confirmed" and got[0][1] < ac.LOCK_WAIT_S
    assert w.tree() == before


def _shuffled(x, rng):
    if isinstance(x, list):
        x = [_shuffled(i, rng) for i in x]
        rng.shuffle(x)
    elif isinstance(x, dict):
        items = [(k, _shuffled(v, rng)) for k, v in x.items()]
        rng.shuffle(items)
        x = dict(items)
    return x


def _model_documents():
    D = {k: {"config_id": k, "assignments": [], "problems": []} for k in ("c1", "c2", "c3")}

    def ob(i, c, t=None):
        o = {"observation_id": i, "config_id": c, "imported_at": "2026-01-01T00:00:00+00:00"}
        return {**o, "exported_at": t, "exported_at_source": "pilot"} if t else o
    first = {"groups": [
        {"aircraft_idents": ["A"], "configurations": [D["c1"], D["c2"]],
         "observations": [ob("o1", "c1", "2026-01-01T00:00+00:00"), ob("o2", "c2", "2026-02-01T00:00+00:00"), ob("o3", "c1")],
         "assignments": [{"config_id": "c1", "flight_ids": ["a1", "a2"]}, {"config_id": "c2", "flight_ids": ["a3"]}]},
        {"aircraft_idents": ["B"], "configurations": [D["c1"], D["c3"]],
         "observations": [ob("o1", "c1", "2026-01-05T00:00+00:00"), ob("o4", "c3", "2026-03-01T00:00+00:00")],
         "assignments": [{"config_id": "c1", "flight_ids": ["b1"]}, {"config_id": "c3", "flight_ids": ["b2"]}]}]}
    ident = {"a1": "A", "a2": "A", "a3": "A", "b1": "B", "b2": "B"}.get
    pair_ = [["A", "B"]]
    merged = ar.reconcile(first, pair_, ident)[0]
    wide = copy.deepcopy(merged)
    next(a for a in wide["groups"][0]["assignments"] if a["flight_ids"] == ["a1", "a2"])["flight_ids"].append("b2")
    split = ar.reconcile(wide, [], ident)[0]
    return ident, [(first, []), (first, pair_), (merged, pair_), (wide, []), (split, []), (split, pair_)]


def _ids(d):
    return [a["assignment_id"] for g in d["groups"] for a in g["assignments"]] + [r["detached_id"] for r in d["held"]["detached"]]


def test_i_identity_is_deterministic_and_stable(monkeypatch):
    """I1–I10: order-independent, idempotent, stable over split–merge–split,
    unique under forced collisions."""
    ident, docs = _model_documents()
    rng = random.Random(32)
    first = docs[0][0]
    plain = ar.reconcile(first, [], ident)[0]
    assert {a["assignment_id"] for g in plain["groups"] for a in g["assignments"]} == \
        {ar.legacy_id(g["aircraft_idents"], a["config_id"]) for g in first["groups"] for a in g["assignments"]}      # I1
    for short in (False, True):
        if short:
            sha = ar._sha
            monkeypatch.setattr(ar, "_id", lambda *p: sha(json.dumps(p))[:1])                                        # I10
        for doc, aliases in docs:
            want = ar.reconcile(doc, aliases, ident)[0]
            assert len(_ids(want)) == len(set(_ids(want)))
            assert ar.canon(ar.reconcile(want, aliases, ident)[0]) == ar.canon(want)
            for _ in range(60):
                assert ar.canon(ar.reconcile(_shuffled(doc, rng), aliases, ident)[0]) == ar.canon(want)              # I7
    monkeypatch.undo()
    split = docs[4][0]
    merged = ar.reconcile(split, [["A", "B"]], ident)[0]
    again = ar.reconcile(merged, [], ident)[0]
    assert again["groups"] == split["groups"] and again["held"] == split["held"]                                     # I5
    three = {"groups": first["groups"] + [{"aircraft_idents": ["C"], "configurations": first["groups"][0]["configurations"][:1],
                                           "observations": [], "assignments": []}]}
    got = {ar.canon(ar.reconcile(three, list(p), ident)[0]) for p in itertools.permutations([["B", "A"], ["C", "B"], ["A", "C"]])}
    assert len(got) == 1 and json.loads(got.pop())["groups"][0]["aircraft_idents"] == ["A", "B", "C"]                # A9, I8
    twin = copy.deepcopy(docs[2][0])
    q = twin["groups"][0]["assignments"]
    q[1]["assignment_id"] = q[0]["assignment_id"]
    one = {ar.canon(ar.reconcile(_shuffled(twin, rng), [["A", "B"]], ident)[0]) for _ in range(50)}
    ids = _ids(json.loads(one.pop()))
    assert not one and len(ids) == len(set(ids)) and q[0]["assignment_id"] in ids                                    # I9


def test_a16_i11_every_host_makes_the_same_document(both):
    """The three call paths store the same ids, detached records and barriers."""
    w = both
    w.path.write_text(json.dumps(v1(([A], [("", "OFF", T0), ("differential=1", "OFF", T0)], [("", ["f1", w.fid[A]])]),
                                    ([B], [("differential=1", "OFF", T2)], [("differential=1", [w.fid[B]])]))))
    w.aliases([[A, B]])
    merged = w.doc()
    w.aliases([])
    ident = {w.fid[A]: A, w.fid[B]: B, "f1": A}.get
    want = ar.reconcile(json.loads(json.dumps(merged)), [], ident)[0]
    # "f1" isn't in the workspace, so the split isn't stored until a change; readers agree on it.
    view = w.ok("aircraft_config")
    assert view["held"] == want["held"]
    assert {a["assignment_id"] for g in view["groups"] for a in g["assignments"]} == \
        {a["assignment_id"] for g in want["groups"] for a in g["assignments"]}


def test_a18_two_processes_change_the_configuration(two):
    """The second waits for the first; what an older engine writes in between
    is never overwritten."""
    w = two
    w.add([A])
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); from slingology_eis import aircraft_config as ac\n"
            "with ac.config_lock(sys.argv[2]):\n    print('held', flush=True); time.sleep(float(sys.argv[3]))\n")
    root = str(Path(ac.__file__).resolve().parents[1])
    for hold, outcome in ((0.7, "done"), (6, "busy")):
        p = subprocess.Popen([sys.executable, "-W", "ignore", "-c", code, root, str(w.dir), str(hold)], stdout=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == "held"
        before = w.path.read_bytes()
        r = w.call("aircraft_config", action="import", aircraft_idents=[A], files=files("differential=1"))
        if outcome == "done":
            assert r["ok"]
        else:
            assert r["error"]["code"] == "BUSY" and w.path.read_bytes() == before
        p.kill()                                                 # the lock ends with its process
        p.wait()
    w.cfg("remove", [A], config_id=config_id("differential=1"))


@pytest.mark.parametrize("times", [1, 1000])
def test_a18_an_older_engine_writes_between_read_and_replace(two, monkeypatch, times):
    w = two
    w.add([A])
    save, n = ac.reconcile, [0]

    def racing(*a):                                              # 1.3.10 assigns while the change is being worked out
        n[0] += 1
        if n[0] <= times:
            doc = w.doc()
            doc["groups"][0]["assignments"].append({"config_id": config_id(), "flight_ids": [f"old{n[0]}"]})
            w.path.write_text(json.dumps(doc))
        return save(*a)
    ac._CACHE.clear()
    monkeypatch.setattr(ac, "reconcile", racing)
    r = w.call("aircraft_config", action="assign", aircraft_idents=[A], config_id=config_id(), flight_ids=[w.fid[A]])
    monkeypatch.undo()
    kept = {f for g in w.doc()["groups"] for a in g["assignments"] for f in a["flight_ids"]}
    assert "old1" in kept                                        # never lost
    assert (r["ok"], w.fid[A] in kept) == ((True, True) if times == 1 else (False, False)), r
    if times > 1:
        assert r["error"]["code"] == "BUSY"


def test_a19_a_half_written_settings_file_is_never_no_aliases(two):
    """1.3.10 writes settings.json in place."""
    w = two
    w.aliases([[A, B]])
    w.bracket([A, B])
    whole = (w.dir / "settings.json").read_text()
    (w.dir / "settings.json").write_text(whole[:40])
    ac._CACHE.clear()
    assert w.error("get_flight", flight_id=w.fid[B])[0] == "BUSY"
    timer = threading.Timer(0.02, lambda: (w.dir / "settings.json").write_text(whole))
    timer.start()
    seen = set()
    for _ in range(20):
        r = w.call("get_flight", flight_id=w.fid[B])
        seen.add(r["error"]["code"] if not r["ok"] else r["result"]["flight_analysis"]["header"]["skyview_pressure"]["assessment"]["applicability"])
    timer.join()
    assert seen <= {"BUSY", "bracketed"} and w.state(B) == "bracketed"


def test_a19_documents_are_replaced_whole(tmp_path):
    f = tmp_path / "d.json"
    ws._write_json(f, {"n": -1, "pad": "x" * 200_000})
    stop, bad = threading.Event(), []

    def read():
        while not stop.is_set():
            try:
                json.loads(f.read_text())
            except ValueError as e:
                bad.append(e)
    readers = [threading.Thread(target=read) for _ in range(3)]
    [t.start() for t in readers]
    for n in range(150):
        ws._write_json(f, {"n": n, "pad": "x" * 200_000})
    stop.set()
    [t.join() for t in readers]
    assert not bad and os.listdir(tmp_path) == ["d.json"]


# ── B. Reset ────────────────────────────────────────────────────────────────

def test_b_reset(both):
    w = both
    w.add([A])
    key = config_id()
    w.cfg("assign", [A], config_id=key, flight_ids=[w.fid[A]])
    [ref] = w.refs()
    w.ok("reset_setting", ref_id=ref)                            # B1
    assert w.refs() == {} and w.state(A) == "unknown"
    assert w.error("reset_setting", ref_id=ref)[0] == "NOT_FOUND"
    for p in ({}, {"ref_id": None}, {"ref_id": ""}):             # B5
        assert w.error("reset_setting", **p) == ("BAD_PARAMS", "Choose the setting to reset.")
    # B2, B6: an assignment stored without an id, for a recording that isn't here.
    w.path.write_text(json.dumps(v1(([A], [("", "OFF", None)], [("", ["0123456789abcdef"])]))))
    legacy = ac.REF + ar.legacy_id([A], key)
    assert set(w.refs()) == {legacy}
    w.ok("reset_setting", ref_id=legacy)
    assert w.refs() == {} and w.doc()["groups"][0]["assignments"] == []
    # B4: after a re-key, by the same reference.
    w.cfg("assign", [A], config_id=key, flight_ids=[w.fid[A]])
    [ref] = w.refs()
    w.aliases([[A, B]])
    w.ok("reset_setting", ref_id=ref)
    assert w.refs() == {} and w.state(A) == "unknown"
    assert w.error("reset_setting", ref_id="no_such_setting")[0] == "NOT_FOUND"   # B7: other prefixes as before


def test_b3_reset_of_an_ineligible_recording(two):
    w = two
    w.add([A])
    w.cfg("assign", [A], config_id=config_id(), flight_ids=[w.fid[A]])
    [ref] = w.refs()
    f = w.dir / "flights" / w.fid[A] / "analysis.json"
    d = json.loads(f.read_text())
    del d["header"]["skyview_pressure"]
    f.write_text(json.dumps(d))
    w.ok("reset_setting", ref_id=ref)
    assert w.refs() == {}


# ── C, D. The document's states ─────────────────────────────────────────────

GOOD = v1(([A], [("", "OFF", T0), ("", "SELF-CLEAR", T1)], []))


def _broken(change):
    d = copy.deepcopy(ar.reconcile(GOOD, [], lambda f: None)[0])
    change(d)
    return json.dumps(d).encode()


FORMS = {
    "C1 cut off": (b'{"groups": [', "not_json"),
    "C2 empty": (b"", "not_json"),
    "C3 a list": (b"[]", "bad_structure: document"),
    "C4 groups an object": (b'{"groups": {}}', "bad_structure: groups"),
    "C5 missing keys": (b'{"groups": [{}]}', "bad_structure: groups[0].aircraft_idents"),
    "C5 string idents": (_broken(lambda d: d["groups"][0].update(aircraft_idents=f"{A},{B}")), "bad_structure: groups[0].aircraft_idents"),
    "C5 a number for an ident": (_broken(lambda d: d["groups"][0].update(aircraft_idents=[7])), "bad_structure: groups[0].aircraft_idents[0]"),
    "C8 no such definition": (_broken(lambda d: d["groups"][0]["assignments"].append({"config_id": "PRIVATE", "flight_ids": []})),
                              "bad_reference: groups[0].assignments[0].config_id"),
    "C8 one time": (_broken(lambda d: d["held"]["time_disputes"].append(
        {"group": [A], "observation_id": "o", "config_id": config_id(), "definition": d["groups"][0]["configurations"][0],
         "candidates": [{"observation_id": "o", "config_id": config_id(), "imported_at": "x", "exported_at": T0}] * 2})),
        "bad_reference: held.time_disputes[0]"),
    "C9 altered definition": (_broken(lambda d: d["groups"][0]["configurations"][0]["assignments"][0]["sensor"].update(differential=1)),
                              "bad_definition: groups[0].configurations[0]"),
    "an unknown field": (_broken(lambda d: d.update(PRIVATE=1)), "bad_structure: document"),
}
NEWER = json.dumps({"version": 3, "aircraft": {"whatever": 1}}).encode()


@pytest.mark.parametrize("form", FORMS)
def test_c_damaged_forms(form, tmp_path):
    data, reason = FORMS[form]
    (tmp_path / ac.DOCUMENT).write_bytes(data)
    state = ac.config_state(tmp_path)
    assert (state.kind, state.reason) == ("damaged", reason)
    with pytest.raises(ac.ConfigDamaged) as e:
        ac.usable(state)
    assert "PRIVATE" not in str(e.value) and ac.DOCUMENT in str(e.value)


def test_c_other_states(tmp_path, monkeypatch):
    assert ac.config_state(tmp_path).kind == "absent"
    (tmp_path / ac.DOCUMENT).write_bytes(NEWER)
    assert (ac.config_state(tmp_path).kind, ac.config_state(tmp_path).reason) == ("unsupported", "version 3")   # C7
    (tmp_path / ac.DOCUMENT).unlink()
    (tmp_path / ac.DOCUMENT).mkdir()                                                                            # C6
    assert (ac.config_state(tmp_path).kind, ac.config_state(tmp_path).reason) == ("damaged", "unreadable")
    (tmp_path / ac.DOCUMENT).rmdir()
    # C10: what 1.3.10 can leave behind is valid.
    doc = ar.reconcile(v1(([A], [("", "OFF", T0), ("", "OFF", T2)], [("", ["f"])])), [], lambda f: None)[0]
    left = copy.deepcopy(doc)
    left["groups"][0]["observations"] = [{**left["groups"][0]["observations"][0], "exported_at": T1}]       # barriers edited, one gone
    left["groups"][0]["configurations"] = []                                                                 # definition removed
    left["groups"][0]["assignments"] = []
    left["groups"].append({**copy.deepcopy(GOOD["groups"][0]), "assignments": [{"config_id": config_id(), "flight_ids": ["f"]}]})
    (tmp_path / ac.DOCUMENT).write_text(json.dumps(left))
    state = ac.config_state(tmp_path)
    assert state.kind == "valid" and len(state.doc["held"]["time_disputes"]) == 1
    assert [g["aircraft_idents"] for g in state.doc["groups"]] == [[A]]


def test_the_schema_file_and_the_engine_agree(tmp_path):
    """contract/schema/aircraft_config.schema.json describes what the engine
    accepts: every single-place change to a full document gets one verdict."""
    dfg, sfg = pair("differential=1\nlow_coeff={\nc_x0=0\nc_x1=0.5\nc_x2=0\nc_x3=0\nc_x4=0\n}\nlow_resistance=PULL_UP_10K\nmin_val=-1.5")
    d, o = ac.parse(dfg, sfg)
    assert "low_coeff" in d["assignments"][0]["sensor"]
    doc = {"groups": [{"aircraft_idents": [A, B], "configurations": [d], "assignments": [{"config_id": d["config_id"], "flight_ids": ["f"]}],
                       "observations": [{**o, "exported_at": T0, "exported_at_source": "pilot"}, {**o, "exported_at": T1, "exported_at_source": "pilot"}]}]}
    full = ar.reconcile(doc, [[A, B]], lambda f: None)[0]
    full["held"]["detached"] = ar.reconcile(GOOD | {"groups": [{**GOOD["groups"][0], "aircraft_idents": [A, C]}]}, [], lambda f: A)[0]["held"]["detached"]
    assert full["held"]["time_disputes"] and full["held"]["detached"]
    v = jsonschema.Draft202012Validator(SCHEMA)

    def verdict(x):
        try:
            ac._validated(copy.deepcopy(x))
        except ac._Bad as bad:
            return bad.reason.split(":")[0]
        return "valid"

    def places(x, path=()):
        yield path
        for k, val in (x.items() if isinstance(x, dict) else enumerate(x) if isinstance(x, list) else ()):
            yield from places(val, path + (k,))
    checked = 0
    for source in (full, GOOD):
        assert v.is_valid(source) and verdict(source) == "valid"
        for path in list(places(source)):
            for new in ("drop", 7, "x", None, [], {}, "extra"):
                x = copy.deepcopy(source)
                at = x
                for k in path[:-1]:
                    at = at[k]
                if new == "drop":
                    if not path or not isinstance(at, dict):
                        continue
                    del at[path[-1]]
                elif new == "extra":
                    target = at[path[-1]] if path else x
                    if not isinstance(target, dict):
                        continue
                    target["extra"] = 1
                elif path:
                    at[path[-1]] = new
                else:
                    x = new
                got = verdict(x)
                # The two checks a schema can't express are the engine's alone.
                assert v.is_valid(x) == (got in ("valid", "bad_definition", "bad_reference")), (path, new, got)
                checked += 1
    assert checked > 1200


def _surfaces(w, tail):
    """The state every surface shows for one recording (D12)."""
    fid = w.fid[tail]
    fa = w.ok("get_flight", flight_id=fid)["flight_analysis"]
    a = fa["header"]["skyview_pressure"].get("assessment")
    listed = next(r for r in w.ok("list_flights") if r["flight_id"] == fid)["header"]["skyview_pressure"].get("assessment")
    bench = ws.load_flight_analysis(w.dir, fid).header["skyview_pressure"].get("assessment")
    view = w.call("aircraft_config")
    tab = [r["pressure"].get("assessment") for g in view["result"]["groups"] for r in g["recordings"] if r["flight_id"] == fid] \
        if view["ok"] else [a]
    states = {json.dumps(x, sort_keys=True) for x in (a, listed, bench, *tab)}
    assert len(states) == 1, states
    counts = w.ok("get_fleet").get("pressure_counts") or {}
    assert counts == (w.ok("get_trends_panels").get("pressure_counts") or {})
    warned = sum(q["code"] == ac.PLAIN for q in fa["quality"])
    assert warned == int(bool(a) and a.get("differential") == 0)
    return a, fa["header"]["skyview_pressure"].get("assessment_source"), counts


def _measured(w, tail):
    d = w.ok("get_flight", flight_id=w.fid[tail])["flight_analysis"]
    return json.dumps([d["metrics"], d["exceedances"], d["limits"], d["phases"],
                       [q for q in d["quality"] if q["code"] != ac.PLAIN]], sort_keys=True)


def test_d12_every_surface_follows_the_file_at_once(both):
    w = both
    w.bracket([A], "differential=1")
    qualified, source, counts = _surfaces(w, A)
    assert (qualified["state"], source, counts) == ("Qualified", "stored", {"Qualified": 1, "Unverified": 1})
    good, measured = w.path.read_bytes(), _measured(w, A)
    stored = {t: (w.dir / "flights" / w.fid[t] / "analysis.json").read_bytes() for t in (A, B)}

    def unchanged():
        assert {t: (w.dir / "flights" / w.fid[t] / "analysis.json").read_bytes() for t in (A, B)} == stored
        assert _measured(w, A) == measured
    for name, (data, reason) in FORMS.items():                   # D12a
        w.path.write_bytes(data)
        a, source, counts = _surfaces(w, A)
        assert (a["state"], a["applicability"], a["reason"], source) == ("Unverified", "unknown", "config_damaged", "config_damaged"), name
        assert counts == {"Unverified": 2}
        for op in ("get_fleet", "get_trends_panels"):
            assert w.ok(op)["aircraft_config_status"] == {"state": "damaged", "reason": reason}
        unchanged()
    w.path.write_bytes(NEWER)                                    # D12b
    a, source, _ = _surfaces(w, A)
    assert (a["state"], a["reason"], source) == ("Unverified", "config_unsupported", "config_unsupported")
    unchanged()
    w.path.write_text(json.dumps(v1(([A], [("", "OFF", T0), ("", "SELF-CLEAR", T1)], []))))                          # D12c
    a, source, _ = _surfaces(w, A)
    assert (a["state"], source) == ("Plain entry", "recomputed")
    unchanged()
    w.path.unlink()                                              # D12d
    a, source, counts = _surfaces(w, A)
    assert (a, source, counts) == (None, "recomputed", {}) and "aircraft_config_status" not in w.ok("get_fleet")
    unchanged()
    # D12g: other bytes, same size and time.
    w.path.write_bytes(good)
    assert _surfaces(w, A)[0] == qualified
    st = w.path.stat()
    w.path.write_bytes(good.replace(T1.encode(), b"2026-12-11T12:00+00:00"))
    os.utime(w.path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert w.path.stat().st_size == st.st_size and _surfaces(w, A)[0]["applicability"] == "unknown"
    unchanged()


def test_d12_every_named_consumer(two):
    """Claude Desktop's own tools, the notebook's flight_info, rule occurrences,
    the counts and a Drive peer (D13c), through the calls they make."""
    from slingology_eis.drive import sync
    from slingology_eis.investigations import mcp_tools as T
    from slingology_eis.investigations.bench_namespace import Workspace
    from .test_rule_occurrences import _lim_event
    w = two
    w.bracket([A], "differential=1")
    f = w.fid[A]
    p = w.dir / "flights" / f / "analysis.json"
    d = json.loads(p.read_text())
    d["exceedances"].append(_lim_event("fuel_press_max", d["header"]["start_utc"], 5, 5))
    p.write_text(json.dumps(d))
    stored, good = p.read_bytes(), w.path.read_bytes()

    def tool(name, **args):
        r = T.call_tool(name, args, lambda op, params=None: w.ok(op, **(params or {})), engine_version=__version__, workspace_id="w")
        return json.loads(next(c["text"] for c in r["content"] if c["type"] == "text"))["result"]

    def state(header):
        return ((header.get("skyview_pressure") or {}).get("assessment") or {}).get("state")

    def counts(op):
        got = w.ok(op).get("pressure_counts") or {}
        return "Unverified" if got == {"Unverified": 2} else "Qualified" if got.get("Qualified") else None if not got else "Plain entry"

    def look():
        occurrence = next(o for r in w.ok("list_rule_occurrences")["rules"] if r["rule_id"].startswith("fuel_press") for o in r["occurrences"])
        peer = ws.decode_flight_analysis(w.dir, sync.doc_bytes(w.dir, f"flights/{f}/analysis.json"))
        return {"Flight": state(w.ok("get_flight", flight_id=f)["flight_analysis"]["header"]),
                "Flights list": state(next(r for r in w.ok("list_flights") if r["flight_id"] == f)["header"]),
                "Claude Desktop flight_get": state(tool("flight_get", flight_id=f)["header"]),
                "Notebook flight_info": state(Workspace({"ws_dir": str(w.dir), "files_dir": str(w.dir)}).flight_info(f)["header"]),
                "Rule occurrences": occurrence.get("pressure_state"),
                "Fleet counts": counts("get_fleet"), "Trends counts": counts("get_trends_panels"),
                "A Drive peer reading the copied bytes": state(peer.header)}
    plain = json.dumps(v1(([A], [("", "OFF", T0), ("", "SELF-CLEAR", T1)], []))).encode()
    for data, want in ((good, "Qualified"), (b"{", "Unverified"), (NEWER, "Unverified"), (plain, "Plain entry"), (None, None), (good, "Qualified")):
        w.path.unlink(missing_ok=True) if data is None else w.path.write_bytes(data)
        assert set(look().values()) == {want}, (data and data[:20], look())
    assert p.read_bytes() == stored


def test_d12f_a_missing_or_wrong_basis_is_recomputed(two):
    w = two
    w.bracket([A], "differential=1")
    f = w.dir / "flights" / w.fid[A] / "analysis.json"
    good = json.loads(f.read_text())
    for change in ({"basis": None}, {"basis": "0" * 64}, {"state": "Plain entry"}):
        d = copy.deepcopy(good)
        a = d["header"]["skyview_pressure"]["assessment"]
        a.update(change)
        if change == {"basis": None}:
            del a["basis"]                                       # as 1.3.10 stores it
        f.write_text(json.dumps(d))
        a, source, _ = _surfaces(w, A)
        assert (a["state"], source) == ("Qualified", "recomputed")
        assert ws.refresh_assessments(w.dir) == 1 and ws.refresh_assessments(w.dir) == 0
        assert _surfaces(w, A)[1] == "stored"
        assert "assessment_source" not in f.read_text()


def test_d13_refresh_reaches_every_stale_analysis_and_can_stop_anywhere(two, monkeypatch):
    w = two
    w.aliases([[A, B]])
    w.bracket([A, B], "differential=1")
    good = w.path.read_bytes()
    w.path.write_bytes(b"{")
    ws.refresh_assessments(w.dir)
    assert {w.stored(t)["header"]["skyview_pressure"]["assessment"]["reason"] for t in (A, B)} == {"config_damaged"}
    w.path.write_bytes(good)
    save, n = ws.save_flight_analysis, [0]

    def once(*a):
        n[0] += 1
        if n[0] > 1:
            raise OSError("stopped")
        save(*a)
    with monkeypatch.context() as m:
        m.setattr(ws, "save_flight_analysis", once)
        with pytest.raises(OSError):
            ws.refresh_assessments(w.dir)
    assert {w.assessment(t)["state"] for t in (A, B)} == {"Qualified"}
    assert ws.refresh_assessments(w.dir) == 1
    assert {w.stored(t)["header"]["skyview_pressure"]["assessment"]["state"] for t in (A, B)} == {"Qualified"}


def test_d13b_one_decoder():
    """No other function opens a flight's analysis.json."""
    import ast
    allowed = {("workspace.py", "_stored_analysis"),             # the one read
               ("workspace.py", "recorded_ident"),               # through it; the stat of the file
               ("workspace.py", "save_flight_analysis"),         # the one write
               ("workspace.py", "place_recording"), ("host.py", "_classify_ingest"), ("host.py", "op_flight_set_name"),
               ("host.py", "op_include_excluded_log"),           # existence only
               ("drive/sync.py", None), ("workspace_export.py", None), ("workspace.py", None)}   # names in tables
    root = Path(ac.__file__).parent
    found = set()
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text())
        owner = {}
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for n in ast.walk(fn):
                owner[id(n)] = fn.name
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body and isinstance(n.body[0], ast.Expr)}
        # fleet/analysis.json is another document.
        fleet = {id(n.right) for n in ast.walk(tree) if isinstance(n, ast.BinOp) and "fleet" in ast.unparse(n.left)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and "analysis.json" in n.value \
                    and "fleet/" not in n.value and id(n) not in docs | fleet:
                found.add((p.relative_to(root).as_posix(), owner.get(id(n))))
    assert found <= allowed, found - allowed


@pytest.mark.parametrize("form", ["C1 cut off", "C4 groups an object", "newer"])
def test_d_other_work_goes_on(both, form):
    w = both
    w.bracket([A], "differential=1")
    w.cfg("assign", [A], config_id=config_id("differential=1"), flight_ids=[w.fid[A]])
    entries = w.refs()
    data = NEWER if form == "newer" else FORMS[form][0]
    code, why = ("CONFIG_UNSUPPORTED", "config_unsupported") if form == "newer" else ("CONFIG_DAMAGED", "config_damaged")
    w.path.write_bytes(data)
    # D1: an import of another recording.
    name = NAME.replace(A, C).replace("SN00001", "SN00003")
    r = w.ok("import_files", files=[up(name, _csv(_flight()).replace(b"2026-12-12", b"2026-12-14"))])["results"][0]
    assert r["classification"] == "new" and r["offer_configuration"] is True
    fa = w.ok("get_flight", flight_id=r["flight_id"])["flight_analysis"]
    assert fa["header"]["skyview_pressure"]["assessment"]["reason"] == why
    # D9: a Garmin recording.
    g = w.ok("import_files", files=[up("log_20260101_120000_TEST.csv", _flying_log_bytes())])["results"][0]
    assert "skyview_pressure" not in w.ok("get_flight", flight_id=g["flight_id"])["flight_analysis"]["header"]
    # D2: Sync, with stale analyses of both kinds.
    for fid in (w.fid[A], g["flight_id"]):
        f = w.dir / "flights" / fid / "analysis.json"
        d = json.loads(f.read_text())
        d["provenance"]["engine_version"] = "0.0.0"
        f.write_text(json.dumps(d))
    assert set(w.ok("scan_workspace")["reanalyzed_flight_ids"]) == {w.fid[A], g["flight_id"]}
    # D4: Journal and Settings.
    assert w.refs() == entries
    rows = [s for s in w.ok("list_changed_settings")["settings"] if s["ref_id"].startswith("aircraft_config")]
    assert [(s["ref_id"], s["entry_id"]) for s in rows] == [("aircraft_config", None)]
    # D5, B8.
    assert w.error("aircraft_config")[0] == code
    for params in ({"action": "import", "aircraft_idents": [A], "files": files()},
                   {"action": "assign", "aircraft_idents": [A], "flight_ids": [w.fid[A]]},
                   {"action": "remove_detached", "detached_id": "x"}):
        assert w.error("aircraft_config", **params)[0] == code
    assert w.error("reset_setting", ref_id=next(iter(entries)))[0] == code
    if form == "newer":
        assert w.error("aircraft_config", action="set_aside")[0] == code
    assert w.path.read_bytes() == data
    # An alias save goes through too.
    assert w.aliases([[A, B]])["aircraft_aliases"] == [[A, B]] and w.path.read_bytes() == data


def test_d10_d11_repair_and_set_aside(both):
    w = both
    w.bracket([A], "differential=1")
    w.cfg("assign", [A], config_id=config_id("differential=1"), flight_ids=[w.fid[A]])
    good = w.path.read_bytes()
    w.path.write_bytes(b"{")
    assert w.assessment(A)["state"] == "Unverified"
    w.path.write_bytes(good)                                     # D10: the pilot restores it
    assert w.assessment(A)["state"] == "Qualified" and len(w.refs()) == 1
    kept = []
    for data in (b"{ first", b"{ second"):
        w.path.write_bytes(data)
        out = w.cfg("set_aside")                                 # D11
        assert out["outcome"]["result"] == "set_aside" and not w.path.exists()
        kept.append((w.dir / out["outcome"]["filename"], data))
        assert w.refs() == {} and w.assessment(A) is None and out["held"]["detached"] == []
        assert "assessment" not in w.stored(A)["header"]["skyview_pressure"]
    assert [p.read_bytes() for p, _ in kept] == [d for _, d in kept] and kept[0][0] != kept[1][0]
    assert w.error("aircraft_config", action="set_aside")[0] == "BAD_PARAMS"
    w.bracket([A], "differential=1")                             # and starts again
    assert w.assessment(A)["state"] == "Qualified"


def test_d11b_set_aside_that_fails(two, monkeypatch):
    w = two
    w.path.write_bytes(b"{")
    with monkeypatch.context() as m:
        m.setattr(ac.os, "rename", lambda *a: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
        code, message = w.error("aircraft_config", action="set_aside")
    assert code == "CONFIG_DAMAGED" and "Permission denied" in message and w.path.read_bytes() == b"{"
    assert [p.name for p in w.dir.glob("aircraft_config*")] == [ac.DOCUMENT]


# ── D7, D8. Export and import ───────────────────────────────────────────────

def _export(w, **p):
    out = w.ok("export_workspace", include_logs=False, **p)
    return out, w.h.download(out["download_url"]) if hasattr(w.h, "download") else None


def test_d7_d8_a_damaged_file_travels_as_it_is(two):
    w = two
    w.add([A])
    good = w.path.read_bytes()
    for name, (data, reason) in FORMS.items():
        w.path.write_bytes(data)
        said = {"reason": reason, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        assert w.ok("preview_workspace_export")["damaged_documents"] == {ac.DOCUMENT: said}
        out, blob = _export(w)
        assert any("exactly as it is" in n for n in out["notes"])
        p = w.dir.parent.parent / "x.eisworkspace"
        p.write_bytes(blob)
        with zipfile.ZipFile(p) as z:
            assert z.read(ac.DOCUMENT) == data
            assert json.loads(z.read("workspace.json"))["damaged_documents"] == {ac.DOCUMENT: said}
        new = w.ok("import_workspace", path=str(p), name=name)["manifest"]["id"]                                    # D8
        d = w.dir.parent / new
        assert (d / ac.DOCUMENT).read_bytes() == data and ac.config_state(d).reason == reason
        w.ok("switch_workspace", workspace_id=w.dir.name)
    w.path.write_bytes(NEWER)                                    # D14
    assert "damaged_documents" not in w.ok("preview_workspace_export")
    _, blob = _export(w)
    p.write_bytes(blob)
    with zipfile.ZipFile(p) as z:
        assert json.loads(z.read(ac.DOCUMENT)) == json.loads(NEWER)
        assert "damaged_documents" not in json.loads(z.read("workspace.json"))
    w.path.unlink()
    w.path.mkdir()                                               # D7c: can't be opened
    _, blob = _export(w)
    p.write_bytes(blob)
    with zipfile.ZipFile(p) as z:
        assert ac.DOCUMENT not in z.namelist()
        assert json.loads(z.read("workspace.json"))["damaged_documents"] == {ac.DOCUMENT: {"reason": "unreadable", "carried": False}}
    assert w.ok("import_workspace", path=str(p), name="unreadable")
    w.ok("switch_workspace", workspace_id=w.dir.name)
    w.path.rmdir()
    w.path.write_bytes(good)
    # A file set aside stays here (Spec 02 §7.1).
    (w.dir / "aircraft_config.damaged-20260101T000000Z.json").write_bytes(b"{")
    (w.dir / ".aircraft_config.json.0.tmp").write_bytes(b"{")    # what a killed process leaves
    _, blob = _export(w)
    p.write_bytes(blob)
    with zipfile.ZipFile(p) as z:
        assert [n for n in z.namelist() if "aircraft_config" in n] == [ac.DOCUMENT]


def test_d8b_a_changed_or_unlisted_configuration(two, tmp_path):
    w = two
    w.path.write_bytes(b"{ private words")
    _, blob = _export(w)
    src = tmp_path / "a.eisworkspace"
    src.write_bytes(blob)

    def rewritten(name, data, listed=True):
        out = tmp_path / name
        with zipfile.ZipFile(src) as z, zipfile.ZipFile(out, "w") as o:
            for n in z.namelist():
                b = z.read(n)
                if n == ac.DOCUMENT:
                    b = data
                if n == "workspace.json" and not listed:
                    d = json.loads(b)
                    del d["damaged_documents"]
                    b = json.dumps(d).encode()
                o.writestr(n, b)
        return str(out)
    before = len(w.ok("list_workspaces"))
    assert w.error("import_workspace", path=rewritten("b.eisworkspace", b"{ other"))[0] == "IMPORT_REFUSED"
    assert len(w.ok("list_workspaces")) == before
    for n, data in enumerate((b"{ private words", FORMS["C5 string idents"][0])):
        new = w.ok("import_workspace", name=f"n{n}", path=rewritten(f"c{n}.eisworkspace", data, listed=False))["manifest"]["id"]
        d = w.dir.parent / new
        assert (d / ac.DOCUMENT).read_bytes() == data and ac.config_state(d).kind == "damaged"
        assert json.loads((d / "import.json").read_text())["damaged_documents"][ac.DOCUMENT]["sha256"] == hashlib.sha256(data).hexdigest()
    # H3: an anonymised export says nothing about it (checked on the document set; it needs readable Garmin logs).


def test_d7b_anonymised_export_drops_it(isolated_packaged_home):  # noqa: F811
    h = InProcess()

    def ok(op, **p):
        r = rpc(h, op, p)
        assert r["ok"], r
        return r["result"]
    ok("create_workspace", name="G", engine_model="916iS")
    ok("import_files", files=[up("log_20260101_120000_TEST.csv", _flying_log_bytes())])
    d = Path(h.ctx["workspace_dir"])
    (d / ac.DOCUMENT).write_bytes(b"{ private words")
    out = ok("export_workspace", include_logs=True, anonymise=True)
    p = d.parent.parent / "anon.zip"
    p.write_bytes(h.download(out["download_url"]))
    c = wx.read_export(p)
    assert ac.DOCUMENT not in c.documents and "damaged_documents" not in c.workspace
    assert "damaged" not in json.dumps(out["notes"])


# ── F. Duplicate import ─────────────────────────────────────────────────────

def test_f_duplicate_import(both):
    w = both
    assert w.add([A], when=BEFORE) == {"result": "added"}                                                          # F4
    before = w.path.read_bytes()
    assert w.add([A]) == {"result": "already_present"}                                                             # F1
    assert w.add([A], when=AFTER) == {"result": "already_present", "exported_at_ignored": True}                    # F2
    assert w.path.read_bytes() == before
    [o] = w.group([A])["observations"]
    r = w.cfg("date", [A], observation_id=o["observation_id"], exported_at="2026-12-07T12:00Z")                     # F5
    assert r["outcome"] == {"result": "updated"}
    r = w.cfg("date", [A], observation_id=o["observation_id"], exported_at="2026-12-07T07:00-05:00")
    assert r["outcome"] == {"result": "unchanged"}
    w.add([A], when=AFTER)                                                                                          # F3
    assert w.group([A])["observations"][0]["exported_at"] == "2026-12-07T12:00+00:00"


# ── G. Validation ───────────────────────────────────────────────────────────

def test_g_each_error_has_its_own_message(both):
    w = both
    w.add([A])
    before = w.path.read_bytes()
    oid = w.group([A])["observations"][0]["observation_id"]
    dfg, sfg = pair()
    pick, aircraft = "Select current SkyView recordings of this aircraft.", "Select an aircraft in this workspace."
    cases = [
        (dict(action="assign", aircraft_idents=[A], config_id=config_id()), "BAD_PARAMS", pick),                    # G1
        (dict(action="assign", aircraft_idents=[A], flight_ids=w.fid[A]), "BAD_PARAMS", pick),
        (dict(action="assign", aircraft_idents=[A], flight_ids=[]), "BAD_PARAMS", pick),
        (dict(action="assign", aircraft_idents=[A], flight_ids=[w.fid[B]]), "BAD_PARAMS", pick),
        (dict(action="assign", aircraft_idents=[A], flight_ids=[w.fid[A]], config_id="nope"), "BAD_PARAMS", "Select a configuration of this aircraft."),
        (dict(action="assign", aircraft_idents=A, flight_ids=[w.fid[A]]), "BAD_PARAMS", aircraft),                  # G2
        (dict(action="assign", aircraft_idents=[A, B], flight_ids=[w.fid[A]]), "BAD_PARAMS", aircraft),
        (dict(action="date"), "BAD_PARAMS", aircraft),
        (dict(action="date", aircraft_idents=[A], observation_id="nope"), "NOT_FOUND", "That export is no longer listed for this aircraft."),   # G3
        (dict(action="date", aircraft_idents=[A], observation_id=oid, exported_at="2026-12-07T12:00"), "BAD_PARAMS", "Confirm the time zone of the export."),  # G4
        (dict(action="date", aircraft_idents=[A], observation_id=oid, exported_at="soon"), "BAD_PARAMS", "Check the export time."),
        (dict(action="date", aircraft_idents=[A], observation_id=oid, exported_at=7), "BAD_PARAMS", "Check the export time."),
        (dict(action="explode"), "BAD_PARAMS", "Unsupported configuration action."),                                # G5
        (dict(action="remove", aircraft_idents=[A], config_id="nope"), "NOT_FOUND", "That configuration is no longer listed for this aircraft."),
        (dict(action="attach", aircraft_idents=[A], detached_id="nope"), "NOT_FOUND", "Those exports are no longer listed."),                   # G9
        (dict(action="attach", aircraft_idents=[A]), "BAD_PARAMS", "Choose the exports to attach."),
        (dict(action="remove_detached", detached_id="nope"), "NOT_FOUND", "Those exports are no longer listed."),
        (dict(action="resolve_time", aircraft_idents=[A], observation_id=oid, exported_at=T0), "NOT_FOUND", "That export's time is no longer in question."),
    ]
    one = "Choose one DFG and one SFG from the same export."
    for pair_, message in (                                                                                         # G6
            ([up("U.dfg", dfg)], one), (None, one), ("x", one),
            ([up("U.dfg", dfg), up("V.dfg", dfg)], "Choose a DFG and SFG together."),
            ([up("U.dfg", b"broken"), up("S.sfg", sfg)], "Malformed SkyView configuration block."),
            ([up("U.dfg", dfg), up("S.sfg", b"sensor={")], "Incomplete SkyView configuration."),
            ([up("U.dfg", b"a" * 4_194_305), up("S.sfg", sfg)], "Choose a SkyView DFG and SFG together (up to 4 MiB each)."),
            ([up("U.dfg", sfg), up("S.sfg", dfg)], "Choose USER_CONFIG.dfg and SENSOR_CONFIG.sfg from one SkyView export."),
            ([up("U.dfg", b"version=17.6\nems1={\nx=1\n}"), up("S.sfg", sfg)], "No supported SkyView inputs."),
            ([up("U.dfg", dfg + b"version=17.7\n"), up("S.sfg", sfg)], "Malformed SkyView configuration block."),
            ([up("U.dfg", dfg), up("S.sfg", sfg + b"sensor={\nid=A\nid=B\n}\n")], "Malformed sensor library.")):
        cases.append((dict(action="import", aircraft_idents=[A], files=pair_), "BAD_PARAMS", message))
    for params, code, message in cases:
        assert w.error("aircraft_config", **params) == (code, message), params
    assert w.path.read_bytes() == before


@pytest.mark.parametrize("error", [KeyError, TypeError, AttributeError, StopIteration])
@pytest.mark.parametrize("where", ["evaluate", "reconcile", "_change", "_view"])
def test_g7_g10_a_programming_error_is_not_the_pilots(two, monkeypatch, where, error):
    w = two
    w.add([A])
    before = w.path.read_bytes()
    ac._CACHE.clear()

    def broken(*a, **k):
        raise error("defect")
    monkeypatch.setattr(ac, where, broken)
    code, message = w.error("aircraft_config", action="assign", aircraft_idents=[A], config_id=config_id(), flight_ids=[w.fid[A]])
    assert code == "INTERNAL_ERROR" and error.__name__ in message
    if where != "_view":
        assert w.path.read_bytes() == before


def test_g8_structural_surprises_in_an_export():
    dfg, sfg = pair()
    for bad in (sfg.replace(b"name=OIL", b"name={\nx=1\n}"), sfg.replace(b"function=PRESSURE\nname=PRIVATE", b"function={\nx=1\n}\nname=PRIVATE"),
                sfg.replace(b"name=OIL", b"name=OIL\nlow_coeff=5"), sfg.replace(b"name=OIL", b"name=OIL\nmin_val=abc"),
                sfg.replace(b"name=OIL", b"name=OIL\nmin_val=NaN")):
        assert bad != sfg
        d, _ = ac.parse(dfg, bad)
        assert "MALFORMED_BLOCK" in d["problems"] and ac.sender(d) == (None, False)
    d, _ = ac.parse(dfg.replace(b"c37_p8={", b"c37_p9=5\nc37_p8={"), sfg)
    assert "MALFORMED_BLOCK" in d["problems"]


# ── Removal is off everywhere (OD-11) ───────────────────────────────────────

REMOVALS = [("remove_flight", "flight_id"), ("remove_flights", "flight_ids"), ("remove_missing_flight", "flight_id"), ("reclassify_flights", None)]


def test_removal_is_refused_on_every_path(both):
    w = both
    ran = w.ok("import_files", files=[up("log_20260101_120000_TEST.csv", _flying_log_bytes())])["results"][0]["flight_id"]
    w.ok("exclude_flight", flight_id=ran, reason="kept")
    features = w.ok("get_capabilities")["features"]
    assert features["remove_recordings"] is False and "exclude" in features["remove_recordings_reason"]
    before = w.tree()
    for op, key in REMOVALS:
        for value in (w.fid[A], [w.fid[A]], ran, None, {"x": 1}):
            code, message = w.error(op, **({key: value} if key else {}))
            assert (code, message) == ("UNSUPPORTED_IN_HOST", ws.REMOVAL_UNAVAILABLE)
        assert w.error(op)[0] == "UNSUPPORTED_IN_HOST"
    assert w.tree() == before
    # Excluding and including still work.
    w.ok("include_flight", flight_id=ran)
    assert w.ok("exclude_flight", flight_id=w.fid[A], reason="x")["excluded"]


@pytest.mark.parametrize("kind", ["server", "browser"])
def test_removal_is_refused_before_anything_is_looked_at(kind, isolated_packaged_home):  # noqa: F811
    """At the host boundary: with no workspace, no parameters and no data
    folder there is nothing to read, and the answer is the same."""
    import asyncio
    from slingology_eis import host
    for op, _ in REMOVALS:
        for reply in (host.reply({"op": op, "request_id": "1", "params": None}, {"host": kind}),
                      asyncio.run(host.reply_async({"op": op, "request_id": "1"}, {"host": kind}))):
            assert reply["error"] == {"code": "UNSUPPORTED_IN_HOST", "message": ws.REMOVAL_UNAVAILABLE}
        with pytest.raises(host.RpcError):
            host._OPS[op]({}, {})
    assert host.op_get_capabilities({}, {"host": kind})["features"]["remove_recordings"] is False


def test_no_code_deletes_a_filed_recording():
    """The only deletions of folders in the engine, by function."""
    import ast
    root = Path(ac.__file__).parent
    found = set()
    for p in root.rglob("*.py"):
        for fn in [n for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            if any(isinstance(n, ast.Attribute) and n.attr in ("rmtree", "rmdir") for n in ast.walk(fn)):
                found.add((p.relative_to(root).as_posix(), fn.name))
    assert found == {("workspace.py", "delete_workspace"),       # a whole workspace: not a recording removal, not changed
                     ("workspace.py", "file_uploaded"),          # the folder this call itself just made, when filing fails
                     ("data_location.py", "_undo_copy"),         # a copy a failed move made
                     ("investigations/documents.py", "prune"), ("investigations/bench.py", "run_cell"),
                     ("investigations/ipynb.py", "delete")}      # caches, a scratch folder, a notebook
    assert not {n for n in dir(ws) if n.startswith("remove_") and "flight" in n} and not hasattr(ac, "forget")


# ── H. Regression ───────────────────────────────────────────────────────────

def test_h4_a_healthy_file_from_1_3_10(two):
    """One aircraft, as 1.3.10 stored it: the same assessment everywhere, and
    conversion writes the document and the cache only."""
    w = two
    doc = v1(([A], [("differential=1", "OFF", T0), ("differential=1", "SELF-CLEAR", T1)], [("differential=1", [w.fid[A]])]))
    w.path.write_text(json.dumps(doc))
    group = doc["groups"][0]
    for tail in (A, B):                                          # the cache as 1.3.10's own rule fills it
        f = w.dir / "flights" / w.fid[tail] / "analysis.json"
        fa = ws.FlightAnalysis(**json.loads(f.read_text()))
        ac.evaluate(fa, {"groups": [group]})
        fa.header["skyview_pressure"].pop("assessment_source", None)
        f.write_text(json.dumps(fa.to_dict()))
    old = {t: w.stored(t)["header"]["skyview_pressure"]["assessment"] for t in (A, B)}
    legacy = ac.REF + ar.legacy_id([A], config_id("differential=1"))
    assert set(w.refs()) == {legacy}
    entry = w.refs()[legacy]

    def same():
        for t in (A, B):
            a = w.assessment(t)
            assert {k: v for k, v in a.items() if k != "basis"} == old[t]
    same()
    before = w.tree()
    w.ok("scan_workspace")
    same()
    changed = {k for k, v in w.tree().items() if v != before.get(k)}
    assert ac.DOCUMENT in changed
    assert changed <= {ac.DOCUMENT, "manifest.json", "exclusions.json", "log_units.json", *(f"flights/{f}/analysis.json" for f in w.fid.values())}
    assert w.refs()[legacy] == entry                             # Journal: the same reference, date and note
    assert w.doc()["groups"][0]["assignments"][0]["created_at"] == entry["created_at"]
    assert all(q["code"] != "x" for q in w.stored(A)["quality"])


def test_h7_the_build_label_is_not_the_engine_version(both):
    w = both
    c = w.ok("get_capabilities")
    assert (c["engine_version"], c["host_version"]) == (__version__, __build__) == ("1.3.10", "1.3.10-config2")
    # Nothing waits for re-analysis because of the build.
    assert all(r["status"] != "needs_reanalysis" for r in w.ok("list_flights_with_status")["rows"])
    assert w.ok("scan_workspace")["reanalyzed_flight_ids"] == []
    assert w.stored(A)["provenance"]["engine_version"] == "1.3.10"
    assert __build__ not in json.dumps(w.stored(A)) and __build__ not in (w.dir / "manifest.json").read_text()


def test_h3_nothing_private_is_stored_or_said(two):
    w = two
    w.add([A], when=BEFORE)
    w.add([B], when=AFTER)
    w.aliases([[A, B]])
    w.aliases([])
    text = w.path.read_text() + json.dumps(w.ok("aircraft_config"))
    assert "PRIVATE" not in text
    w.path.write_text(json.dumps({"groups": [], "PRIVATE": {"PRIVATE": "PRIVATE"}}))
    said = json.dumps([w.error("aircraft_config"), w.ok("get_fleet")["aircraft_config_status"], w.ok("list_changed_settings"),
                       w.ok("preview_workspace_export")])
    assert "PRIVATE" not in said


def test_an_imported_workspace_waits_for_its_recordings_before_a_split_is_stored(two, tmp_path):
    """1.3.10 left the alias removed and the group unsplit; the export carries
    that. Whose the assigned recordings are is only known once they are read."""
    w = two
    w.path.write_text(json.dumps(v1(([A, B], [("", "OFF", None)], [("", [w.fid[A], w.fid[B]])]))))
    _, blob = _export(w)
    p = tmp_path / "x.eisworkspace"
    p.write_bytes(blob)
    d = w.dir.parent / w.ok("import_workspace", path=str(p))["manifest"]["id"]
    assert "version" not in json.loads((d / ac.DOCUMENT).read_text())
    w.ok("import_files", files=[up(n, c) for n, c in LOGS])
    w.ok("scan_workspace")
    assert {tuple(g["aircraft_idents"]): [a["flight_ids"] for a in g["assignments"]] for g in json.loads((d / ac.DOCUMENT).read_text())["groups"]} == \
        {(A,): [[w.fid[A]]], (B,): [[w.fid[B]]]}
