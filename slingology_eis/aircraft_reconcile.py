"""
Whose configuration evidence is whose (Spec 19 §4, Spec 02 §6.9): the pure
part. No file, clock or random number is read here, so every reader, on
every host and whatever the order of the file, computes the same document
and the same ids.

The stored document keeps two halves. `groups` is live, and is exactly what
an engine that knows only version 1 evaluates; `held` is evidence that
isn't settled (exports detached when an alias was removed, one export
recorded with two times), which must never qualify a recording. A disputed
time appears in `groups` only as *barrier* rows, which block.
"""
from __future__ import annotations

import hashlib
import itertools
import json
from typing import Callable, Iterable, Optional

HELD = "held:"
VERSION = 2


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _id(*parts) -> str:
    """A structured encoding (a JSON array), never delimiter concatenation."""
    return _sha(json.dumps(parts, separators=(",", ":"), ensure_ascii=True))


def canon(x) -> str:
    return json.dumps(x, sort_keys=True, separators=(",", ":"))


def legacy_id(idents: Iterable[str], config_id: str) -> str:
    """The id of an assignment stored without one: the Journal reference
    engines 1.3.8–1.3.10 give it, byte for byte."""
    return _sha(json.dumps([list(idents), config_id]))


def closure(aliases: Iterable[Iterable[str]]) -> list[list[str]]:
    """The aircraft with more than one tail number: alias sets that share a
    member are one aircraft."""
    sets: list[set] = []
    for alias in aliases:
        s = set(alias)
        for other in [t for t in sets if t & s]:
            s |= other
            sets.remove(other)
        sets.append(s)
    return sorted(sorted(s) for s in sets if len(s) > 1)


def owner_of(ident: str, closed: list[list[str]]) -> tuple[str, ...]:
    """The one aircraft group a tail number belongs to."""
    return next((tuple(s) for s in closed if ident in s), (ident,))


def is_barrier(observation: dict) -> bool:
    return observation["observation_id"].startswith(HELD)


def barrier_rows(minute: str) -> list[dict]:
    """Two rows per disputed minute: one observation_id, two config_ids no
    definition has. 1.3.10's *Save time* finds a row by observation_id and
    so can only ever move the first; the second keeps the barrier."""
    h = _sha(json.dumps(["barrier", minute]))[:24]
    return [{"observation_id": HELD + h, "config_id": f"held-barrier:{h}:{side}", "exported_at": minute,
             "exported_at_source": "pilot", "imported_at": minute} for side in "ab"]


def _merge_copies(copies: list[dict]) -> tuple[Optional[dict], Optional[list[dict]]]:
    """Copies of one export: (the one to keep, None), or (None, one per time)
    when they disagree. An undated copy is no statement."""
    copies = sorted(copies, key=canon)
    times = sorted({o["exported_at"] for o in copies if o.get("exported_at")})

    def pick(t):
        return next(o for o in copies if o.get("exported_at") == t)
    if len(times) > 1:
        return None, [pick(t) for t in times]
    return (pick(times[0]) if times else copies[0]), None


def _assign_ids(entries: Iterable[tuple], kind: str) -> list[tuple]:
    """entries: (stored id or None, seed, content, record). Stored ids are
    placed first, in canonical order; a clash or a derived id takes the
    smallest free ordinal. The order of the input never matters."""
    taken: set = set()
    out = []
    for fixed, seed, content, rec in sorted(entries, key=lambda e: (e[0] is None, e[0] or "", canon(e[1]), canon(e[2]))):
        if fixed and fixed not in taken:
            new = fixed
        else:
            base = [kind, "clash", fixed, content] if fixed else [kind, *seed]
            new = next(i for i in (kind + "-" + _id(*base, k) for k in itertools.count()) if i not in taken)
        taken.add(new)
        out.append((new, rec))
    return out


def _detached_content(r: dict) -> list:
    return [r["detached_from"], [d["config_id"] for d in r["configurations"]],
            sorted([o["observation_id"], o.get("exported_at")] for o in r["observations"])]


