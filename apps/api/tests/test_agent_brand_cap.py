"""Spec H2: create_brand respects the owner's plan brand limit from the Suite (fail-open, internal unlimited)."""
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from .agent_pg import env, needs_pg  # noqa: F401

pytestmark = needs_pg

UPGRADE_URL = "https://whop.com/aditor-wisdom/"


class FakeSuite:
    """Stands in for httpx.get against the Suite; records every call, never touches the network."""
    def __init__(self, answer=None, status=200, error=None):
        self.answer, self.status, self.error, self.calls = answer, status, error, []

    def __call__(self, url, headers=None, **kw):
        self.calls.append((url, headers))
        if self.error:
            raise self.error
        return SimpleNamespace(is_success=200 <= self.status < 300, status_code=self.status, json=lambda: self.answer)


@pytest.fixture
def suite(monkeypatch):
    from apps.api.config import settings
    from apps.api.services import brand_cap
    monkeypatch.setattr(settings, "suite_url", "https://suite.test")
    monkeypatch.setattr(settings, "suite_service_key", "svc-test")
    monkeypatch.setattr(settings, "brand_upgrade_url", UPGRADE_URL)

    def use(fake):
        monkeypatch.setattr(brand_cap.httpx, "get", fake)
        return fake
    return use


def customer(env, account="acct_1"):
    """The owner becomes a Whop customer (after pairing, so pairing keeps the staff path)."""
    from apps.api.models.user import User
    with env.Session() as db:
        db.get(User, env.owner.id).suite_account_id = account
        db.commit()


def drop_brand_b(env):
    from apps.api.models.project import Project
    with env.Session() as db:
        db.get(Project, env.project_b.id).deleted_at = datetime.now(timezone.utc)
        db.commit()


def create(env, agent, name):
    return env.client.post("/agent/brands", json={"name": name}, headers=agent.headers)


def test_plan_with_limit_1_second_brand_is_409_with_upgrade_link(env, suite):
    fake = suite(FakeSuite({"tier": "agentic", "brandLimit": 1, "internal": False}))
    drop_brand_b(env)
    agent = env.pair_agent(env.project_a)
    customer(env)
    r = create(env, agent, "Second Brand")
    assert (r.status_code, r.json()) == (409, {"error": "brand_cap_reached", "limit": 1, "used": 1, "next": UPGRADE_URL})
    assert fake.calls == [("https://suite.test/v1/account/acct_1/plan", {"x-service-key": "svc-test"})]
    assert [b["name"] for b in env.client.get("/agent/brands", headers=agent.headers).json()["brands"]] == ["Brand A"]


def test_unknown_tier_still_allows_one_brand(env, suite):
    suite(FakeSuite({"tier": "", "brandLimit": 0, "internal": False}))
    drop_brand_b(env)
    agent = env.pair_agent(env.project_a)
    customer(env)
    assert create(env, agent, "Second Brand").json() == {"error": "brand_cap_reached", "limit": 1, "used": 1, "next": UPGRADE_URL}


def test_team_plan_upgrade_allows_ten(env, suite):
    suite(FakeSuite({"tier": "upgrade", "brandLimit": 10, "internal": False}))
    agent = env.pair_agent(env.project_a)
    customer(env)
    for n in range(3, 11):  # Brand A + Brand B exist; brands 3..10 fit
        assert create(env, agent, f"Brand {n}").status_code == 201
    r = create(env, agent, "Brand 11")
    assert (r.status_code, r.json()) == (409, {"error": "brand_cap_reached", "limit": 10, "used": 10, "next": UPGRADE_URL})


def test_existing_name_is_never_blocked_at_the_limit(env, suite):
    suite(FakeSuite({"tier": "agentic", "brandLimit": 1, "internal": False}))
    agent = env.pair_agent(env.project_a)
    customer(env)  # 2 brands on a 1-brand plan: over the limit
    for name in ("Brand A", "brand-b"):
        r = create(env, agent, name)
        assert r.status_code == 200 and r.json()["created"] is False


@pytest.mark.parametrize("fake", [
    FakeSuite(error=httpx.ConnectError("down")),
    FakeSuite(error=httpx.ReadTimeout("slow")),
    FakeSuite({"error": "unauthorized"}, status=401),
    FakeSuite({"error": "boom"}, status=503),
    FakeSuite(["not", "an", "object"]),
    FakeSuite({"tier": "agentic"}),  # a Suite without the plan route's brandLimit
], ids=["connect", "timeout", "401", "503", "not-object", "no-brandLimit"])
def test_suite_down_or_unreadable_allows_the_create(env, suite, fake, caplog):
    suite(fake)
    drop_brand_b(env)
    agent = env.pair_agent(env.project_a)
    customer(env)
    with caplog.at_level("WARNING", logger="apps.api.services.brand_cap"):
        assert create(env, agent, "Second Brand").status_code == 201
    assert "brand limit skipped" in caplog.text


def test_suite_not_configured_allows_the_create(env, suite, monkeypatch):
    from apps.api.config import settings
    fake = suite(FakeSuite({"tier": "agentic", "brandLimit": 1, "internal": False}))
    monkeypatch.setattr(settings, "suite_service_key", "")
    drop_brand_b(env)
    agent = env.pair_agent(env.project_a)
    customer(env)
    assert create(env, agent, "Second Brand").status_code == 201
    assert fake.calls == []


def test_internal_owner_is_unlimited(env, suite):
    fake = suite(FakeSuite({"tier": "agentic", "brandLimit": 1, "internal": False}))
    agent = env.pair_agent(env.project_a)  # owner without a Suite account = Aditor's own workspace
    for n in range(3, 13):
        assert create(env, agent, f"Brand {n}").status_code == 201
    assert fake.calls == []


def test_suite_internal_owner_is_unlimited(env, suite):
    suite(FakeSuite({"tier": "", "brandLimit": 0, "internal": True}))
    agent = env.pair_agent(env.project_a)
    customer(env)
    assert create(env, agent, "Brand 3").status_code == 201
