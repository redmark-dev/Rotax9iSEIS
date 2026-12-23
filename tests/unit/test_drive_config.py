"""
AZ32-P1-01 — Google Drive and a configuration change on this computer at the
same moment (Spec 17 §9, Spec 19 §4). Two computers, a folder standing in for
Drive, synthetic recordings and exports. The interleavings are forced, not
timed: a hook runs the other window's change exactly where the race was.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from slingology_eis import aircraft_config as ac
from slingology_eis.drive import sync as ds

from .test_config_integrity import A, B, LOGS, config_id, files, up
from .test_drive_source import drive, machines  # noqa: F401
from .test_server import _decode_content

DOC = ac.DOCUMENT


def _assignments(m):
    return [a for g in json.loads((m.ws_dir / DOC).read_text())["groups"] for a in g["assignments"]]


def _state(m, fid):
    fa = m.call("get_flight", {"flight_id": fid})["flight_analysis"]
    return fa["header"]["skyview_pressure"]["assessment"]["applicability"]


def _in_drive(b, m):
    folder = ds.load_state(m.ws_dir)["folder_id"]
    return next((f for f in b.list_children(folder) if (f.app_properties or {}).get(ds.APP_PATH) == DOC), None)


def _pull(m, b, **kw):
    with m.active():
        return ds.pull(m.ws_dir, b, m.ctx["registry_path"], **kw)


def _push(m, b):
    with m.active():
        return ds.push(m.ws_dir, b, m.ctx["log_sources"], m.ctx["registry_path"])


@pytest.fixture
def pair_(drive, machines):  # noqa: F811
    """Computers `a` and `b`, in step: one export for each aircraft, nothing
    assigned. `assign` is the pilot confirming a recording's configuration
    on `b` (another window, or Claude Desktop)."""
    a = machines("a")
    wid = a.call("create_workspace", {"name": "Synthetic", "engine_model": "912iS"})["id"]
    got = a.call("import_files", _decode_content({"files": [up(n, c) for n, c in LOGS]}))["results"]
    fid = {A: got[0]["flight_id"], B: got[1]["flight_id"]}
    for tail in (A, B):
        a.call("aircraft_config", _decode_content({"action": "import", "aircraft_idents": [tail], "files": files()}))
    a.call("drive_link_workspace")
    b = machines("b")
    b.call("drive_discover_workspaces")
    b.call("switch_workspace", {"workspace_id": wid})
    b.call("drive_sync_workspace")
    a.call("drive_sync_workspace")
    b.call("drive_sync_workspace")
    assert (a.ws_dir / DOC).read_bytes() == (b.ws_dir / DOC).read_bytes()

    def assign(m=b, tail=A):
        r = m.call("aircraft_config", {"action": "assign", "aircraft_idents": [tail], "config_id": config_id(),
                                       "flight_ids": [fid[tail]]})
        assert r["outcome"]["result"] == "updated"
    return a, b, fid, assign


def _just_before_the_lock(monkeypatch, change):
    """Run `change` once, when the pull is about to take the configuration
    lock. Candidate e5da81e had compared the file by then, and replaced it
    after; it deleted without the lock, so there `change` runs just before
    the deletion."""
    real_lock, real_unlink, ran = ac.config_lock, Path.unlink, []

    def once():
        if not ran:
            ran.append(True)
            change()

    def lock(root):
        once()
        return real_lock(root)

    def unlink(self, *x, **kw):
        if self.name == DOC:
            once()
        return real_unlink(self, *x, **kw)
    monkeypatch.setattr(ac, "config_lock", lock)
    monkeypatch.setattr(Path, "unlink", unlink)
    return ran


def test_az32_p1_01_an_assignment_confirmed_during_a_pull_survives_as_a_conflict(drive, pair_, monkeypatch):  # noqa: F811
    a, b, fid, assign = pair_
    assign(a, B)                                          # computer A: another change, sent to Drive
    assert DOC in a.call("drive_sync_workspace")["sync"]["push"]["pushed"]
    theirs = (a.ws_dir / DOC).read_bytes()

    ran = _just_before_the_lock(monkeypatch, assign)      # computer B: confirmed while the pull is under way
    got = _pull(b, drive)
    assert ran and DOC in got["conflicts"] and DOC not in got["pulled"]
    assert [x["flight_ids"] for x in _assignments(b)] == [[fid[A]]] and _state(b, fid[A]) == "confirmed"

    # Neither copy is replaced until the pilot decides.
    mine = (b.ws_dir / DOC).read_bytes()
    again = b.call("drive_sync_workspace")
    assert DOC in again["conflicts"] and DOC not in again["sync"]["push"]["pushed"]
    assert (b.ws_dir / DOC).read_bytes() == mine and drive.download(_in_drive(drive, b).id) == theirs
    done = b.call("drive_sync_workspace", {"take_drive": again["conflicts"]})
    assert done["conflicts"] == [] and (b.ws_dir / DOC).read_bytes() == theirs


def test_az32_p1_01_an_assignment_confirmed_during_a_remote_deletion_survives(drive, pair_, monkeypatch):  # noqa: F811
    a, b, fid, assign = pair_
    drive.trash(_in_drive(drive, b).id)                   # the file is gone from Drive; B's copy was unchanged
    ran = _just_before_the_lock(monkeypatch, assign)
    got = _pull(b, drive)
    assert ran and got["deleted_locally"] == [] and (b.ws_dir / DOC).is_file()
    assert [x["flight_ids"] for x in _assignments(b)] == [[fid[A]]] and _state(b, fid[A]) == "confirmed"
    # As for every document changed here and deleted there: no conflict, and it goes back to Drive.
    assert DOC not in got["conflicts"] and DOC in _push(b, drive)["pushed"]
    assert drive.download(_in_drive(drive, b).id) == (b.ws_dir / DOC).read_bytes()


def test_an_unchanged_configuration_is_still_replaced_and_still_deleted(drive, pair_):  # noqa: F811
    a, b, fid, assign = pair_
    assign(a, B)
    a.call("drive_sync_workspace")
    got = _pull(b, drive)
    assert DOC in got["pulled"]
    assert got["conflicts"] == [] and (b.ws_dir / DOC).read_bytes() == (a.ws_dir / DOC).read_bytes()
    drive.trash(_in_drive(drive, b).id)
    assert DOC in _pull(b, drive)["deleted_locally"] and not (b.ws_dir / DOC).exists()


def test_a_change_confirmed_after_the_pilot_chose_drives_copy_is_kept(drive, pair_, monkeypatch):  # noqa: F811
    """*Reload from Google Drive* is a decision about the file as it was then."""
    a, b, fid, assign = pair_
    assign(a, B)
    a.call("drive_sync_workspace")
    ran = _just_before_the_lock(monkeypatch, assign)
    got = _pull(b, drive, take_drive=[DOC])
    assert ran and DOC in got["conflicts"] and DOC not in got["pulled"]
    assert [x["flight_ids"] for x in _assignments(b)] == [[fid[A]]]
    assert DOC in _pull(b, drive, take_drive=[DOC])["pulled"]


OTHER = """
import sys
from slingology_eis import aircraft_config as ac
ac.LOCK_WAIT_S = 0.3
try:
    ac.settings(sys.argv[1], {"action": "assign", "aircraft_idents": [sys.argv[2]], "config_id": sys.argv[3], "flight_ids": [sys.argv[4]]})
    print("saved")
