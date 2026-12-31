"""Compatibility shim. The competitor database lives in competitor_db.py.

Older deploy scripts and imports can keep using pricing_db. New code should
import competitor_db.
"""

from competitor_db import *  # noqa: F403
from competitor_db import (  # noqa: F401
    PricingDatabase,
    default_competitor_db_path,
    default_pricing_db_path,
    parse_pricing_data_block,
)
