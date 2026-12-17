"""Settled review answers are reused for polled lists; anything that can still change is asked live."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import json

import pytest

from apps.api.services import review_status_cache as cache

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(hours=2)


def _req(token="tok", created=OLD):
    return SimpleNamespace(id=uuid.uuid4(), review_share_token=token, created_at=created, revoked_at=None, expires_at=None)


def _run(reqs, assets, activity, statuses, stats):
    calls = {"status": [], "asset": []}

    def status(tokens):
        calls["status"].append(sorted(tokens))
        return {t: statuses[t] for t in tokens if t in statuses}

    def asset(ids):
        calls["asset"].append(sorted(ids))
        return {i: stats[i] for i in ids if i in stats}
    with patch.object(cache, "asset_activity", return_value=activity), \
         patch.object(cache.review_bridge, "request_status", side_effect=status), \
         patch.object(cache.review_bridge, "asset_stats", side_effect=asset):
        out = cache.list_review_answers(None, reqs, assets)
    return out, calls


def _setup(status="clear", last=OLD, reviewed=True, stage=None):
    req = _req()
    a = SimpleNamespace(id=uuid.uuid4())
    aid = str(a.id)
    activity = {aid: ("sig1", last, "v1")}
    statuses = {"tok": {"status": status, "openMustFixes": 0}}
    stats = {aid: {"version_id": "v1", "reviewed": reviewed, "openMustFix": 0, **({"progress": {"stage": stage}} if stage else {})}}
    return [req], {req.id: [a]}, activity, statuses, stats, aid


def test_a_settled_quiet_handin_is_asked_once_then_served_from_cache():
    reqs, assets, activity, statuses, stats, aid = _setup()
    first, calls1 = _run(reqs, assets, activity, statuses, stats)
    second, calls2 = _run(reqs, assets, activity, statuses, stats)
    assert first == second == (statuses, stats)
    assert calls1 == {"status": [["tok"]], "asset": [[aid]]}
    assert calls2 == {"status": [], "asset": []}


@pytest.mark.parametrize("status", ["reviewing", "unavailable"])
def test_a_handin_that_can_still_move_is_always_asked_live(status):
    reqs, assets, activity, statuses, stats, _ = _setup(status=status)
    _run(reqs, assets, activity, statuses, stats)
    _, calls = _run(reqs, assets, activity, statuses, stats)
    assert calls["status"] == [["tok"]]


def test_a_video_still_being_read_is_always_asked_live():
    reqs, assets, activity, statuses, stats, aid = _setup(reviewed=False, stage="reading")
    _run(reqs, assets, activity, statuses, stats)
    _, calls = _run(reqs, assets, activity, statuses, stats)
    assert calls["asset"] == [[aid]]


def test_any_change_here_asks_live_again():
    reqs, assets, activity, statuses, stats, aid = _setup()
    _run(reqs, assets, activity, statuses, stats)
    changed = {aid: ("sig2", OLD, "v1")}  # a new comment, version, resolve or delete
    _, calls = _run(reqs, assets, changed, statuses, stats)
    assert calls == {"status": [["tok"]], "asset": [[aid]]}


def test_recent_activity_is_never_served_from_cache():
    reqs, assets, activity, statuses, stats, aid = _setup(last=NOW - timedelta(minutes=5))
    _run(reqs, assets, activity, statuses, stats)
    _, calls = _run(reqs, assets, activity, statuses, stats)
    assert calls == {"status": [["tok"]], "asset": [[aid]]}


def test_answers_older_than_the_backstop_are_asked_again(_isolated_review_cache):
    reqs, assets, activity, statuses, stats, aid = _setup()
    _run(reqs, assets, activity, statuses, stats)
    for key, raw in list(_isolated_review_cache.data.items()):
        entry = json.loads(raw); entry["at"] -= cache.MAX_AGE_S + 1
        _isolated_review_cache.data[key] = json.dumps(entry)
    _, calls = _run(reqs, assets, activity, statuses, stats)
    assert calls == {"status": [["tok"]], "asset": [[aid]]}


def test_a_new_version_is_never_matched_by_the_old_verdict():
    reqs, assets, activity, statuses, stats, aid = _setup()
    _run(reqs, assets, activity, statuses, stats)
    newer = {aid: ("sig1", OLD, "v2")}  # same signature cannot happen in practice; the version check still holds
    _, calls = _run(reqs, assets, newer, statuses, stats)
    assert calls["asset"] == [[aid]]


def test_a_redis_outage_asks_live_and_never_fails(monkeypatch):
    reqs, assets, activity, statuses, stats, aid = _setup()
    def boom():
        raise ConnectionError("redis down")
    monkeypatch.setattr(cache, "get_redis", boom)
    out, calls = _run(reqs, assets, activity, statuses, stats)
    assert out == (statuses, stats)
    assert calls == {"status": [["tok"]], "asset": [[aid]]}
