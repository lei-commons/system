"""Every bulk register's profile, by registry id: lc_ingest.bulk (to batch 2), lc_ingest.bulk_batch3, _batch4 and _batch5, and the
owner-supplied sources (lc_ingest.owner_supplied)."""

from .bulk import PROFILES as _BULK
from .bulk_batch3 import BATCH3
from .bulk_batch4 import BATCH4
from .bulk_batch5 import BATCH5
from .owner_supplied import OWNER_SUPPLIED

PROFILES = {**_BULK, **{p.source: p for p in BATCH3 + BATCH4 + BATCH5 + OWNER_SUPPLIED}}
