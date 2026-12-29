"""Administrator publishing API. Mounted exactly once by routers.ai_studio."""

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from auth import require_admin
from database import db
from models.user import User
from services import ai_publication as releases

router = APIRouter(prefix="/admin/ai-studio/publications", tags=["course-publication"])


@router.get("/course/{course_id}/source")
async def publication_source(course_id: str, _: User = Depends(require_admin)):
    doc = await db.ai_publications.find_one({"course_id": course_id}, {"_id": 1})
    if not doc:
        raise HTTPException(404, "Publication not found.")
    return {"draft_id": doc["_id"]}


@router.get("/{draft_id}")
async def publication_status(
    draft_id: str,
    response: Response,
    admin: User = Depends(require_admin),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    response.headers["Cache-Control"] = "private, no-store"
    d = await db.ai_course_drafts.find_one(
        {"_id": draft_id}, {"owner_id": 1, "status": 1, "approval_hash": 1, "publication": 1}
    )
    if not d:
        raise HTTPException(404, "Course draft not found.")
    pub = await db.ai_publications.find_one({"_id": draft_id})
    events = []
    if pub:
        events = (
            await db.ai_publication_events.find(
                {"draft_id": draft_id, "version": {"$lte": pub["version"]}}, {"_id": 0}
            )
            .sort("version", -1)
            .skip(skip)
            .limit(limit)
            .to_list(limit)
        )
    return {
        "publication": releases.status_view(pub) if pub else None,
        "events": events,
        "publishing_enabled": releases.enabled(),
        "independent_admin": admin.id != d.get("owner_id"),
        "legacy_approval": "approval_hash" not in d,
    }


@router.post("/{draft_id}/preview")
async def publication_preview(
    draft_id: str, data: releases.Listing, response: Response, admin: User = Depends(require_admin)
):
    response.headers["Cache-Control"] = "private, no-store"
    return await releases.preview(db, draft_id, admin, data)


@router.post("/{draft_id}/publish")
async def publish_course(
    draft_id: str, data: releases.PublishRequest, admin: User = Depends(require_admin)
):
    return await releases.publish(db, draft_id, admin, data)


@router.post("/{draft_id}/visibility")
async def change_visibility(
    draft_id: str, data: releases.VisibilityRequest, admin: User = Depends(require_admin)
):
    return await releases.visibility(db, draft_id, admin, data)


@router.post("/{draft_id}/verify")
async def verify_publication(draft_id: str, _: User = Depends(require_admin)):
    async def check(s):
        pub = await db.ai_publications.find_one({"_id": draft_id}, session=s)
        if not pub:
            raise HTTPException(404, "Publication not found.")
        await releases.verify_release(db, pub, s)
        return {"verified": True, "version": pub["version"], "lesson_count": pub["lesson_count"]}

    return await releases.transaction(db, check)