except ac.ConfigBusy:
    print("busy")
"""


@pytest.mark.parametrize("path", ["replacement", "deletion"])
def test_another_process_cannot_change_it_between_the_comparison_and_the_write(drive, pair_, monkeypatch, path):  # noqa: F811
    a, b, fid, assign = pair_
    if path == "replacement":
        assign(a, B)
        a.call("drive_sync_workspace")
    else:
        drive.trash(_in_drive(drive, b).id)
    real, said = ds.doc_bytes, []

    def compared(ws_dir, rel):
        data = real(ws_dir, rel)
        if rel == DOC and not said:                       # the pull has just read what it compares
            said.append(subprocess.run([sys.executable, "-c", OTHER, str(b.ws_dir), A, config_id(), fid[A]],
                                       cwd=Path(ds.__file__).parents[2], capture_output=True, text=True).stdout.strip())
        return data
    monkeypatch.setattr(ds, "doc_bytes", compared)
    got = _pull(b, drive)
    assert said == ["busy"]                               # told so: nothing was confirmed, so nothing is lost
    assert DOC in got["pulled" if path == "replacement" else "deleted_locally"]


@pytest.mark.parametrize("path", ["replacement", "deletion"])
def test_while_the_configuration_is_being_changed_the_pull_leaves_it_for_the_next(drive, pair_, monkeypatch, path):  # noqa: F811
    a, b, fid, assign = pair_
    if path == "replacement":
        assign(a, B)
        a.call("drive_sync_workspace")
    else:
        drive.trash(_in_drive(drive, b).id)
    before, real = (b.ws_dir / DOC).read_bytes(), ac.config_lock

    def busy(root):
        raise ac.ConfigBusy("busy")
    monkeypatch.setattr(ac, "config_lock", busy)
    got = _pull(b, drive)
    assert DOC not in got["pulled"] + got["deleted_locally"] + got["conflicts"]
    assert (b.ws_dir / DOC).read_bytes() == before and DOC in ds.load_state(b.ws_dir)["files"]
    monkeypatch.setattr(ac, "config_lock", real)
    assert DOC in _pull(b, drive)["pulled" if path == "replacement" else "deleted_locally"]


def test_a_write_by_an_older_version_that_takes_no_lock_is_not_replaced(drive, pair_, monkeypatch):  # noqa: F811
    """1.3.10 doesn't know the lock: the bytes are compared again just before
    the file is replaced."""
    a, b, fid, assign = pair_
    assign(a, B)
    a.call("drive_sync_workspace")
    older, real, ran = (b.ws_dir / DOC).read_bytes() + b"\n", Path.write_bytes, []

    def write_bytes(self, data):
        n = real(self, data)
        if self.name.startswith(f".{DOC}.") and not ran:
            ran.append(real(b.ws_dir / DOC, older))
        return n
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    got = _pull(b, drive)
    assert ran and DOC in got["conflicts"] and (b.ws_dir / DOC).read_bytes() == older
    assert not [p.name for p in b.ws_dir.iterdir() if p.name.endswith(".tmp")]


def test_drive_is_never_waited_for_while_the_configuration_lock_is_held(drive, pair_, monkeypatch):  # noqa: F811
    """One order, workspace then configuration, and no network call inside
    the inner lock: another window waits for a comparison, not a download."""
    a, b, fid, assign = pair_
    assign(a, B)
    a.call("drive_sync_workspace")
    real, held, calls = drive.download, ac._HELD_BY_US, []
    monkeypatch.setattr(drive, "download", lambda *x: (calls.append(b.ws_dir.resolve() in held), real(*x))[1])
    owned = []
    lock = ac.config_lock

    def config_lock(root):
        owned.append(ds.workspace_lock(root)._is_owned())
        return lock(root)
    monkeypatch.setattr(ac, "config_lock", config_lock)
    assert DOC in _pull(b, drive)["pulled"]
    assert calls and not any(calls) and owned and all(owned)
