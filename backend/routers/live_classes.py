"""Private instructor workspace. No AI requests or publication in Phase 1."""
import os
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pymongo.errors import DuplicateKeyError

from auth import require_admin, require_roles
from database import db
from models.ai_studio import Assignment, DraftInput, DraftUpdate, InstructorCreate, InstructorPolicy
from models.user import User, UserRole
from routers.auth import _create_verification_token, _build_verification_url, send_verification_email
from utils.security import hash_password

router = APIRouter(tags=["instructor-studio"])
staff_role = require_roles(UserRole.ADMIN, UserRole.INSTRUCTOR)

async def staff(user: User = Depends(staff_role)):
    if user.role == UserRole.INSTRUCTOR and not user.is_verified:
        raise HTTPException(403, "Verify your instructor email first")
    return user
DEFAULT_POLICY = InstructorPolicy().model_dump()
PUBLIC_USER = {"_id": 1, "name": 1, "email": 1, "blocked": 1, "is_verified": 1, "ai_policy": 1}

def now():
    return datetime.now(timezone.utc)

def public(doc):
    return {**{k: v for k, v in doc.items() if k != "_id"}, "id": str(doc["_id"])}

def account(doc):
    return {**public(doc), "ai_policy": {**DEFAULT_POLICY, **(doc.get("ai_policy") or {})}}

def draft_scope(user):
    return {} if user.role == UserRole.ADMIN else {"owner_id": user.id}

def config():
    return {"generation_available": False,
            "provider_configured": bool(os.getenv("OPENAI_API_KEY", "").strip()),
            "model": os.getenv("ORBAL_AI_MODEL", "").strip() or None,
            "reason": "AI generation is introduced in Phase 2."}

async def create_studio_indexes():
    await db.ai_course_drafts.create_index([("owner_id", 1), ("updated_at", -1)])
    await db.courses.create_index("instructor_id")

@router.get("/admin/instructors")
async def list_instructors(_: User = Depends(require_admin)):
    docs = await db.users.find({"role": "instructor"}, PUBLIC_USER).sort("name", 1).to_list(1000)
    return [account(d) for d in docs]

@router.post("/admin/instructors", status_code=201)
async def create_instructor(data: InstructorCreate, background: BackgroundTasks, _: User = Depends(require_admin)):
    email = str(data.email).lower()
    if await db.users.find_one({"email": email}):
        raise HTTPException(409, "Email already registered; use a separate instructor account")
    raw, hashed, expires = _create_verification_token()
    user = User(email=email, name=data.name, password_hash=hash_password(data.password),
                role=UserRole.INSTRUCTOR, is_verified=False,
                verification_token_hash=hashed, verification_token_expires_at=expires,
                verification_sent_at=now())
    doc = user.to_mongo()
    doc["ai_policy"] = DEFAULT_POLICY.copy()
    try:
        await db.users.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(409, "Account could not be created; email or verification token already exists")
    background.add_task(send_verification_email, email, data.name, _build_verification_url(raw, "/instructor"))
    return {"id": user.id, "email": email, "message": "Account created; verification email queued for sending."}

@router.put("/admin/instructors/{instructor_id}/policy")
async def set_policy(instructor_id: str, data: InstructorPolicy, _: User = Depends(require_admin)):
    result = await db.users.update_one({"_id": instructor_id, "role": "instructor"},
                                      {"$set": {"ai_policy": data.model_dump(), "updated_at": now().isoformat()}})
    if not result.matched_count:
        raise HTTPException(404, "Instructor not found")
    return {"ai_policy": data.model_dump()}

