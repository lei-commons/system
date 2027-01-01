"""Test helper: v2 and v3 of the same made-up days, built side by side, and published to folders as the bucket holds them."""

import copy
import json
import shutil

from lc_core import licence, snapshot_v3 as v3
from lc_core.publishing import load

from lc_publish import datasets as ds
from lc_publish.shards import shard_of
from lc_publish.snapshot import STATE_FILES, StateReader, build as build_v2, entity_row, merge, relationship_row, sources
from lc_publish.testing import World

SETTINGS = load().snapshots
SHARDS = 16
REGISTERED = sources()
ORDER, BY_ID = [s["id"] for s in REGISTERED], {s["id"]: s for s in REGISTERED}
OWN = ({"id": v3.OWN, "publisher": "lei-commons", "name": "Links between sources' records"},
       {"id": "CC-BY-4.0", "name": "Creative Commons Attribution 4.0 International", "version": "4.0",
        "url": "https://creativecommons.org/licenses/by/4.0/", "stated": True, "class": "open-attribution",
        "permissions": licence.permissions_for("open-attribution"), "attribution_text": "lei-commons, CC BY 4.0",
        "verified_by": "owner", "verified_on": "2026-12-06"})


def by_shard(records, n):
    return {k: v for k, v in records.items() if shard_of(k) % SHARDS == n}


class Days:
    """Builds v2 and v3 of each day side by side, each against its own day before."""

    def __init__(self, tmp_path, world=None, settings=SETTINGS, terms=None):
        self.tmp, self.world, self.settings = tmp_path, world or World(n=200), settings
        self.terms, self.v2, self.v3, self.day = terms or ds.terms(), None, None, 0
        self.read = {}  # {object: local path}, as the bucket would hold them

    def out(self, which, day=None):
        return self.tmp / f"{which}-{day or self.day}"

    def build(self, decided=None, name=None, fresh=False, **plan):
        """One more day, or today again into another folder (``name``)."""
        if not name:
            self.day += 1
            self.before = (self.v2, self.v3)
        date, (v2, v3_before) = f"2027-02-{self.day:02d}", self.before
        if fresh:
            v3_before = None
        v2_state = {k: StateReader(self.out("v2", self.day - 1) / "state" / f) for k, f in STATE_FILES.items()} if v2 else None
        if not name:
            self.v2 = build_v2(copy.deepcopy(self.world.sources), self.out("v2"), date, settings=self.settings, previous=v2,
                               state=v2_state, relationships=self.world.relationships, shards=SHARDS)
        decided = decided or ds.plan(date, v3_before, self.settings, v2=self.v2, shards=SHARDS, **plan)
        state = ds.State(self.out("v3", self.day - 1) / "state", v3_before, v2["snapshotRoot"]) if decided["base"] else None
        leis = {r["lei"]: d for d, r in self.rows().items() if r["lei"]}
        rels = self.world.relationships
        out = self.tmp / name if name else self.out("v3")
        m = ds.build({sid: (lambda n, r=r: copy.deepcopy(by_shard(r, n))) for sid, r in self.world.sources.items()}, out, date,
                     decided, settings=self.settings, terms=self.terms, own=OWN, v2_root=self.v2["snapshotRoot"],
                     previous=v3_before, state=state, v2_state=v2_state if state else None, shards=SHARDS, relationships=(
                         "gleif", lambda n: [relationship_row(k, v, leis) for k, v in sorted(by_shard(rels, n).items())]))
        if not name:
            self.v3 = m
            for d in m["datasets"]:
                for f in d["files"]:
                    if "object" in f:
                        self.read[f["object"]] = out / "parts" / f["name"]
                for f in d["changes"]["files"]:
                    self.read[f["object"]] = out / "day" / f["name"]
        return m

    def rows(self):
        """v2's rows today, {ID: row}."""
        return {d: entity_row(r, BY_ID) for d, r in merge(copy.deepcopy(self.world.sources), ORDER).items()}

    def publish(self):
        """Copy today to ``mirror("v2")`` and ``mirror("v3")``, laid out as in the bucket."""
        for which, m in (("v2", self.v2), ("v3", self.v3)):
            out, to = self.out(which), self.mirror(which)
            if which == "v2":
                files = [(("day" if f["object"].startswith(m["date"]) else "parts"), f) for f in m["files"]]
            else:
                files = [("parts", f) for d in m["datasets"] for f in d["files"] if "object" in f]
                files += [("day", f) for d in m["datasets"] for f in d["changes"]["files"] + d["documents"]
                          if f["object"].startswith(m["date"])]
            for folder, f in files:
                target = to / f["object"]
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(out / folder / f["name"], target)
            (to / m["date"]).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(out / "manifest.json", to / m["date"] / "manifest.json")

    def mirror(self, which):
        return self.tmp / f"bucket-{which}"

    def manifest(self, date, edit=None):
        """The published v3 manifest of a day, after ``edit`` has changed it, if given."""
        path = self.mirror("v3") / date / "manifest.json"
        m = json.loads(path.read_text())
        if edit:
            edit(m)
            path.write_text(json.dumps(m))
        return m
