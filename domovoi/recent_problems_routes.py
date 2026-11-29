"""``GET /v1/admin/health/recent-problems``: the core's recent warnings and
errors (:mod:`domovoi.recent_problems`), for Settings → System → Health.

An admin READ (``require_admin_read``: the Bearer or the dashboard cookie,
with the pre-setup grace): the lines are redacted like the log file, but
they still name rooms, plugins and what failed, which is the admin's to
read. The web merges them with its own (``web/backend/api/recent_problems.py``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from domovoi import recent_problems
from domovoi.admin_auth import require_admin_read

router = APIRouter()


@router.get("/v1/admin/health/recent-problems", dependencies=[Depends(require_admin_read)])
async def admin_recent_problems(
    limit: int | None = Query(None, ge=1, le=recent_problems.MAX_LINES),
) -> dict[str, Any]:
    """``{"lines": [{at, level, logger, message}], "max": N}``, newest
    first; at most ``limit`` lines when given."""
    return recent_problems.payload(limit)