@router.put("/admin/courses/{course_id}/instructor")
async def assign_course(course_id: str, data: Assignment, admin: User = Depends(require_admin)):
    if data.instructor_id:
        teacher = await db.users.find_one({"_id": data.instructor_id, "role": "instructor", "blocked": {"$ne": True}, "is_verified": True}, {"name": 1})
        if not teacher:
            raise HTTPException(404, "Active, verified instructor not found")
        owner, name = data.instructor_id, teacher["name"]
    else:
        owner, name = admin.id, admin.name
    result = await db.courses.update_one({"_id": course_id}, {"$set": {
        "instructor_id": owner, "instructor_name": name, "updated_at": now().isoformat(),
        "instructor_assignment_updated_by": admin.id}})
    if not result.matched_count:
        raise HTTPException(404, "Course not found")
    return {"instructor_id": owner, "instructor_name": name}

@router.get("/admin/ai-studio/settings")
async def admin_settings(_: User = Depends(require_admin)):
    return config()

@router.get("/instructor/courses")
async def instructor_courses(user: User = Depends(staff)):
    scope = {} if user.role == UserRole.ADMIN else {"instructor_id": user.id}
    docs = await db.courses.find(scope, {"title": 1, "slug": 1, "instructor_id": 1, "instructor_name": 1, "is_published": 1, "duration": 1}).sort("title", 1).to_list(1000)
    return [public(d) for d in docs]

@router.get("/instructor/dashboard")
async def dashboard(user: User = Depends(staff)):
    scope = {} if user.role == UserRole.ADMIN else {"instructor_id": user.id}
    doc = await db.users.find_one({"_id": user.id}, {"ai_policy": 1})
    return {"assigned_courses": await db.courses.count_documents(scope),
            "drafts": await db.ai_course_drafts.count_documents(draft_scope(user)),
            "ai_policy": {**DEFAULT_POLICY, **((doc or {}).get("ai_policy") or {})},
            "generation_available": False}

@router.get("/ai-courses/drafts")
async def list_drafts(user: User = Depends(staff), skip: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    scope = draft_scope(user)
    docs = await db.ai_course_drafts.find(scope, {"syllabus": 0}).sort("updated_at", -1).skip(skip).limit(limit).to_list(limit)
    return {"items": [public(d) for d in docs], "total": await db.ai_course_drafts.count_documents(scope)}

@router.post("/ai-courses/drafts", status_code=201)
async def create_draft(data: DraftInput, user: User = Depends(staff)):
    stamp = now().isoformat()
    doc = {**data.model_dump(), "_id": str(uuid4()), "owner_id": user.id, "owner_name": user.name,
           "status": "draft", "revision": 1, "created_at": stamp, "updated_at": stamp}
    await db.ai_course_drafts.insert_one(doc)
    return public(doc)

async def get_owned_draft(draft_id, user):
    doc = await db.ai_course_drafts.find_one({"_id": draft_id, **draft_scope(user)})
    if not doc:
        raise HTTPException(404, "Draft not found")
    return doc

@router.get("/ai-courses/drafts/{draft_id}")
async def read_draft(draft_id: str, user: User = Depends(staff)):
    return public(await get_owned_draft(draft_id, user))

@router.put("/ai-courses/drafts/{draft_id}")
async def update_draft(draft_id: str, data: DraftUpdate, user: User = Depends(staff)):
    await get_owned_draft(draft_id, user)
    result = await db.ai_course_drafts.update_one(
        {"_id": draft_id, **draft_scope(user), "revision": data.revision, "status": "draft"},
        {"$set": {**data.model_dump(exclude={"revision"}), "updated_at": now().isoformat()}, "$inc": {"revision": 1}})
    if not result.matched_count:
        raise HTTPException(409, "Draft changed; reopen it before editing again")
    return public(await get_owned_draft(draft_id, user))

@router.delete("/ai-courses/drafts/{draft_id}", status_code=204)
async def delete_draft(draft_id: str, revision: int = Query(..., ge=1), user: User = Depends(staff)):
    await get_owned_draft(draft_id, user)
    result = await db.ai_course_drafts.delete_one({"_id": draft_id, **draft_scope(user), "revision": revision, "status": "draft"})
    if not result.deleted_count:
        raise HTTPException(409, "Draft changed; reopen it before deleting")
