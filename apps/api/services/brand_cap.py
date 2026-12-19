"""AutoReview brand limit (spec H2): how many brands an owner's plan allows when an agent calls create_brand.

The Suite owns the caps (`PLAN_BRAND_CAPS`, Team = tier `upgrade` = 10) and answers per owner account at
`GET /v1/account/:accountId/plan`. The limit is not a security boundary, so every doubt allows the create:
no Suite configured, Suite unreachable or erroring, or an answer we cannot read -> no limit, with a warning.
"""
import logging
from typing import Optional

import httpx

from ..config import settings
from ..models.user import User

logger = logging.getLogger(__name__)


def owner_limit(owner: Optional[User]) -> Optional[int]:
    """The owner's brand limit, or None for no limit (Aditor-internal, or the Suite cannot say)."""
    account = getattr(owner, "suite_account_id", None)
    if not isinstance(account, str) or not account:
        return None  # not a Whop customer: an Aditor staff/internal workspace
    base = settings.suite_url.rstrip("/")
    if not base.startswith("https://") or not settings.suite_service_key:
        logger.warning("brand limit skipped: SUITE_URL or SUITE_SERVICE_KEY not configured")
        return None
    try:
        r = httpx.get(f"{base}/v1/account/{account}/plan", headers={"x-service-key": settings.suite_service_key},
                      timeout=5, follow_redirects=False)
        if not r.is_success:
            logger.warning("brand limit skipped: Suite plan read answered %s", r.status_code)
            return None
        data = r.json()
    except (httpx.HTTPError, ValueError):
        logger.warning("brand limit skipped: Suite plan read failed", exc_info=True)
        return None
    if not isinstance(data, dict):
        logger.warning("brand limit skipped: Suite plan read returned no object")
        return None
    if data.get("internal") is True:
        return None
    limit = data.get("brandLimit")
    if type(limit) is not int:
        logger.warning("brand limit skipped: Suite plan read without brandLimit")
        return None
    return max(1, limit)  # an unknown or lapsed tier (Suite: 0) still keeps one brand
