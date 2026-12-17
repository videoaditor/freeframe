"""Settled review answers for the list views, from Redis instead of the reviewer.

Found 2026-12-17 on the Cloudflare bill: one open home page refreshes `/requests` every 30 s (5 s while a
review runs). Each refresh asked the reviewer (review.aditor.ai) for the live status of up to 100 hand-ins
and every one of their videos, about 1,400 KV reads, although almost all of them were long finished. That
one tab was ~$50 a month, and every customer who leaves the page open adds the same again.

A list view now reuses the reviewer's last answer for a hand-in (or video) only when ALL of these hold:
- the answer was final: `clear` or `held` with a count for a hand-in; a reviewed verdict with a must-fix count
  for the current bytes of a video. `reviewing` and `unavailable` are always asked again;
- nothing changed here since: same versions (and their processing state), same comments (new, edited,
  resolved or deleted), same request (revoked, expiry). Any change is a new signature and a live ask;
- the hand-in has been quiet for QUIET_S, so a reviewer step that follows an editor's action (a withdrawn
  must-fix after a reply) is never hidden behind the cache;
- the answer is younger than MAX_AGE_S, a backstop for anything that changes on the reviewer's side alone.

The detail views (one request, one asset) keep asking live. Redis failing means asking live, never an error.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models.asset import AssetVersion
from ..models.comment import Comment
from . import review_bridge
from .redis_service import get_redis

log = logging.getLogger(__name__)

QUIET_S = 15 * 60
MAX_AGE_S = 10 * 60
_PREFIX = "review-cache:"


def _aware(when: Optional[datetime]) -> Optional[datetime]:
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _digest(parts: Iterable) -> str:
    return hashlib.sha256(json.dumps(list(parts), default=str, sort_keys=True).encode()).hexdigest()[:32]


def asset_activity(db: Session, asset_ids: list) -> dict:
    """Per asset id (str): (signature, last activity, current version id) from versions and comments here."""
    if not asset_ids:
        return {}
    versions: dict = {}
    for aid, vid, number, status, created, deleted in db.query(
            AssetVersion.asset_id, AssetVersion.id, AssetVersion.version_number, AssetVersion.processing_status,
            AssetVersion.created_at, AssetVersion.deleted_at).filter(AssetVersion.asset_id.in_(asset_ids)):
        versions.setdefault(str(aid), []).append((number, str(vid), getattr(status, "value", status), created, deleted))
    comments = {str(aid): (n, c, u, d) for aid, n, c, u, d in db.query(
        Comment.asset_id, func.count(Comment.id), func.max(Comment.created_at), func.max(Comment.updated_at),
        func.max(Comment.deleted_at)).filter(Comment.asset_id.in_(asset_ids)).group_by(Comment.asset_id)}
    out = {}
    for aid in (str(a) for a in asset_ids):
        vs = sorted(versions.get(aid, []), key=lambda v: v[0])
        cm = comments.get(aid, (0, None, None, None))
        alive = [v for v in vs if v[4] is None]
        times = [_aware(t) for v in vs for t in (v[3], v[4])] + [_aware(t) for t in cm[1:]]
        last = max((t for t in times if t), default=None)
        out[aid] = (_digest([[v[0], v[1], v[2], v[4]] for v in vs] + [list(cm)]), last, alive[-1][1] if alive else None)
    return out


def _cached(kind: str, wanted: dict, fetch: Callable[[list], dict], final: Callable[[str, dict], bool]) -> dict:
    """`wanted`: key -> (signature, quiet). Returns key -> answer, asking `fetch` only for what is not reusable."""
    if not wanted:
        return {}
    keys = list(wanted)
    now = time.time()
    try:
        r = get_redis()
        stored = r.mget([f"{_PREFIX}{kind}:{k}" for k in keys])
    except Exception as e:  # noqa: BLE001 - a cache outage must never break the page
        log.warning("review cache read failed, asking live: %s", e)
        return fetch(keys)
    out, missing = {}, []
    for key, raw in zip(keys, stored):
        sig, quiet = wanted[key]
        try:
            entry = json.loads(raw) if raw else None
        except ValueError:
            entry = None
        if (quiet and isinstance(entry, dict) and entry.get("sig") == sig and now - float(entry.get("at", 0)) < MAX_AGE_S
                and isinstance(entry.get("value"), dict) and final(key, entry["value"])):
            out[key] = entry["value"]
        else:
            missing.append(key)
    if missing:
        fresh = fetch(missing)
        out.update(fresh)
        try:
            pipe = r.pipeline()
            for key, value in fresh.items():
                if key in wanted and isinstance(value, dict):
                    pipe.setex(f"{_PREFIX}{kind}:{key}", MAX_AGE_S, json.dumps({"sig": wanted[key][0], "at": now, "value": value}))
            pipe.execute()
        except Exception as e:  # noqa: BLE001
            log.warning("review cache write failed: %s", e)
    return out


def _status_final(_key: str, value: dict) -> bool:
    return value.get("status") in ("clear", "held") and type(value.get("openMustFixes")) is int


def list_review_answers(db: Session, reqs: list, assets: dict) -> tuple[dict, dict]:
    """(statuses by share token, stats by asset id) for a list view, reusing settled answers.

    `assets` maps request id -> its submitted assets. Same shapes as review_bridge.request_status/asset_stats.
    """
    asset_ids = [a.id for items in assets.values() for a in items]
    activity = asset_activity(db, asset_ids)
    now = datetime.now(timezone.utc)

    def quiet(last: Optional[datetime]) -> bool:
        return last is not None and (now - last).total_seconds() >= QUIET_S

    def asset_final(key: str, value: dict) -> bool:
        current = activity.get(key, (None, None, None))[2]
        progress = value.get("progress") if isinstance(value.get("progress"), dict) else {}
        return (value.get("reviewed") is True and current is not None and value.get("version_id") == current
                and type(value.get("openMustFix")) is int and value["openMustFix"] >= 0
                and progress.get("stage") not in ("waiting", "reading"))

    wanted_assets = {}
    for aid, (sig, last, _current) in activity.items():
        wanted_assets[aid] = (sig, quiet(last))
    wanted_status = {}
    for req in reqs:
        token = req.review_share_token
        if not token:
            continue
        mine = [activity.get(str(a.id), ("", None, None)) for a in assets.get(req.id, [])]
        times = [t for t in [_aware(req.created_at), _aware(req.revoked_at)] + [m[1] for m in mine] if t]
        sig = _digest([m[0] for m in mine] + [req.revoked_at, req.expires_at])
        wanted_status[token] = (sig, quiet(max(times, default=None)))
    statuses = _cached("status", wanted_status, review_bridge.request_status, _status_final)
    stats = _cached("asset", wanted_assets, review_bridge.asset_stats, asset_final)
    return statuses, stats
