"""The agent's own API (`Authorization: Bearer ara_...`). An agent sees only its one project; anything else is 404."""
import re
import uuid
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..middleware.auth import get_agent
from ..models.activity import ActivityAction, ActivityLog
from ..models.approval import ApprovalStatus
from ..models.asset import Asset, AssetVersion
from ..models.project import Project, ProjectMember, ProjectRole
from ..models.upload_request import UploadRequest
from ..config import settings
from ..models.user import User
from ..services import agent_queue, brand_cap, deliveries, feedback_rounds, review_bridge
from ..services.brand_slug import brand_slug_from_name, free_brand_slug
from ..services.agents import AgentContext

router = APIRouter(prefix="/agent", tags=["agent"])


def _project(db: Session, agent: AgentContext) -> Project:
    project = db.query(Project).filter(Project.id == agent.key.project_id, Project.deleted_at.is_(None)).first()
    if not project:
        raise HTTPException(404, "not_found")
    return project


@router.get("/me")
def me(agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    project = db.get(Project, agent.key.project_id)
    return {"user_id": str(agent.user.id), "name": agent.user.name, "program": agent.key.program,
            "project_id": str(agent.key.project_id), "project_name": project.name if project else "",
            "brand_slug": (project.autoreview_brand_slug if project else None) or None}


@router.get("/queue")
def queue(state: Optional[Literal["editor", "review", "corrections", "ready"]] = None,
          agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    items = agent_queue.queue(db, _workspace_ids(db, agent), state)
    if agent.key.scope == "read":  # the upload token is the hand-in right; a read key never sees it
        for item in items:
            item.pop("upload_token", None)
    return items


@router.get("/assets/{asset_id}/review")
def asset_review(asset_id: uuid.UUID, agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    out = agent_queue.asset_review(db, _workspace_ids(db, agent), asset_id)
    if out is None:
        raise HTTPException(404, "not_found")
    return out


@router.post("/assets/{asset_id}/approve")
def approve(asset_id: uuid.UUID, agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    from .approvals import _upsert_approval
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.project_id.in_(_workspace_ids(db, agent)), Asset.deleted_at.is_(None)).first()
    if asset is None:
        raise HTTPException(404, "not_found")
    project = db.get(Project, asset.project_id)  # the asset's own brand decides agents_may_approve
    if not project.agents_may_approve:
        raise HTTPException(403, "agents_may_not_approve")
    version = db.query(AssetVersion).filter(AssetVersion.asset_id == asset.id, AssetVersion.deleted_at.is_(None)) \
        .order_by(AssetVersion.version_number.desc()).first()
    if version is None:
        raise HTTPException(404, "not_found")
    _upsert_approval(db, asset, version.id, agent.user, ApprovalStatus.approved, None)
    db.add(ActivityLog(user_id=agent.user.id, asset_id=asset.id, action=ActivityAction.approved))
    db.commit()
    return {"asset_id": str(asset.id), "version_id": str(version.id), "status": "approved"}


class RuleSuggestion(BaseModel):
    text: str = Field(min_length=3, max_length=2000)
    evidence: str = Field(default="", max_length=2000)


@router.post("/rules/suggestion")
def suggest_rule(body: RuleSuggestion, agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    """Lands in the owner's pending-suggestions inbox via the rules import; never a live rule."""
    from .requests import project_brand
    brand = project_brand(db, _project(db, agent))
    text = body.text.strip() + (f"\n\nEvidence: {body.evidence.strip()}" if body.evidence.strip() else "")
    if review_bridge.import_rules(brand, text) is None:
        raise HTTPException(503, "review_unavailable")
    return {"suggestion_id": str(uuid.uuid4())}


@router.get("/feedback")
def feedback(cursor: str = "", request_id: Optional[uuid.UUID] = None, peek: bool = False, agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    """Closed, unacknowledged rounds and settled approvals (a delivery each) after `cursor` (an ISO timestamp, or empty), oldest first."""
    try:
        after = datetime.fromisoformat(cursor) if cursor else None
    except ValueError:
        raise HTTPException(422, "invalid_cursor")
    if after is not None and after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    project_id = _workspace_ids(db, agent)
    rows = feedback_rounds.agent_rounds(db, agent.user, project_id, after, request_id, peek)
    approved = deliveries.agent_events(db, agent.user, project_id, after, datetime.now(timezone.utc))
    stamps = [r.closed_at for r in rows] + [deliveries.event_at(d) for d in approved]
    return {"rounds": [feedback_rounds.agent_round_json(db, r, agent.user) for r in rows], "approvals": [deliveries.event(d) for d in approved],
            "next_cursor": max(stamps).isoformat() if stamps else (cursor or None)}


@router.post("/feedback/{round_id}/ack", status_code=status.HTTP_204_NO_CONTENT)
def ack(round_id: uuid.UUID, agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    rnd = feedback_rounds.agent_round(db, agent.user, _workspace_ids(db, agent), round_id)
    if rnd is None:
        raise HTTPException(404, "not_found")
    if rnd.acked_at is None:
        rnd.acked_at = datetime.now(timezone.utc)
        db.commit()
    return Response(status_code=204)


def normalize_brand(name: str) -> str:
    return re.sub(r"[\s_-]+", "-", name.strip().lower())


def _owner_brands(db: Session, agent: AgentContext) -> list[Project]:
    """Every live project created by the owner of the key's home project, sorted by name."""
    home = _project(db, agent)
    return db.query(Project).filter(Project.created_by == home.created_by, Project.deleted_at.is_(None)).order_by(Project.name).all()


def _workspace_ids(db: Session, agent: AgentContext) -> list[uuid.UUID]:
    return [p.id for p in _owner_brands(db, agent)]


def _ensure_editor(db: Session, project_id: uuid.UUID, agent: AgentContext, owner_id: uuid.UUID) -> None:
    """Make the agent user an editor of the project; never downgrades, tolerates a concurrent insert."""
    find = lambda: db.query(ProjectMember).filter(ProjectMember.project_id == project_id, ProjectMember.user_id == agent.user.id).first()  # noqa: E731
    member = find()
    if member is None:
        try:
            with db.begin_nested():
                db.add(ProjectMember(project_id=project_id, user_id=agent.user.id, role=ProjectRole.editor, invited_by=owner_id))
            return
        except IntegrityError:  # a parallel call added it first
            member = find()
    if member is None:
        return
    if member.deleted_at is not None:
        member.deleted_at, member.role = None, ProjectRole.editor
    elif member.role in (ProjectRole.reviewer, ProjectRole.viewer):
        member.role = ProjectRole.editor


@router.get("/brands")
def list_brands(agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    return {"brands": [{"brand_id": str(p.id), "name": p.name, "aliases": [p.autoreview_brand_slug] if p.autoreview_brand_slug else [],
                        "home": p.id == agent.key.project_id} for p in _owner_brands(db, agent)]}


class NewBrand(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    website: Optional[str] = Field(default=None, max_length=2000)


@router.post("/brands")
def create_brand(body: NewBrand, response: Response, agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    """Find the owner's brand by normalized name or create it, with the agent as editor and the AutoReview brand slug set."""
    key = normalize_brand(body.name)
    if not key:
        raise HTTPException(422, "invalid_name")
    owner_id = _project(db, agent).created_by
    # A parallel create of the same name waits here, then finds the first project.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"brand:{owner_id}:{key}"})
    for p in _owner_brands(db, agent):
        if normalize_brand(p.name) == key:
            if not p.autoreview_brand_slug:  # a brand made before slugs: give it one, never change a set one
                p.autoreview_brand_slug = _free_slug(db, p.name)
                db.commit()
            return {"brand_id": str(p.id), "name": p.name, "created": False}
    # Plan limit (spec H2). Two creates of different names take turns here, so they cannot both slip under it.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"brand-cap:{owner_id}"})
    limit = brand_cap.owner_limit(db.get(User, owner_id))
    used = len(_owner_brands(db, agent))
    if limit is not None and used >= limit:
        auto = _unused_auto_workspace(db, agent)
        if auto is not None:  # the empty workspace from the first Whop sign-in becomes this brand
            auto.name = body.name.strip()
            auto.description = (body.website or "").strip() or auto.description
            auto.autoreview_brand_slug = _free_slug(db, body.name)
            _ensure_editor(db, auto.id, agent, owner_id)
            db.commit()
            response.status_code = status.HTTP_201_CREATED
            return {"brand_id": str(auto.id), "name": auto.name, "created": True}
        db.rollback()  # release the locks before answering
        return JSONResponse(status_code=409, content={"error": "brand_cap_reached", "limit": limit, "used": used,
                                                      "next": settings.brand_upgrade_url})
    project = Project(name=body.name.strip(), description=(body.website or "").strip() or None, created_by=owner_id, is_workspace=True,
                      autoreview_brand_slug=_free_slug(db, body.name))
    db.add(project)
    db.flush()
    _ensure_editor(db, project.id, agent, owner_id)
    db.commit()
    response.status_code = status.HTTP_201_CREATED
    return {"brand_id": str(project.id), "name": project.name, "created": True}


def _unused_auto_workspace(db: Session, agent: AgentContext) -> Optional[Project]:
    """The workspace whop_auth.ensure_customer_workspace made at the first Whop sign-in, if it is the owner's only
    brand and was never used: owner is a Whop customer (suite_account_id), no slug, no asset (even a deleted one),
    no request. There is no stored "auto" flag; for a customer, the only live project is that workspace."""
    brands = _owner_brands(db, agent)
    if len(brands) != 1 or brands[0].autoreview_brand_slug:
        return None
    ws = brands[0]
    owner = db.get(User, ws.created_by)
    if owner is None or not isinstance(owner.suite_account_id, str) or not owner.suite_account_id:
        return None
    if db.query(Asset.id).filter(Asset.project_id == ws.id).first() is not None:
        return None
    if db.query(UploadRequest.id).filter(UploadRequest.project_id == ws.id).first() is not None:
        return None
    return ws


def _free_slug(db: Session, name: str) -> str:
    """The portal slug of `name`, suffixed -2, -3 ... past any project (live or deleted) that holds it."""
    root = brand_slug_from_name(name) or "brand"
    # Two different names with the same slug ("Acme GmbH", "Acme") take turns here.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"brand-slug:{root}"})
    taken = lambda slug: db.query(Project.id).filter(Project.autoreview_brand_slug == slug).first() is not None  # noqa: E731
    return free_brand_slug(root, taken)


class Directive(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=500)
    by: str = Field(default="", max_length=200)
    at: str = Field(default="", max_length=40)


class NewRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    external_ref: str = Field(min_length=1, max_length=200)
    brand_id: Optional[uuid.UUID] = None
    directives: Optional[list[Directive]] = Field(default=None, max_length=20)


def _request_reply(req: UploadRequest, created: bool) -> dict:
    return {"request_id": str(req.id), "folder_id": str(req.folder_id), "upload_token": req.token, "review_url": agent_queue.review_url(req), "created": created,
            "directives": req.directives or []}


def _apply_directives(db: Session, req: UploadRequest, body: NewRequest) -> None:
    """Directives given: the list REPLACES the stored one ([] removes it) and goes to the review, fail-open
    (the next call with the same list retries). Directives omitted: nothing changes."""
    if body.directives is None:
        return
    req.directives = [d.model_dump() for d in body.directives] or None
    db.commit()
    review_bridge.set_directives(req.review_share_token, req.directives or [])


@router.post("/requests")
def create_request(body: NewRequest, agent: AgentContext = Depends(get_agent), db: Session = Depends(get_db)):
    """File a card for self-review: a normal request (folder, standing review link, AutoReview registration)
    owned by the agent. The same (project, external_ref) always answers with the same request."""
    from .requests import RequestCreate, create_request as create_normal_request
    project = _project(db, agent)
    if body.brand_id is not None and body.brand_id != project.id:
        project = next((p for p in _owner_brands(db, agent) if p.id == body.brand_id), None)
        if project is None:
            return JSONResponse(status_code=404, content={"error": "not_found", "next": "Brand is not in your workspace. Call list_brands."})
        _ensure_editor(db, project.id, agent, project.created_by)
        db.commit()
    ref = body.external_ref.strip()
    found = lambda: db.query(UploadRequest).filter(UploadRequest.project_id == project.id, UploadRequest.external_ref == ref).first()  # noqa: E731
    existing = found()
    if existing:
        _apply_directives(db, existing, body)
        return _request_reply(existing, False)
    # The binding behind a normal request is idempotent on this key, so a retry after a crash finds the same request.
    made = create_normal_request(RequestCreate(project_id=project.id, title=body.title.strip(),
                                               idempotency_key=uuid.uuid5(project.id, f"agent-request:{ref}")), db, agent.user)
    req = db.get(UploadRequest, uuid.UUID(made["id"]))
    try:
        req.external_ref = ref
        db.commit()
    except IntegrityError:  # a concurrent call attached the ref first
        db.rollback()
        return _request_reply(found(), False)
    _apply_directives(db, req, body)
    return _request_reply(req, True)
