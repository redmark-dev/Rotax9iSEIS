"""
SkyView configuration evidence (Spec 19). No raw exports in the workspace.

`aircraft_config.json` is in exactly one state (`config_state`): absent,
valid, damaged or unsupported. A damaged file is never read as empty, never
overwritten and never deleted. What a reader sees of a recording's pressure
evidence is always computed from the current state (`apply_effective`); the
assessment stored with the analysis is a cache.
"""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Optional

from .aircraft_reconcile import VERSION, canon, closure, is_barrier, owner_of, reconcile

LOCK = threading.RLock()
LOCK_WAIT_S = 2.0
DOCUMENT = "aircraft_config.json"
REF = "aircraft_config:"            # a Journal entry's reference: REF + assignment_id
RULES = "19-v0.9"                   # the rules an assessment is computed by; part of its basis
KNOWN = {"KAV V2 150PSI (103757-000/503851-000)", "KAV V2 150PSI DIFF103757-000/503851-000", "MAP (CAN)"}
LABELS = {"FUEL", "MAP", "OIL", "COOLNT", "VOLTS", "AMPS"}
FUNCTIONS = set("PERCENT UNUSED AMPS TEMPERATURE RPM FLOW PRESSURE POSITION CONTACT LEVEL VOLTS".split())
NUMBERS = ("min_val", "max_val", "resolution", "round", "is_piecewise", "low2high_cross", "high2low_cross")
BLOCKING = {"MALFORMED_BLOCK", "DUPLICATE_SLOT", "USER_CAL_PRESENT"}


# ── What can go wrong, each with its own message (Spec 19 §8.1) ──────────────
# The host maps `code`; anything else an operation raises stays internal.

class ConfigFault(Exception):
    code = "INTERNAL_ERROR"


class ConfigError(ConfigFault, ValueError):
    """A parameter or an export the pilot can correct."""
    code = "BAD_PARAMS"


class ConfigNotFound(ConfigFault):
    code = "NOT_FOUND"


class ConfigDamaged(ConfigFault):
    code = "CONFIG_DAMAGED"


class ConfigUnsupported(ConfigFault):
    code = "CONFIG_UNSUPPORTED"


class ConfigBusy(ConfigFault):
    code = "BUSY"


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _blocks(data):
    if not data or len(data) > 4_194_304:
        raise ConfigError("Choose a SkyView DFG and SFG together (up to 4 MiB each).")
    stack = [{}]
    for line in data.decode("latin1").splitlines():
        line = line.partition(";")[0].strip()
        if not line:
            continue
        if line == "}" and len(stack) > 1:
            stack.pop()
            continue
        key, sep, value = line.partition("=")
        if not sep or len(stack) > 32:
            raise ConfigError("Malformed SkyView configuration block.")
        key, value = key.strip(), value.strip()
        child = {} if value == "{" else value
        stack[-1].setdefault(key, []).append(child)
        if isinstance(child, dict):
            stack.append(child)
    if len(stack) != 1:
        raise ConfigError("Incomplete SkyView configuration.")
    return stack[0]


def _one(block, key, default=""):
    if not isinstance(block, dict):
        raise ValueError
    values = block.get(key, [default])
    if len(values) != 1 or not isinstance(values[0], str):
        raise ValueError
    return values[0]


