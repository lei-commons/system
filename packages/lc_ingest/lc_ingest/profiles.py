"""Every bulk register's profile, by registry id: lc_ingest.bulk (to batch 2), lc_ingest.bulk_batch3, _batch4, _batch5, _batch6, _batch7, _batch8, _batch9, _batch10, _batch11, _batch12, _batch13 and bulk_sirene, and the
owner-supplied sources (lc_ingest.owner_supplied)."""

from .bulk import PROFILES as _BULK_ONLY
from .bulk_florida import FLORIDA_PROFILES  # Florida (us-fl-dos), read through the gateway's SFTP profile
_BULK = {**_BULK_ONLY, **{p.source: p for p in FLORIDA_PROFILES}}
from .bulk_batch3 import BATCH3
from .bulk_batch4 import BATCH4
from .bulk_batch5 import BATCH5
from .bulk_batch6 import BATCH6
from .bulk_batch7 import BATCH7
from .bulk_batch8 import BATCH8
from .bulk_batch9 import BATCH9
from .bulk_batch10 import BATCH10
from .bulk_batch11 import BATCH11
from .bulk_batch12 import BATCH12
from .bulk_batch13 import BATCH13
from .bulk_sirene import SIRENE
from .owner_supplied import OWNER_SUPPLIED

PROFILES = {**_BULK, **{p.source: p for p in BATCH3 + BATCH4 + BATCH5 + BATCH6 + BATCH7 + BATCH8 + BATCH9 + BATCH10 + BATCH11 + BATCH12 + BATCH13 + SIRENE + OWNER_SUPPLIED}}
