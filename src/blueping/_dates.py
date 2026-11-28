from datetime import datetime, timezone
from typing import Optional


def parse_iso(value: str) -> Optional[datetime]:
    """Parse the API's ISO 8601 dates, such as ``2026-11-04T19:42:09.000Z``, as UTC."""
    try:
        # Python 3.9 and 3.10 do not accept the trailing "Z".
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