def _number(value):
    n = Decimal(value)
    if not n.is_finite() or len(value) > 80 or abs(n.as_tuple().exponent) > 80:
        raise ValueError
    if not n:
        return "0"
    text = format(n, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _sensor(entry):
    flag = _one(entry, "differential", "0")
    kind = _one(entry, "function")
    if flag not in ("0", "1") or kind not in FUNCTIONS:
        raise ValueError
    names = entry.get("name", [])
    if not all(isinstance(n, str) for n in names):
        raise ValueError
    sensor = {"function": kind, "names": sorted(LABELS.intersection(names)),
              "differential": int(flag)}
    for key in NUMBERS:
        if key in entry:
            sensor[key] = _number(_one(entry, key))
    for side in ("low", "high"):
        key = side + "_coeff"
        if key in entry:
            block, = entry[key]
            sensor[key] = [_number(_one(block, f"c_x{i}")) for i in range(5)]
        key = side + "_resistance"
        if key in entry:
            value = _one(entry, key)
            if not re.fullmatch(r"NONE|PULL_(?:UP|DN)_\d{1,5}K?", value):
                raise ValueError
            sensor[key] = value
    return sensor


def definition_id(rows, problems):
    """`config_id`: the hash of what a definition says, recomputable from the stored definition."""
    lines = [",".join(sorted(BLOCKING.intersection(problems))) or "-"]
    for row in rows:
        identity = {k: v for k, v in row.items() if k != "sensor_digest" or "sensor" in row}
        lines.append(json.dumps(identity, sort_keys=True, separators=(",", ":")))
    return _hash("\n".join(lines).encode())


def parse(dfg, sfg):
    installation, library = _blocks(dfg), _blocks(sfg)
    if not {"ems1", "ems2"}.intersection(installation) or not library.get("sensor"):
        raise ConfigError("Choose USER_CONFIG.dfg and SENSOR_CONFIG.sfg from one SkyView export.")
    problems, sensors, slots = set(), {}, {}
    for entry in library["sensor"]:
        try:
            key = _one(entry, "id")
        except ValueError:
            raise ConfigError("Malformed sensor library.") from None
        if key:
            sensors[key] = entry if key not in sensors else None
    if not sensors:
        raise ConfigError("No SkyView sensor definitions.")
    for cal in installation.get("ems_user_cal", []):
        # Disabled slots can retain labels and point counts. Only an explicit
        # single valid=0 is safe to ignore.
        valid = cal.get("valid") if isinstance(cal, dict) else None
        if valid == ["1"]:
            problems.add("USER_CAL_PRESENT")
        elif valid != ["0"]:
            problems.add("MALFORMED_BLOCK")
    found_slot = False
    for block in ("ems1", "ems2"):
        for ems in installation.get(block, []):
            if not isinstance(ems, dict):
                raise ConfigError("Malformed EMS block.")
            for slot, inputs in ems.items():
                if not re.fullmatch(r"c37_p[1-9]\d?|can_[a-z0-9_]{1,32}", slot):
                    continue
                found_slot = True
                for item in inputs:
                    try:
                        if _one(item, "valid") == "0":
                            continue
                        if _one(item, "valid") != "1":
                            raise ValueError
                        if (block, slot) in slots:
                            problems.add("DUPLICATE_SLOT")
                            continue
                        key = _one(item, "id")
                        row = slots[block, slot] = {"block": block, "slot": slot}
                        if key in KNOWN and key in sensors:
                            row["sensor_id"] = key
                        else:
                            row["sensor_digest"] = _hash(key.encode())
                        if key not in sensors:
                            problems.add("UNKNOWN_SENSOR_ID")
                        elif sensors[key] is None:
                            problems.add("MALFORMED_BLOCK")
                        else:
                            row["sensor"] = _sensor(sensors[key])
                    except (ValueError, InvalidOperation):
                        problems.add("MALFORMED_BLOCK")
    if not found_slot:
        raise ConfigError("No supported SkyView inputs.")
    rows = [slots[k] for k in sorted(slots)]
    definition = {"config_id": definition_id(rows, problems), "assignments": rows, "problems": sorted(problems)}
    observation = {"observation_id": _hash(len(dfg).to_bytes(8, "big") + dfg + sfg),
                   "config_id": definition["config_id"], "imported_at": datetime.now(timezone.utc).isoformat()}
    try:
        version = re.match(r"(\d{1,3}\.\d{1,3})\b", _one(installation, "version"))
    except ValueError:
        raise ConfigError("Malformed SkyView configuration block.") from None
    if version:
        observation["firmware"] = version[1]
    return definition, observation


# ── The document's state (Spec 19 §4.1) ──────────────────────────────────────

class _Bad(Exception):
    """Why a document isn't valid: a rule, and a path of schema keys and
    indices only — never a value, nor a key the schema doesn't know."""
    def __init__(self, rule, path=""):
        super().__init__(rule)
        self.reason = rule + (f": {path}" if path else "")


_ID = re.compile(r"[0-9a-f]{64}")
_SLOT = re.compile(r"c37_p[1-9]\d?|can_[a-z0-9_]{1,32}")
_NUMBER = re.compile(r"-?\d{1,200}(\.\d{1,200})?")
_PULL = re.compile(r"NONE|PULL_(?:UP|DN)_\d{1,5}K?")
_PROBLEMS = BLOCKING | {"UNKNOWN_SENSOR_ID"}


def _text(x):
    return isinstance(x, str)


def _filled(x):
    return isinstance(x, str) and bool(x)


def _match(pattern):
    return lambda x: isinstance(x, str) and pattern.fullmatch(x) is not None


def _one_of(names):
    return lambda x: isinstance(x, str) and x in names


def _when(x):
    try:
        return isinstance(x, str) and bool(_utc(x))
    except (ValueError, OverflowError):
        return False


def _object(x, path, required, optional=()):
    """`x` is an object with exactly these fields."""
    if not isinstance(x, dict):
        raise _Bad("bad_structure", path)
    for key, check in {**dict(required), **dict(optional)}.items():
        at = f"{path}.{key}" if path else key
        if key not in x:
            if key in dict(required):
                raise _Bad("bad_structure", at)
        elif not check(x[key]):
            raise _Bad("bad_structure", at)
    if not set(x) <= set(dict(required)) | set(dict(optional)):
        raise _Bad("bad_structure", path or "document")


def _items(x, path, least=0):
    if not isinstance(x, list) or len(x) < least:
        raise _Bad("bad_structure", path)
    return [(v, f"{path}[{i}]") for i, v in enumerate(x)]


def _texts(x, path, least=0):
    for v, at in _items(x, path, least):
        if not isinstance(v, str):
            raise _Bad("bad_structure", at)


def _any(_):
    return True                                                # its own check follows


def _check_definition(d, path):
    _object(d, path, {"config_id": _match(_ID), "assignments": _any, "problems": _any})
    for v, at in _items(d["problems"], path + ".problems"):
        if not _one_of(_PROBLEMS)(v):
            raise _Bad("bad_structure", at)
    for row, at in _items(d["assignments"], path + ".assignments"):
        _object(row, at, {"block": _one_of(("ems1", "ems2")), "slot": _match(_SLOT)},
                {"sensor_id": _one_of(KNOWN), "sensor_digest": _match(_ID), "sensor": _any})
        if "sensor" in row:
            pulls = {side + "_resistance": _match(_PULL) for side in ("low", "high")}
            coeffs = {side + "_coeff": lambda x: isinstance(x, list) and len(x) == 5 and all(map(_match(_NUMBER), x))
                      for side in ("low", "high")}
            _object(row["sensor"], at + ".sensor",
                    {"function": _one_of(FUNCTIONS),
                     "names": lambda x: isinstance(x, list) and all(map(_one_of(LABELS), x)),
                     "differential": lambda x: type(x) is int and x in (0, 1)},
                    {**{k: _match(_NUMBER) for k in NUMBERS}, **coeffs, **pulls})
    if definition_id(d["assignments"], d["problems"]) != d["config_id"]:
        raise _Bad("bad_definition", path)
    return d["config_id"]


def _check_observations(rows, path, least=0):
    named = []
    for o, at in _items(rows, path, least):
        _object(o, at, {"observation_id": _filled, "config_id": _filled, "imported_at": _text},
                {"exported_at": _when, "exported_at_source": _text, "firmware": _text})
        if not is_barrier(o):
            named.append((o["config_id"], at + ".config_id"))
    return named


def _validated(doc):
    """`doc`, with every export time written one way; raises _Bad. What an
    older engine can leave (overlapping groups, missing ids, edited
    barriers, a definition kept only in `held`) is valid here: reconcile
    repairs it (Spec 02 §6.9)."""
    if not isinstance(doc, dict):
        raise _Bad("bad_structure", "document")
    v2 = "version" in doc
    _object(doc, "", {"groups": _any, **({"version": lambda v: v == VERSION and type(v) is int, "alias_basis": _any, "held": _any}
                                        if v2 else {})})
    defined, named = set(), []
    for g, at in _items(doc["groups"], "groups"):
        _object(g, at, {"aircraft_idents": _any, "configurations": _any, "observations": _any, "assignments": _any})
        _texts(g["aircraft_idents"], at + ".aircraft_idents", 1)
        for d, where in _items(g["configurations"], at + ".configurations"):
            defined.add(_check_definition(d, where))
        named += _check_observations(g["observations"], at + ".observations")
        for a, where in _items(g["assignments"], at + ".assignments"):
            _object(a, where, {"config_id": _filled, "flight_ids": _any},
                    {"assignment_id": _filled, "created_at": lambda x: x is None or _when(x)})
            _texts(a["flight_ids"], where + ".flight_ids")
            named.append((a["config_id"], where + ".config_id"))
    if v2:
        for alias, at in _items(doc["alias_basis"], "alias_basis"):
            _texts(alias, at)
        _object(doc["held"], "held", {"detached": _any, "time_disputes": _any})
        for r, at in _items(doc["held"]["detached"], "held.detached"):
            _object(r, at, {"detached_id": _filled, "detached_from": _any, "configurations": _any, "observations": _any})
            _texts(r["detached_from"], at + ".detached_from", 1)
            for d, where in _items(r["configurations"], at + ".configurations"):
                defined.add(_check_definition(d, where))
            named += _check_observations(r["observations"], at + ".observations")
        for t, at in _items(doc["held"]["time_disputes"], "held.time_disputes"):
            _object(t, at, {"observation_id": _filled, "config_id": _filled, "group": _any, "definition": _any,
                            "candidates": _any})
            _texts(t["group"], at + ".group", 1)
            defined.add(_check_definition(t["definition"], at + ".definition"))
            mine = _check_observations(t["candidates"], at + ".candidates", 2)
            same = {t["config_id"], t["definition"]["config_id"], *(c for c, _ in mine)}
            times = {_utc(c["exported_at"]) for c in t["candidates"] if c.get("exported_at")}
            if len(same) != 1 or len(times) < 2 or any(c["observation_id"] != t["observation_id"] for c in t["candidates"]):
                raise _Bad("bad_reference", at)
    for key, where in named:
        if key not in defined:
            raise _Bad("bad_reference", where)
    doc = copy.deepcopy(doc)
    held = doc.get("held") or {}
    for rows in ([g["observations"] for g in doc["groups"]] + [r["observations"] for r in held.get("detached", [])]
                 + [t["candidates"] for t in held.get("time_disputes", [])]):
        for o in rows:
            if o.get("exported_at"):
                o["exported_at"] = _stamp(o["exported_at"])
    return doc


_UNREADABLE = object()


def _bytes(path):
    """The file's exact bytes; None when there is none; _UNREADABLE."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE


@dataclass(frozen=True)
class ConfigState:
    kind: str                                  # absent | valid | damaged | unsupported
    basis: str                                 # what an assessment computed from this state records
    data: object = None                        # the exact bytes the state was computed from
    aliases: list = field(default_factory=list)
    doc: dict = field(default_factory=lambda: {"groups": []})   # valid: the reconciled view; never changed in place
    stored: Optional[dict] = None              # valid: the document as stored
    reason: Optional[str] = None               # damaged: the rule and a path; unsupported: the version
    origins: dict = field(default_factory=dict)      # a split part's id -> the assignment it came from
    unplaced: frozenset = frozenset()          # recordings a split couldn't place: not in the workspace

    @property
    def configured(self) -> bool:
        """Any evidence at all. Without it nothing is marked, as with no file."""
        held = self.doc.get("held") or {}
        return bool(self.doc["groups"] or held.get("detached") or held.get("time_disputes"))

    @property
    def status(self) -> Optional[dict]:
        """`aircraft_config_status` (Spec 01 §7): only when there is something to say."""
        return {"state": self.kind, "reason": self.reason} if self.kind in ("damaged", "unsupported") else None


class _Idents:
    """A recording's own tail number, and what was asked (Spec 02 §5.6)."""
    def __init__(self, root):
        self.root, self.seen = root, {}

    def __call__(self, fid) -> Optional[str]:
        from . import workspace as ws
        if fid not in self.seen:
            self.seen[fid] = ws.recorded_ident(self.root, fid)
        return self.seen[fid]


def alias_closure(aliases) -> list:
    """`closure` of a settings document's aliases, whatever it holds."""
    return closure([i for i in alias if isinstance(i, str)] for alias in aliases or [] if isinstance(alias, list))


def _aliases(root) -> Optional[list]:
    """The workspace's alias closure; None while settings.json is half
    written (an older engine writes it in place) — never "no aliases"."""
    from . import workspace as ws
    try:
        return alias_closure(ws.load_workspace_settings(root).aircraft_aliases)
    except ValueError:
        return None


_CACHE: dict = {}                              # root -> (bytes hash, aliases, idents asked, state)
_READS = 3


def config_state(root) -> ConfigState:
    """The one reader of aircraft_config.json. Never writes and never waits
    for the configuration lock. The configuration and the aliases are read
    as a matching pair: configuration, settings, configuration again."""
    root = Path(root)
    path = root / DOCUMENT
    for attempt in range(_READS):
        if attempt:
            time.sleep(0.02)
        data = _bytes(path)
        aliases = _aliases(root)
        if aliases is not None and _bytes(path) == data:
            break
    else:
        raise ConfigBusy("The workspace's settings are being changed. Try again in a moment.")
    digest = _hash(data) if isinstance(data, bytes) else None

    def basis(kind):
        return _hash(json.dumps([kind, digest, aliases, RULES], separators=(",", ":")).encode())
    if data is None:
        return ConfigState("absent", basis("absent"), None, aliases)
    if data is _UNREADABLE:
        return ConfigState("damaged", basis("damaged"), data, aliases, reason="unreadable")
    hit = _CACHE.get(str(root))
    if hit and hit[0] == digest and hit[1] == aliases:
        again = _Idents(root)
        if all(again(fid) == ident for fid, ident in hit[2].items()):
            return hit[3]
    idents = _Idents(root)
    try:
        try:
            doc = json.loads(data)
        except (ValueError, RecursionError):
            raise _Bad("not_json") from None
        version = doc.get("version") if isinstance(doc, dict) else None
        if type(version) is int and version > VERSION:
            state = ConfigState("unsupported", basis("unsupported"), data, aliases, reason=f"version {version}")
        else:
            view, origins = reconcile(_validated(doc), aliases, idents)
            state = ConfigState("valid", basis("valid"), data, aliases, doc=view, stored=doc, origins=origins,
                                unplaced=frozenset(f for f, ident in idents.seen.items() if ident is None))
    except _Bad as bad:
        state = ConfigState("damaged", basis("damaged"), data, aliases, reason=bad.reason)
    _CACHE[str(root)] = (digest, aliases, dict(idents.seen), state)
    return state


REASONS = {"unreadable": "it can't be opened", "not_json": "it isn't complete JSON",
           "bad_structure": "its structure isn't right", "bad_reference": "it names something it doesn't contain",
           "bad_definition": "a sensor definition has been altered"}


def reason_text(state) -> str:
    rule, _, path = (state.reason or "").partition(": ")
    return REASONS.get(rule, rule) + (f", at {path}" if path else "")


def usable(state) -> ConfigState:
    """`state` when its document can be shown and changed; else raise."""
    if state.kind == "damaged":
        raise ConfigDamaged(f"{DOCUMENT} can't be read ({reason_text(state)}). It has been left as it is. SkyView "
                            "fuel-pressure results show as unverified until it's fixed. Restore the file from a "
                            "backup, or set it aside in Settings and start again.")
    if state.kind == "unsupported":
        raise ConfigUnsupported("This configuration was written by a newer version of SlingologyEIS. "
                                "Update the app to change it.")
    return state


def group_for(doc, ident):
    matches = [g for g in doc["groups"] if ident in g["aircraft_idents"]]
    return matches[0] if len(matches) == 1 else None


def _utc(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("no time zone")
    return dt.astimezone(timezone.utc)


def _stamp(value):
    """An export time as stored: UTC, to the minute as SkyView gives it."""
    dt = _utc(value)
    return dt.isoformat(timespec="minutes") if not (dt.second or dt.microsecond) else dt.isoformat()


def _bracket(group, timing):
    if not timing.get("start_recorded") or timing.get("time_source") != "gps":
        return None
    start, end = (_utc(timing[k]) for k in ("start_utc", "end_utc"))
    if end < start:
        return None
    points = {}
    for obs in group["observations"]:
        if obs.get("exported_at"):
            points.setdefault(_utc(obs["exported_at"]), set()).add(obs["config_id"])
    before = None
    for minute, keys in sorted(points.items()):
        if minute < start:
            before = keys
        elif minute <= end:
            return None
        else:
            return next(iter(keys)) if len(keys) == 1 and keys == before else None
    return None


def applicable(group, fid, timing):
    bracket = _bracket(group, timing)
    chosen = {a["config_id"] for a in group["assignments"] if fid in a["flight_ids"]}
    if len(chosen) > 1 or (chosen and bracket and bracket not in chosen):
        return "conflicting", None
    if chosen:
        return "confirmed", next(iter(chosen))
    return ("bracketed", bracket) if bracket else ("unknown", None)


def sender(definition):
    """Return one unambiguous analog input and presence of a MAP source."""
    if not definition or BLOCKING.intersection(definition["problems"]):
        return None, False
    candidates, manifold = [], False
    for row in definition["assignments"]:
        sensor = row.get("sensor", {})
        names = sensor.get("names", [])
        if (row["slot"] == "can_map" and sensor) or ("MAP" in names and sensor.get("function") == "PRESSURE"):
            manifold = True
        if row["slot"].startswith("c37_") and "FUEL" in names and sensor.get("function") == "PRESSURE":
            candidates.append(row)
    return candidates[0] if len(candidates) == 1 else None, manifold


PLAIN = "FUEL_SENSOR_ENTRY_PLAIN"


def evaluate(fa, doc):
    """Re-evaluate only the configuration-dependent assessment, from the
    reconciled document. Never change measurements."""
    header = fa.header
    ref = header.get("skyview_pressure")
    if ref is None:
        return
    fa.quality = [q for q in fa.quality if q["code"] != PLAIN]
    ref.pop("assessment", None)
    group = group_for(doc, header["aircraft"].get("ident") or "")
    held = doc.get("held") or {}
    if not (doc["groups"] or held.get("detached") or held.get("time_disputes")):
        return
    if not group:
        ref["assessment"] = {"applicability": "unknown", "config_id": None, "state": "Unverified",
                             "map_present": False}
        return
    status, key = applicable(group, fa.flight_id, header.get("recording_time", {}))
    definition = next((d for d in group["configurations"] if d["config_id"] == key), None)
    row, manifold = sender(definition)
    result = ref["assessment"] = {"applicability": status, "config_id": key, "state": "Unverified",
                                  "map_present": manifold}
    if not row:
        return
    diff = row["sensor"]["differential"]
    result.update(slot=row["block"] + "/" + row["slot"], differential=diff)
    if not diff and ref["requires_manifold"]:
        fa.quality.append({"code": PLAIN, "scope": "file", "severity": "warn",
                           "message": "SkyView uses a plain fuel-pressure entry. This engine requires a manifold reference. Check the DIFF setting."})
    if not manifold or not ref["has_readings"] or not ref["requires_manifold"]:
        return
    expected = "manifold" if diff else "outside_air"
    if ref["inference"] not in ("unknown", expected):
        result["state"] = "Conflicting — unverified"
    else:
        result["state"] = "Qualified" if diff else "Plain entry"


def apply_effective(fa, state) -> bool:
    """Give `fa` the assessment the current configuration state implies: what
    every reader sees (Spec 19 §4.1). True when the stored one differs. Only
    `assessment`, its source and the plain-entry warning are touched."""
    ref = fa.header.get("skyview_pressure")
    if ref is None:
        return False
    stored, quality = ref.get("assessment"), fa.quality
    if state.kind in ("damaged", "unsupported"):
        fa.quality = [q for q in quality if q["code"] != PLAIN]
        ref["assessment"] = {"applicability": "unknown", "config_id": None, "state": "Unverified", "map_present": False,
                             "reason": "config_" + state.kind}
    else:
        evaluate(fa, state.doc)
    now = ref.get("assessment")
    if now is not None:
        now["basis"] = state.basis
    stale = stored != now or quality != fa.quality
    ref.pop("assessment_source", None)
    if state.kind in ("damaged", "unsupported"):
        ref["assessment_source"] = "config_" + state.kind
    elif now is not None or stored is not None:
        ref["assessment_source"] = "recomputed" if stale else "stored"
    return stale


# ── Changing the document ────────────────────────────────────────────────────

_NO_FILE_LOCKS = {getattr(errno, n) for n in ("ENOLCK", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EINVAL") if hasattr(errno, n)}
_IN_PYODIDE = sys.platform in ("emscripten", "wasi")


def _try_file_lock(f) -> bool:
    try:
        import fcntl
    except ImportError:                        # Windows
        import msvcrt
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError as e:
        if e.errno in _NO_FILE_LOCKS:
            return True                        # a file system without locks: the byte check still applies
        raise


_HELD_BY_US: set = set()                       # guarded by LOCK


@contextmanager
def config_lock(root):
    """The one writer of aircraft_config.json: among this process's threads,
    and among processes (the page's server, Claude Desktop, the CLI) by a
    lock the operating system releases when a process ends. Re-entrant.
    In the browser each tab is its own host and has no file locks; there
    only the byte check before a replace applies."""
    busy = ConfigBusy("Another SlingologyEIS window or tool is changing this workspace's configuration. "
                      "Nothing was changed. Try again in a moment.")
    if _IN_PYODIDE:
        yield
        return
    if not LOCK.acquire(timeout=LOCK_WAIT_S):
        raise busy
    try:
        root = Path(root).resolve()
        if root in _HELD_BY_US:
            yield
            return
        folder = root.parent / ".eis-transactions" / root.name
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "config.lock", "a+b") as f:      # never deleted; closing it releases the lock
            deadline = time.monotonic() + LOCK_WAIT_S
            while not _try_file_lock(f):
                if time.monotonic() > deadline:
                    raise busy
                time.sleep(0.05)
            _HELD_BY_US.add(root)
            try:
                yield
            finally:
                _HELD_BY_US.discard(root)
    finally:
        LOCK.release()


def _save(root, doc):
    from . import workspace as ws
    ws.replace_bytes(root / DOCUMENT, json.dumps(doc, sort_keys=True).encode())


def _write(root, change: Callable[[ConfigState], Optional[dict]]) -> bool:
    """Under the lock: `change(state)` gives the new document, or None for no
    change. Just before it replaces the file, the file must still be the one
    `state` was read from; if an older engine wrote meanwhile, start over
    once. True when written."""
    from . import workspace as ws
    for _ in range(2):
        state = usable(config_state(root))
        doc = change(state)
        if doc is None:
            return False
        if state.origins:
            # A split part's Journal entry takes its original's note, which
            # is only known until the split is stored.
            ws.sync_aircraft_journal(root, state)
        undated = [a for g in doc["groups"] for a in g["assignments"] if not a.get("created_at")]
        if undated:
            dates = ws.aircraft_journal_dates(root)
            for a in undated:
                a["created_at"] = dates.get(REF + a["assignment_id"]) or _now()
        if _bytes(root / DOCUMENT) == state.data:
            _save(root, doc)
            return True
    raise ConfigBusy("Another version of SlingologyEIS is changing this configuration. Nothing was changed. "
                     "Try again in a moment.")


def _to_store(state) -> Optional[dict]:
    """The reconciled document, when the stored one differs from it. Not
    while a split names recordings that aren't in the workspace: an import's
    logs may still be on their way, and only a recording says whose it is."""
    if state.stored is None or state.unplaced or canon(state.stored) == canon(state.doc):
        return None
    return copy.deepcopy(state.doc)


def persist(root) -> bool:
    """Store the reconciled document when it differs from the stored one: a
    version 1 file converted, an alias change applied, an older engine's
    edit repaired. Changes nothing any reader sees."""
    with config_lock(root):
        return config_state(root).kind == "valid" and _write(root, _to_store)


def settle(root) -> None:
    """`persist`, then bring the cached assessments up to date: at the end of
    a Sync and after an alias change. Everything here can be interrupted or
    fail without changing what is shown, so a failure never fails the
    operation it follows; the next one does it."""
    from . import workspace as ws
    try:
        persist(root)
        ws.refresh_assessments(root)
    except (ConfigFault, OSError) as e:
        print(f"slingology-eis: configuration bookkeeping left for the next Sync ({type(e).__name__})", file=sys.stderr)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _export_time(value):
    """A pilot's export time: None, or one with a time zone."""
    if not value:
        return None
    if not isinstance(value, str):
        raise ConfigError("Check the export time.")
    try:
        return _stamp(value)
    except (ValueError, OverflowError) as e:
        raise ConfigError("Confirm the time zone of the export." if "time zone" in str(e) else "Check the export time.") from None


def _date(obs, when):
    if when:
        obs.update(exported_at=when, exported_at_source="pilot")
    else:
        obs.pop("exported_at", None)
        obs.pop("exported_at_source", None)


def _clear(group, ids, keep=None):
    """Take recordings out of every assignment but those to configuration `keep`."""
    for a in group["assignments"]:
        if a["config_id"] != keep:
            a["flight_ids"] = sorted(set(a["flight_ids"]) - ids)
    group["assignments"] = [a for a in group["assignments"] if a["flight_ids"]]


def decisions(state):
    """Each assignment in force: (Journal reference, title, assignment)."""
    for group in state.doc["groups"]:
        for a in group["assignments"]:
            yield (REF + a["assignment_id"],
                   f"Aircraft configuration — {a['config_id'][:10]} applies to {len(a['flight_ids'])} recording(s)", a)


def _required(params, key, message):
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise ConfigError(message)
    return value


def _read_pair(params):
    files = params.get("files")
    if not isinstance(files, list) or not all(
            isinstance(f, dict) and isinstance(f.get("filename"), str) and isinstance(f.get("content"), bytes) for f in files):
        raise ConfigError("Choose a DFG and SFG together.")
    pair = {f["filename"].lower().rsplit(".", 1)[-1]: f["content"] for f in files}
    if len(files) != 2 or set(pair) != {"dfg", "sfg"}:
        raise ConfigError("Choose a DFG and SFG together.")
    return parse(pair["dfg"], pair["sfg"])


ACTIONS = ("import", "date", "assign", "remove", "attach", "remove_detached", "resolve_time", "set_aside")


def _change(doc, group, params, eligible, pair):
    """One action on `doc` in place; its outcome. `group` is the live group of
    the aircraft it names (None for an action on a held record alone)."""
    action = params["action"]
    held = doc["held"]
    if action == "remove_detached":
        key = _required(params, "detached_id", "Choose the exports to remove.")
        if all(r["detached_id"] != key for r in held["detached"]):
            raise ConfigNotFound("Those exports are no longer listed.")
        held["detached"] = [r for r in held["detached"] if r["detached_id"] != key]
        return {}
    defs, observations = group["configurations"], group["observations"]
    disputes = [t for t in held["time_disputes"] if t["group"] == group["aircraft_idents"]]
    if action == "import":
        definition, obs = pair
        when = _export_time(params.get("exported_at"))
        if any(o["observation_id"] == obs["observation_id"] for o in observations + disputes):
            return {"result": "already_present", **({"exported_at_ignored": True} if when else {})}
        _date(obs, when)
        if not any(d["config_id"] == definition["config_id"] for d in defs):
            defs.append(definition)
        observations.append(obs)
        return {"result": "added"}
    if action in ("date", "resolve_time"):
        key = _required(params, "observation_id", "Choose an export.")
        when = _export_time(params.get("exported_at"))
        if action == "date":
            obs = next((o for o in observations if o["observation_id"] == key and not is_barrier(o)), None)
            if obs is None:
                raise ConfigNotFound("That export is no longer listed for this aircraft.")
            _date(obs, when)
            return {}
        dispute = next((t for t in disputes if t["observation_id"] == key), None)
        if dispute is None:
            raise ConfigNotFound("That export's time is no longer in question.")
        kept = next((c for c in dispute["candidates"] if c["exported_at"] == when), None)
        if kept is None:
            raise ConfigError("Choose one of the times recorded for this export.")
        held["time_disputes"].remove(dispute)
        observations.append({**kept, "exported_at_source": "pilot"})
        return {}
    if action == "assign":
        ids = params.get("flight_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids) or not set(ids) <= eligible:
            raise ConfigError("Select current SkyView recordings of this aircraft.")
        key = params.get("config_id")
        if key and not any(d["config_id"] == key for d in defs):
            raise ConfigError("Select a configuration of this aircraft.")
        _clear(group, set(ids), keep=key)
        same = [a for a in group["assignments"] if a["config_id"] == key]
        new = set(ids).difference(*(a["flight_ids"] for a in same))
        if key and new:
            if same:                           # it keeps its id, date and Journal note
                same[0]["flight_ids"] = sorted(new.union(same[0]["flight_ids"]))
            else:
                group["assignments"].append({"assignment_id": "as-" + uuid.uuid4().hex, "created_at": _now(),
                                             "config_id": key, "flight_ids": sorted(new)})
        return {}
    if action == "remove":
        key = _required(params, "config_id", "Choose a configuration to remove.")
        if all(d["config_id"] != key for d in defs):
            raise ConfigNotFound("That configuration is no longer listed for this aircraft.")
        group["configurations"] = [d for d in defs if d["config_id"] != key]
        group["observations"] = [o for o in observations if o["config_id"] != key]
        group["assignments"] = [a for a in group["assignments"] if a["config_id"] != key]
        held["time_disputes"] = [t for t in held["time_disputes"] if t not in disputes or t["config_id"] != key]
        return {}
    assert action == "attach", action
    key = _required(params, "detached_id", "Choose the exports to attach.")
    record = next((r for r in held["detached"] if r["detached_id"] == key), None)
    if record is None:
        raise ConfigNotFound("Those exports are no longer listed.")
    held["detached"].remove(record)
    have = {d["config_id"] for d in defs}
    defs.extend(d for d in record["configurations"] if d["config_id"] not in have)
    observations.extend(record["observations"])              # an export now here at two times becomes a dispute
    return {}


def _set_aside(root):
    """The one change allowed on a damaged file: rename it, unread and whole,
    to a name nothing has."""
    state = config_state(root)
    if state.kind != "damaged":
        usable(state)
        raise ConfigError("The configuration file isn't damaged, so there is nothing to set aside.")
    base = "aircraft_config.damaged-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    names = (base + (f"-{n}" if n > 1 else "") + ".json" for n in range(1, 1000))
    target = next(root / n for n in names if not os.path.lexists(root / n))
    try:
        os.rename(root / DOCUMENT, target)
    except OSError as e:
        raise ConfigDamaged(f"{DOCUMENT} couldn't be set aside ({e.strerror or type(e).__name__}). It has been left "
                            "as it is.") from None
    return {"result": "set_aside", "filename": target.name}


def _aircraft(root, state):
    """(aircraft group -> its SkyView recordings) for every aircraft with a
    recording here or a configuration."""
    from . import workspace as ws
    flights: dict = {tuple(g["aircraft_idents"]): {} for g in state.doc["groups"]}
    for fa in ws.load_all_flight_analyses(root):
        if "recording_time" not in fa.header:
            imp = ws.analysed_import(ws.load_sources(root, fa.flight_id))
            if not imp or imp.via != "dynon":
                continue
        flights.setdefault(owner_of(fa.header["aircraft"].get("ident") or "", state.aliases), {})[fa.flight_id] = fa
    return flights


def _view(root, state):
    """What Settings → Aircraft shows. Barrier rows are the file's business;
    the pilot sees the dispute they stand for."""
    live = {tuple(g["aircraft_idents"]): g for g in state.doc["groups"]}
    held = state.doc.get("held") or {"detached": [], "time_disputes": []}
    groups = []
    for ids, flights in _aircraft(root, state).items():
        g = live.get(ids) or {"configurations": [], "observations": [], "assignments": []}
        observations = sorted((o for o in g["observations"] if not is_barrier(o)), key=lambda o: o["imported_at"])
        first: dict = {}
        for o in observations:
            first.setdefault(o["config_id"], len(first))
        groups.append({
            "aircraft_idents": list(ids), "observations": observations, "assignments": g["assignments"],
            "configurations": sorted(g["configurations"], key=lambda d: first.get(d["config_id"], len(first))),
            "recordings": sorted(({"flight_id": fid, "date": fa.header["start_utc"],
                                   "recorded": fa.header.get("recording_time", {}).get("start_recorded", False),
                                   "pressure": fa.header.get("skyview_pressure")} for fid, fa in flights.items()),
                                 key=lambda r: r["date"])})
    return {"groups": groups, "held": held}


def settings(root, params):
    """The `aircraft_config` operation: the view, after one change if
    `action` names one. The document is the decision and is written first;
    the cached assessments follow from it."""
    from . import workspace as ws
    root = Path(root)
    action = params.get("action")
    if not action:
        return _view(root, usable(config_state(root)))
    if action not in ACTIONS:
        raise ConfigError("Unsupported configuration action.")
    pair = _read_pair(params) if action == "import" else None
    outcome: dict = {}
    with config_lock(root):
        if action == "set_aside":
            outcome = _set_aside(root)
        else:
            def change(state):
                nonlocal outcome
                doc = copy.deepcopy(state.doc)
                doc.setdefault("held", {"detached": [], "time_disputes": []})
                group, eligible = None, set()
                if action != "remove_detached":
                    flights = _aircraft(root, state)
                    idents = params.get("aircraft_idents")
                    if (not isinstance(idents, list) or not all(isinstance(i, str) for i in idents)
                            or tuple(idents) not in flights):
                        raise ConfigError("Select an aircraft in this workspace.")
                    group = next((g for g in doc["groups"] if g["aircraft_idents"] == idents), None)
                    if group is None:
                        group = {"aircraft_idents": idents, "configurations": [], "observations": [], "assignments": []}
                        doc["groups"].append(group)
                    eligible = {fid for fid, fa in flights[tuple(idents)].items() if "skyview_pressure" in fa.header}
                said = _change(doc, group, params, eligible, copy.deepcopy(pair))
                new, _ = reconcile(doc, state.aliases, _Idents(root))
                same = canon(new) == canon(reconcile(state.doc, state.aliases, _Idents(root))[0])
                outcome = {"result": "unchanged" if same else "updated", **said}
                return _to_store(state) if same else new
            _write(root, change)
    ws.refresh_assessments(root, quietly=True)
    return {**_view(root, config_state(root)), "outcome": outcome}


def reset(root, assignment_id):
    """*Reset* one assignment, by its id: whether or not its recordings are
    still here or still eligible."""
    from . import workspace as ws

    def change(state):
        doc = copy.deepcopy(state.doc)
        for g in doc["groups"]:
            kept = [a for a in g["assignments"] if a["assignment_id"] != assignment_id]
            if len(kept) != len(g["assignments"]):
                g["assignments"] = kept
                return reconcile(doc, state.aliases, _Idents(root))[0]
        raise ConfigNotFound("That aircraft configuration setting is no longer in force.")
    root = Path(root)
    with config_lock(root):
        _write(root, change)
    ws.refresh_assessments(root, quietly=True)
