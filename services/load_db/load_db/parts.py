"""Keeps each source's own values beside the directory, from snapshot v3 (config/publishing.yaml ``load.parts: beside``;
lc_directory.parts says what is kept and how it is checked).

The directory comes first, always. Nothing here raises: a problem is logged (``parts-stale``, ``parts-failed``), the site stops
offering what needs the parts, and the next run fills them again.
"""

from __future__ import annotations

import json
import tempfile
import time

from lc_core import snapshot_v3 as v3
from lc_core.snapshot_format import FormatError, from_anchor


def _why(exc: Exception) -> str:
    """Our own errors' words; of any other only the type, as its message might quote a record."""
    from lc_directory.load import LoadMismatch

    return f"{type(exc).__name__}: {exc}"[:300] if isinstance(exc, (FormatError, LoadMismatch)) else type(exc).__name__


class Parts:
    def __init__(self, bucket, conn, readers, log):
        self.bucket, self.conn, self.readers, self.log = bucket, conn, readers, log

    def _manifest(self, date: str):
        """v3's manifest of a day, checked; None if v3 has no such day."""
        blob = self.bucket.blob(f"{v3.BUCKET_PREFIX}{date}/manifest.json")
        return v3.check_manifest(json.loads(blob.download_as_bytes())) if blob.exists() else None

    def _day(self, manifest: dict, work: str):
        from lc_directory.parts import Day

        from .job import _fetcher

        return Day(manifest, _fetcher(self.bucket, work, v3.BUCKET_PREFIX))

    def _held(self):
        from lc_directory.parts import held

        found = held(self.conn)
        self.conn.commit()
        return None if not found or found["stale"] else found

    def beside(self, live_date: str, dates: list, work: str):
        """What keeps the parts in step within the load of ``dates``, or None when they have to be filled afterwards."""
        from lc_directory.parts import Beside

        try:
            held = self._held()
            if not held or held["date"] != live_date:
                return None
            manifests = [self._manifest(d) for d in dates]
            if not all(m and m["base"] for m in manifests):  # v3 was dropped on one of the days, or began again
                return None
            return Beside({m["date"]: self._day(m, work) for m in manifests}, self.log)
        except Exception as exc:
            self.conn.rollback()
            self.log({"event": "parts-stale", "date": live_date, "error": type(exc).__name__, "reason": _why(exc)})
            return None

    def finish(self, date: str):
        """After the directory holds ``date``: fill the parts, unless they are already that day's."""
        from lc_directory.parts import fill

        started = time.monotonic()
        try:
            manifest, held = self._manifest(date), self._held()
            if manifest is None:
                self.log({"event": "parts-waiting", "date": date, "reason": "there is no snapshot v3 for the day"})
                return
            if held and (held["date"], held["snapshotRoot"]) == (date, manifest["snapshotRoot"]):
                self.log({"event": "parts-kept", "date": date, "linked": manifest["linked"]["records"]})
                return
            with tempfile.TemporaryDirectory(prefix="parts-") as work:
                chain = from_anchor(self._manifest, manifest, check=v3.check_manifest)
                got = fill(self.conn, [self._day(m, work) for m in chain], readers=self.readers)
            self.log({"event": "parts-filled", **got, "seconds": round(time.monotonic() - started)})
        except Exception as exc:
            self.log({"event": "parts-failed", "date": date, "error": type(exc).__name__, "reason": _why(exc)})
            try:
                self.conn.rollback()
            except Exception:
                pass  # the connection itself is gone; the directory's load is already committed