def reconcile(doc: dict, aliases: Iterable[Iterable[str]],
              ident_of: Callable[[str], Optional[str]]) -> tuple[dict, dict[str, str]]:
    """The version 2 document `doc` stands for under these aliases, and
    {id of a new part: id of the assignment it was split from}.

    `doc`: version 1, or version 2 as written by this version or edited by
    an older one. `ident_of`: a recording's own tail number, None when it
    isn't in the workspace; asked only for an assignment whose group splits.

    - one live group per aircraft: re-keyed, or several merged;
    - one export with two times → a time dispute, with barriers;
    - a group whose members are now separate aircraft is split: assignments
      follow their recordings and keep their definition, exports are detached.
    """
    closed = closure(aliases)
    held = doc.get("held") or {}
    defs: dict[str, dict] = {}                 # every definition in the document, by its content id
    for d in ([d for g in doc["groups"] for d in g["configurations"]]
              + [d for r in held.get("detached", []) for d in r["configurations"]]
              + [t["definition"] for t in held.get("time_disputes", [])]):
        defs.setdefault(d["config_id"], d)

    live: dict[tuple, dict] = {}
    detach: dict[tuple, dict] = {}
    assigns: dict[str, tuple] = {}

    def group(key):
        return live.setdefault(key, {"defs": set(), "obs": {}})

    def detaching(idents):
        return detach.setdefault(tuple(sorted(idents)), {"defs": set(), "obs": {}})

    for g in doc["groups"]:
        targets = sorted({owner_of(i, closed) for i in g["aircraft_idents"]})
        observations = [o for o in g["observations"] if not is_barrier(o)]     # barriers are derived, never trusted
        used = {a["config_id"] for a in g["assignments"]}
        stored = {d["config_id"] for d in g["configurations"]}
        if len(targets) == 1:
            into = group(targets[0])
            into["defs"] |= stored
        else:
            into = detaching(g["aircraft_idents"])
            into["defs"] |= (stored - used) | {o["config_id"] for o in observations}
            for t in targets:
                group(t)
        for o in observations:
            into["obs"].setdefault(o["observation_id"], []).append(o)
        for a in g["assignments"]:
            aid = a.get("assignment_id") or legacy_id(g["aircraft_idents"], a["config_id"])
            parts: dict[tuple, list] = {}
            for fid in sorted(set(a["flight_ids"])):
                ident = ident_of(fid) if len(targets) > 1 else None
                own = owner_of(ident, closed) if ident is not None else targets[0]
                parts.setdefault(own if own in targets else targets[0], []).append(fid)
            for i, t in enumerate(sorted(parts)):
                group(t)["defs"].add(a["config_id"])
                rec = {"created_at": a.get("created_at"), "config_id": a["config_id"], "flight_ids": parts[t]}
                fixed = aid if i == 0 else None
                assigns.setdefault(canon([fixed, aid, t, rec]),
                                   (fixed, ["split", aid, list(t)], [list(t), rec], (t, rec, aid)))

    disputes: dict[tuple, list] = {}
    for t in held.get("time_disputes", []):
        targets = sorted({owner_of(i, closed) for i in t["group"]})
        if len(targets) == 1:
            disputes.setdefault((targets[0], t["observation_id"]), []).extend(t["candidates"])
            group(targets[0])
        else:
            into = detaching(t["group"])
            into["defs"].add(t["config_id"])
            into["obs"].setdefault(t["observation_id"], []).extend(t["candidates"])
    for key, g in live.items():
        for oid, copies in list(g["obs"].items()):
            # A live copy of a disputed export joins the candidates; it doesn't settle the dispute.
            one, many = _merge_copies(copies + disputes.pop((key, oid), []))
            if many:
                disputes[key, oid] = many
                del g["obs"][oid]
            else:
                g["obs"][oid] = one
    held_disputes = []
    for (key, oid), copies in sorted(disputes.items()):
        _, many = _merge_copies(copies)
        config_id = many[0]["config_id"]
        group(key)["defs"].add(config_id)      # 1.3.10 drops a group with no definition, and its barriers with it
        held_disputes.append({"group": list(key), "observation_id": oid, "config_id": config_id,
                              "definition": defs[config_id], "candidates": many})

    detached = [{**r, "detached_from": sorted(r["detached_from"]),
                 "configurations": sorted(r["configurations"], key=lambda d: d["config_id"]),
                 "observations": sorted(r["observations"], key=canon)} for r in held.get("detached", [])]
    have = {canon(_detached_content(r)) for r in detached}
    entries = [(r["detached_id"], [], _detached_content(r), r) for r in detached]
    for idents, r in detach.items():
        if not r["defs"] and not r["obs"]:
            continue
        rec = {"detached_from": list(idents), "configurations": [defs[c] for c in sorted(r["defs"])],
               "observations": sorted((o for copies in r["obs"].values() for o in {canon(o): o for o in copies}.values()),
                                      key=canon)}
        content = _detached_content(rec)
        if canon(content) not in have:         # the same split again adds nothing
            entries.append((None, content, content, rec))
    detached = [{**r, "detached_id": i} for i, r in _assign_ids(entries, "dt")]

    assigned = _assign_ids(assigns.values(), "as")
    groups = []
    for key in sorted(live):
        g = live[key]
        minutes = sorted({c["exported_at"] for (k, _), copies in disputes.items() if k == key for c in copies})
        mine = sorted(({"assignment_id": i, **rec} for i, (t, rec, _) in assigned if t == key), key=canon)
        if g["defs"] or g["obs"] or mine:
            groups.append({
                "aircraft_idents": list(key), "configurations": [defs[c] for c in sorted(g["defs"])],
                "observations": sorted(g["obs"].values(), key=canon) + [r for m in minutes for r in barrier_rows(m)],
                "assignments": mine})
    origins = {i: aid for i, (_t, _rec, aid) in assigned if i != aid}
    return ({"version": VERSION, "alias_basis": closed, "groups": groups,
             "held": {"detached": sorted(detached, key=lambda r: r["detached_id"]), "time_disputes": held_disputes}},
            origins)
