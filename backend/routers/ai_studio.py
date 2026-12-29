"""Studio authoring, academic review and administrator publication."""

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, UploadFile, File, Form

from starlette.concurrency import run_in_threadpool
from services.ai_materials import extract_material, MaterialError, MAX_BYTES, MAX_TOTAL, MAX_FILES
from auth import require_admin, require_roles
from database import db
from routers.ai_publications import router as publication_router
from services.ai_publication import approval_digest, create_indexes as create_publication_indexes
from models.ai_studio import Assignment, DraftInput, DraftUpdate, InstructorPolicy
from models.user import InviteIdentity, User, UserRole
from models.ai_outline import RevisionInput, OutlineEdit
from services.ai_outline_provider import config
from services.ai_outline_worker import BUSY, quota_summary, create_outline_indexes
from services import account_activation as activation, studio_store as store
from services import studio_exams as exams

router = APIRouter(tags=["instructor-studio"])
router.include_router(publication_router)
staff_role = require_roles(UserRole.ADMIN, UserRole.INSTRUCTOR)


async def staff(user: User = Depends(staff_role)):
    if user.role == UserRole.INSTRUCTOR and not user.is_verified:
        raise HTTPException(403, "Verify your instructor email first")
    return user


DEFAULT_POLICY = InstructorPolicy().model_dump()
PUBLIC_USER = {
    "_id": 1,
    "name": 1,
    "email": 1,
    "blocked": 1,
    "is_verified": 1,
    "ai_policy": 1,
    "ai_outline_usage": 1,
}


def now():
    return datetime.now(timezone.utc)


def public(doc):
    if "outline" in doc or "studio_ids" in doc:
        doc = store.expose(doc)
    return {**{k: v for k, v in doc.items() if k != "_id"}, "id": str(doc["_id"])}


def account(doc):
    return {
        **public({k: v for k, v in doc.items() if k != "ai_outline_usage"}),
        "ai_policy": {**DEFAULT_POLICY, **(doc.get("ai_policy") or {})},
        "usage": quota_summary(doc),
    }


def draft_scope(user):
    return {} if user.role == UserRole.ADMIN else {"owner_id": user.id}


async def create_studio_indexes():
    await store.indexes(db)
    await exams.indexes(db)
    await db.ai_course_drafts.create_index([("owner_id", 1), ("updated_at", -1)])
    await db.courses.create_index("instructor_id")
    await create_outline_indexes()
    await create_publication_indexes(db)
    await db.ai_course_drafts.create_index([("status", 1), ("updated_at", -1)])


@router.get("/admin/instructors")
async def list_instructors(_: User = Depends(require_admin)):
    docs = await db.users.find({"role": "instructor"}, PUBLIC_USER).sort("name", 1).to_list(1000)
    return [account(d) for d in docs]


@router.post("/admin/instructors", status_code=201)
async def create_instructor(
    data: InviteIdentity, background: BackgroundTasks, admin: User = Depends(require_admin)
):
    user = await activation.create(db, background, data, UserRole.INSTRUCTOR, actor_id=admin.id)
    return {"id": user.id, "email": user.email, "message": "Instructor invitation queued."}


@router.put("/admin/instructors/{instructor_id}/policy")
async def set_policy(instructor_id: str, data: InstructorPolicy, _: User = Depends(require_admin)):
    result = await db.users.update_one(
        {"_id": instructor_id, "role": "instructor"},
        {"$set": {"ai_policy": data.model_dump(), "updated_at": now().isoformat()}},
    )
    if not result.matched_count:
        raise HTTPException(404, "Instructor not found")
    return {"ai_policy": data.model_dump()}


@router.put("/admin/courses/{course_id}/instructor")
async def assign_course(course_id: str, data: Assignment, admin: User = Depends(require_admin)):
    from services.ai_catalogue import assert_manual

    assert_manual(await db.courses.find_one({"_id": course_id}, {"studio_managed": 1}))
    if data.instructor_id:
        teacher = await db.users.find_one(
            {
                "_id": data.instructor_id,
                "role": "instructor",
                "blocked": {"$ne": True},
                "is_verified": True,
            },
            {"name": 1},
        )
        if not teacher:
            raise HTTPException(404, "Active, verified instructor not found")
        owner, name = data.instructor_id, teacher["name"]
    else:
        owner, name = admin.id, admin.name
    result = await db.courses.update_one(
        {"_id": course_id, "studio_managed": {"$ne": True}},
        {
            "$set": {
                "instructor_id": owner,
                "instructor_name": name,
                "updated_at": now().isoformat(),
                "instructor_assignment_updated_by": admin.id,
            }
        },
    )
    if not result.matched_count:
        raise HTTPException(404, "Course not found")
    return {"instructor_id": owner, "instructor_name": name}


@router.get("/admin/ai-studio/settings")
async def admin_settings(_: User = Depends(require_admin)):
    return config()


@router.get("/instructor/courses")
async def instructor_courses(user: User = Depends(staff)):
    scope = {} if user.role == UserRole.ADMIN else {"instructor_id": user.id}
    docs = (
        await db.courses.find(
            scope,
            {
                "title": 1,
                "slug": 1,
                "studio_managed": 1,
                "instructor_id": 1,
                "instructor_name": 1,
                "is_published": 1,
                "duration": 1,
            },
        )
        .sort("title", 1)
        .to_list(1000)
    )
    return [public(d) for d in docs]


@router.get("/instructor/dashboard")
async def dashboard(user: User = Depends(staff)):
    scope = {} if user.role == UserRole.ADMIN else {"instructor_id": user.id}
    doc = await db.users.find_one({"_id": user.id}, {"ai_policy": 1, "ai_outline_usage": 1})
    return {
        "assigned_courses": await db.courses.count_documents(scope),
        "drafts": await db.ai_course_drafts.count_documents(draft_scope(user)),
        "ai_policy": {**DEFAULT_POLICY, **((doc or {}).get("ai_policy") or {})},
        "generation_available": config()["generation_available"],
        "usage": quota_summary(doc),
    }


@router.get("/ai-courses/drafts")
async def list_drafts(
    user: User = Depends(staff), skip: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)
):
    scope = draft_scope(user)
    docs = (
        await db.ai_course_drafts.find(
            scope,
            {
                "syllabus": 0,
                "outline": 0,
                "job_history": 0,
                "materials": 0,
                "lesson_content": 0,
                "assessments": 0,
                "review_events": 0,
                "approval_hash": 0,
                "studio_store": 0,
                "studio_ids": 0,
            },
        )
        .sort("updated_at", -1)
        .skip(skip)
        .limit(limit)
        .to_list(limit)
    )
    return {"items": [public(d) for d in docs], "total": await db.ai_course_drafts.count_documents(scope)}


@router.post("/ai-courses/drafts", status_code=201)
async def create_draft(data: DraftInput, user: User = Depends(staff)):
    stamp = now().isoformat()
    doc = {
        **data.model_dump(),
        "_id": str(uuid4()),
        "owner_id": user.id,
        "owner_name": user.name,
        "status": "draft",
        "revision": 1,
        "created_at": stamp,
        "updated_at": stamp,
    }
    await db.ai_course_drafts.insert_one(store.install_new(doc))
    return public(doc)


async def get_owned_draft(draft_id, user):
    doc = await store.read(db, {"_id": draft_id, **draft_scope(user)})
    if not doc:
        raise HTTPException(404, "Draft not found")
    return doc


@router.get("/ai-courses/drafts/{draft_id}")
async def read_draft(draft_id: str, user: User = Depends(staff)):
    return public(await get_owned_draft(draft_id, user))


@router.put("/ai-courses/drafts/{draft_id}")
async def update_draft(draft_id: str, data: DraftUpdate, user: User = Depends(staff)):
    previous = await get_owned_draft(draft_id, user)
    if previous.get("lesson_content"):
        raise HTTPException(409, "Export or clear lesson content before changing curriculum or sources.")
    values = data.model_dump(exclude={"revision"})
    updates = {**values, "updated_at": now().isoformat()}
    if previous.get("outline") and any(previous.get(k) != v for k, v in values.items()):
        updates.update(
            outline_stale=True,
            outline_status="review",
            outline_approved_at=None,
            outline_approved_by=None,
        )
    result = await db.ai_course_drafts.update_one(
        {
            "_id": draft_id,
            **draft_scope(user),
            "revision": data.revision,
            "status": {"$in": ["draft", "changes_requested"]},
            "job.status": {"$nin": list(BUSY)},
        },
        {"$set": updates, "$inc": {"revision": 1}},
    )
    if not result.matched_count:
        raise HTTPException(409, "Draft changed; reopen it before editing again")
    return public(await get_owned_draft(draft_id, user))


@router.delete("/ai-courses/drafts/{draft_id}", status_code=204)
async def delete_draft(draft_id: str, revision: int = Query(..., ge=1), user: User = Depends(staff)):
    await get_owned_draft(draft_id, user)
    await store.remove(
        db,
        {
            "_id": draft_id,
            **draft_scope(user),
            "revision": revision,
            "status": "draft",
            "review_events": {"$exists": False},
            "job.status": {"$nin": list(BUSY)},
        },
    )


@router.get("/ai-courses/usage")
async def usage(user: User = Depends(staff)):
    doc = await db.users.find_one({"_id": user.id}, {"ai_policy": 1, "ai_outline_usage": 1})
    return {**quota_summary(doc), **config()}


def editable_filter(draft_id, user, revision):
    return {
        "_id": draft_id,
        **draft_scope(user),
        "revision": revision,
        "status": {"$in": ["draft", "changes_requested"]},
        "job.status": {"$nin": list(BUSY)},
    }


@router.post("/ai-courses/drafts/{draft_id}/generate-outline", status_code=202)
async def enqueue_outline(draft_id: str, data: RevisionInput, user: User = Depends(staff)):
    draft = await get_owned_draft(draft_id, user)
    if draft.get("lesson_content") or draft.get("assessments"):
        raise HTTPException(409, "Clear assessments and saved lessons before replacing the curriculum.")
    if not config()["generation_available"]:
        raise HTTPException(503, "AI generation is not configured or enabled")
    account_doc = await db.users.find_one({"_id": user.id}, {"ai_policy": 1, "ai_outline_usage": 1})
    q = quota_summary(account_doc)
    if not q["allowed"]:
        raise HTTPException(403, "AI generation is disabled for this account")
    if q["remaining"] <= 0:
        raise HTTPException(429, "Monthly AI generation allowance exhausted")
    stamp = now().isoformat()
    job = {
        "id": str(uuid4()),
        "status": "queued",
        "requested_by": user.id,
        "queued_at": stamp,
        "attempt_reserved": False,
        "error": None,
        "usage": {},
    }
    update = {"$set": {"job": job, "updated_at": stamp}, "$inc": {"revision": 1}}
    if draft.get("job"):
        update["$push"] = {"job_history": {"$each": [draft["job"]], "$slice": -50}}
    result = await db.ai_course_drafts.update_one(editable_filter(draft_id, user, data.revision), update)
    if not result.matched_count:
        raise HTTPException(409, "Draft changed or generation already in progress. Reload the draft.")
    return public(await get_owned_draft(draft_id, user))


@router.post("/ai-courses/drafts/{draft_id}/cancel-outline")
async def cancel_outline(draft_id: str, data: RevisionInput, user: User = Depends(staff)):
    await get_owned_draft(draft_id, user)
    stamp = now().isoformat()
    result = await db.ai_course_drafts.update_one(
        {"_id": draft_id, **draft_scope(user), "revision": data.revision, "job.status": "queued"},
        {
            "$set": {"job.status": "cancelled", "job.finished_at": stamp, "updated_at": stamp},
            "$inc": {"revision": 1},
        },
    )
    if not result.matched_count:
        raise HTTPException(409, "Only queued jobs can be cancelled. Reload the draft.")
    return public(await get_owned_draft(draft_id, user))


@router.put("/ai-courses/drafts/{draft_id}/outline")
async def edit_outline(draft_id: str, data: OutlineEdit, user: User = Depends(staff)):
    draft = await get_owned_draft(draft_id, user)
    try:
        data.outline.validate_weeks(draft["duration_weeks"])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    await store.change(
        db,
        editable_filter(draft_id, user, data.revision),
        lambda d: store.update_outline(d, data.outline.model_dump()),
    )
    return public(await get_owned_draft(draft_id, user))


@router.post("/ai-courses/drafts/{draft_id}/approve-outline")
async def approve_outline(draft_id: str, data: RevisionInput, user: User = Depends(staff)):
    draft = await get_owned_draft(draft_id, user)
    if not draft.get("outline") or draft.get("outline_stale"):
        raise HTTPException(409, "Generate or update the outline to match the current requirements first")
    stamp = now().isoformat()
    result = await db.ai_course_drafts.update_one(
        editable_filter(draft_id, user, data.revision),
        {
            "$set": {
                "outline_status": "approved",
                "outline_approved_at": stamp,
                "outline_approved_by": user.id,
                "updated_at": stamp,
            },
            "$inc": {"revision": 1},
        },
    )
    if not result.matched_count:
        raise HTTPException(409, "Draft changed or generation in progress. Reload the draft.")
    return public(await get_owned_draft(draft_id, user))


@router.post("/ai-courses/drafts/{draft_id}/materials")
async def upload_material(
    draft_id: str,
    revision: int = Form(..., ge=1),
    file: UploadFile = File(...),
    user: User = Depends(staff),
):
    draft = await get_owned_draft(draft_id, user)
    if draft["revision"] != revision or (draft.get("job") or {}).get("status") in BUSY:
        raise HTTPException(409, "Draft changed or generation is active. Refresh first.")
    existing = draft.get("materials", [])
    if len(existing) >= MAX_FILES:
        raise HTTPException(422, "Maximum five materials per draft.")
    try:
        raw = await file.read(MAX_BYTES + 1)
        material = await run_in_threadpool(extract_material, file.filename or "", raw)
    except MaterialError as exc:
        raise HTTPException(422, str(exc)) from None
    finally:
        await file.close()
    if any(m["sha256"] == material["sha256"] for m in existing):
        raise HTTPException(409, "This document is already attached.")
    if sum(m["characters"] for m in existing) + material["characters"] > MAX_TOTAL:
        raise HTTPException(422, "Combined source text exceeds 100,000 characters.")
    material.update(id=str(uuid4()), uploaded_at=now().isoformat())
    return await save_materials(draft_id, user, revision, existing + [material], draft)


async def save_materials(draft_id, user, revision, materials, draft):
    if draft.get("lesson_content"):
        raise HTTPException(409, "Export or clear lesson content before changing curriculum or sources.")
    updates = {"materials": materials, "updated_at": now().isoformat()}
    if draft.get("outline"):
        updates.update(
            outline_stale=True,
            outline_status="review",
            outline_approved_at=None,
            outline_approved_by=None,
        )
    result = await db.ai_course_drafts.update_one(
        editable_filter(draft_id, user, revision), {"$set": updates, "$inc": {"revision": 1}}
    )
    if not result.matched_count:
        raise HTTPException(409, "Draft changed or generation is active. Refresh first.")
    return public(await get_owned_draft(draft_id, user))


@router.delete("/ai-courses/drafts/{draft_id}/materials/{material_id}")
async def remove_material(
    draft_id: str, material_id: str, revision: int = Query(..., ge=1), user: User = Depends(staff)
):
    draft = await get_owned_draft(draft_id, user)
    existing = draft.get("materials", [])
    remaining = [m for m in existing if m["id"] != material_id]
    if len(remaining) == len(existing):
        raise HTTPException(404, "Material not found")
    return await save_materials(draft_id, user, revision, remaining, draft)


from services.ai_lessons import BatchInput, LessonEdit, targets, key, snapshot, LessonContent


@router.post("/ai-courses/drafts/{draft_id}/generate-lessons", status_code=202)
async def enqueue_lessons(draft_id: str, data: BatchInput, user: User = Depends(staff)):
    d = await get_owned_draft(draft_id, user)
    if d.get("outline_status") != "approved" or d.get("outline_stale"):
        raise HTTPException(409, "Approve the current outline first.")
    if not config()["generation_available"]:
        raise HTTPException(503, "AI generation disabled.")
    try:
        selected = targets(d, data.module, data.lesson)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if not data.replace:
        selected = [(i, j) for i, j in selected if key(i, j) not in d.get("lesson_content", {})]
    if not selected:
        raise HTTPException(409, "No missing lessons; explicitly select replacement to regenerate.")
    q = quota_summary(await db.users.find_one({"_id": user.id}))
    if not q["allowed"] or q["remaining"] < len(selected):
        raise HTTPException(429, "Insufficient monthly generation allowance for this batch.")
    job = {
        "kind": "lessons",
        "id": str(uuid4()),
        "status": "queued",
        "requested_by": user.id,
        "queued_at": now().isoformat(),
        "pending": selected,
        "total": len(selected),
        "completed": 0,
        "error": None,
    }
    result = await db.ai_course_drafts.update_one(
        editable_filter(draft_id, user, data.revision), {"$set": {"job": job}, "$inc": {"revision": 1}}
    )
    if not result.matched_count:
        raise HTTPException(409, "Draft changed or generation active.")
    return public(await get_owned_draft(draft_id, user))


@router.put("/ai-courses/drafts/{draft_id}/lessons/{module}/{lesson}")
async def edit_lesson(
    draft_id: str, module: int, lesson: int, data: LessonEdit, user: User = Depends(staff)
):
    d = await get_owned_draft(draft_id, user)
    if d.get("outline_status") != "approved" or d.get("outline_stale"):
        raise HTTPException(409, "Approve the current outline first.")
    try:
        targets(d, module, lesson)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return await write_lesson(draft_id, store.layout(d)[module]["lessons"][lesson], data, user, True)


async def write_lesson(did, lid, data, user, reviewed, restore=False):
    def save(d):
        store.check(
            d.get("outline_status") == "approved" and not d.get("outline_stale"),
            "Approve the current outline first.",
        )
        i, j = store.locate(d, lid)
        path = key(i, j)
        old = d.setdefault("lesson_content", {}).get(path)
        body = data.content.model_dump()
        store.check(
            not reviewed or all(v.strip() for v in body.values()),
            "Complete every lesson field before marking it reviewed.",
        )
        if old and old["content"] == body:
            if reviewed or restore:
                old["reviewed"] = reviewed
            return
        entry = {"content": body, "reviewed": reviewed, "updated_at": now().isoformat()}
        if old:
            entry["history"] = (old.get("history", []) + [snapshot(old, user.id)])[-3:]
        d["lesson_content"][path] = entry

    await store.change(db, editable_filter(did, user, data.revision), save)
    return public(await get_owned_draft(did, user))


@router.put("/ai-courses/drafts/{draft_id}/content/{lesson_id}")
async def save_by_id(
    draft_id: str, lesson_id: str, data: LessonEdit, reviewed: bool = False, user: User = Depends(staff)
):
    return await write_lesson(draft_id, lesson_id, data, user, reviewed)


@router.get("/ai-courses/drafts/{draft_id}/content/{lesson_id}/versions")
async def versions(
    draft_id: str, lesson_id: str, skip: int = Query(0, ge=0), user: User = Depends(staff)
):
    d = await get_owned_draft(draft_id, user)
    i, j = store.locate(d, lesson_id)
    if "studio_ids" not in d:
        history = d.get("lesson_content", {}).get(key(i, j), {}).get("history", [])
        return {"items": list(reversed(history))[skip : skip + 10], "total": len(history)}
    q = {"draft_id": draft_id, "lesson_id": lesson_id}
    docs = (
        await db.studio_versions.find(q)
        .sort([("saved_at", -1), ("_id", 1)])
        .skip(skip)
        .limit(10)
        .to_list(10)
    )
    return {
        "items": [store.checked_version(x) for x in docs],
        "total": await db.studio_versions.count_documents(q),
    }


@router.delete("/ai-courses/drafts/{draft_id}/lesson-content")
async def clear_lessons(draft_id: str, revision: int = Query(..., ge=1), user: User = Depends(staff)):
    def clear(d):
        store.check(not d.get("assessments"), "Remove dependent assessments first.")
        d.pop("lesson_content", None)

    await store.change(db, editable_filter(draft_id, user, revision), clear)
    return public(await get_owned_draft(draft_id, user))


@router.post("/ai-courses/drafts/{draft_id}/lessons/{module}/{lesson}/restore/{version_id}")
async def restore_lesson(
    draft_id: str,
    module: int,
    lesson: int,
    version_id: str,
    data: RevisionInput,
    user: User = Depends(staff),
):
    d = await get_owned_draft(draft_id, user)
    if module < 0 or lesson < 0 or (module, lesson) not in store.positions(d).values():
        raise HTTPException(404, "Lesson not found.")
    return await restore_version(
        draft_id, store.layout(d)[module]["lessons"][lesson], version_id, data, user
    )


@router.post("/ai-courses/drafts/{draft_id}/content/{lesson_id}/restore/{version_id}")
async def restore_version(
    draft_id: str, lesson_id: str, version_id: str, data: RevisionInput, user: User = Depends(staff)
):
    d = await get_owned_draft(draft_id, user)
    i, j = store.locate(d, lesson_id)
    entry = d.get("lesson_content", {}).get(key(i, j), {})
    version = next((v for v in entry.get("history", []) if v["id"] == version_id), None)
    if not version:
        row = await db.studio_versions.find_one(
            {"draft_id": draft_id, "lesson_id": lesson_id, "item.id": version_id}
        )
        if row:
            version = store.checked_version(row)
    if not version:
        raise HTTPException(404, "Version not found.")
    return await write_lesson(
        draft_id,
        lesson_id,
        LessonEdit(revision=data.revision, content=version["content"]),
        user,
        False,
        restore=True,
    )


from services.ai_assessments import Request as AssessmentRequest, Edit as AssessmentEdit, fingerprint


@router.post("/ai-courses/drafts/{draft_id}/generate-assessment", status_code=202)
async def enqueue_assessment(draft_id: str, data: AssessmentRequest, user: User = Depends(staff)):
    d = await get_owned_draft(draft_id, user)
    if d.get("outline_status") != "approved" or d.get("outline_stale"):
        raise HTTPException(409, "Approve outline first.")
    store.check(
        data.kind != "final" or data.module is None, "A final examination must cover the whole course."
    )
    if len(d.get("assessments", [])) >= 5:
        raise HTTPException(409, "Delete an assessment before generating another.")
    if not config()["generation_available"]:
        raise HTTPException(503, "AI generation disabled.")
    try:
        fingerprint(d, data.module)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    q = quota_summary(await db.users.find_one({"_id": user.id}))
    if not q["allowed"] or q["remaining"] < 1:
        raise HTTPException(429, "Insufficient allowance.")
    job = {
        "kind": "assessment",
        "id": str(uuid4()),
        "status": "queued",
        "requested_by": user.id,
        "queued_at": now().isoformat(),
        "request": data.model_dump(exclude={"revision"}),
    }
    r = await db.ai_course_drafts.update_one(
        editable_filter(draft_id, user, data.revision), {"$set": {"job": job}, "$inc": {"revision": 1}}
    )
    if not r.matched_count:
        raise HTTPException(409, "Draft changed or generation active.")
    return public(await get_owned_draft(draft_id, user))


@router.put("/ai-courses/drafts/{draft_id}/assessments/{assessment_id}")
async def edit_assessment(
    draft_id: str, assessment_id: str, data: AssessmentEdit, user: User = Depends(staff)
):
    d = await get_owned_draft(draft_id, user)
    entry = next((a for a in d.get("assessments", []) if a["id"] == assessment_id), None)
    if not entry:
        raise HTTPException(404, "Assessment not found.")
    store.check(data.revision == d["revision"], "The assessment changed. Refresh this draft.")
    if data.reviewed:
        try:
            valid = (
                d.get("outline_status") == "approved"
                and not d.get("outline_stale")
                and fingerprint(d, entry["request"]["module"]) == entry["fingerprint"]
            )
        except (ValueError, KeyError):
            valid = False
        if not valid:
            raise HTTPException(409, "Teaching content changed; generate a fresh assessment.")

    def save(doc):
        a = next(x for x in doc["assessments"] if x["id"] == assessment_id)
        a.update(assessment=data.assessment.model_dump(), reviewed=data.reviewed)
        a["request"].update(
            count=len(data.assessment.questions),
            types=sorted({q.question_type for q in data.assessment.questions}),
        )

    await store.change(db, editable_filter(draft_id, user, data.revision), save)
    return public(await get_owned_draft(draft_id, user))


@router.delete("/ai-courses/drafts/{draft_id}/assessments/{assessment_id}")
async def delete_assessment(
    draft_id: str, assessment_id: str, revision: int = Query(..., ge=1), user: User = Depends(staff)
):
    def remove(doc):
        items = doc.get("assessments", [])
        doc["assessments"] = [a for a in items if a["id"] != assessment_id]
        store.check(len(doc["assessments"]) < len(items), "Assessment not found.")

    await store.change(db, editable_filter(draft_id, user, revision), remove)
    return public(await get_owned_draft(draft_id, user))


def reviewed_scope():
    return {
        "$or": [
            {"review_events.0": {"$exists": True}},
            {"studio_store.counts.studio_reviews": {"$gt": 0}},
        ]
    }


# Phase 7A: review events and in-app notifications are committed atomically
# with the draft state. No live course or examination writes.
from typing import Literal
from pydantic import BaseModel, Field
from services.ai_review import transition, readiness


class ReviewAction(BaseModel):
    revision: int = Field(ge=1)
    action: Literal["submit", "resubmit", "begin", "comment", "request_changes", "approve", "reject"]
    comment: str = Field(default="", max_length=2000)


@router.get("/admin/ai-studio/reviews")
async def review_queue(
    _: User = Depends(require_admin),
    skip: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    state: Literal["all", "awaiting_publication", "published", "withdrawn"] = Query("all"),
):
    scope = reviewed_scope()
    if state == "awaiting_publication":
        scope.update({"status": "approved", "publication": {"$exists": False}})
    elif state in ("published", "withdrawn"):
        scope["publication.is_published"] = state == "published"
    docs = (
        await db.ai_course_drafts.find(
            scope,
            {"title": 1, "owner_name": 1, "status": 1, "revision": 1, "updated_at": 1, "publication": 1},
        )
        .sort("updated_at", -1)
        .skip(skip)
        .limit(limit)
        .to_list(limit)
    )
    return {"items": [public(d) for d in docs], "total": await db.ai_course_drafts.count_documents(scope)}


@router.get("/ai-courses/review-notifications")
async def review_notifications(user: User = Depends(staff), skip: int = Query(0, ge=0)):
    scope = {**draft_scope(user), **reviewed_scope()}
    docs = (
        await db.ai_course_drafts.find(
            scope, {"title": 1, "status": 1, "publication": 1, "review_events": {"$slice": -1}}
        )
        .sort("updated_at", -1)
        .skip(skip)
        .limit(30)
        .to_list(30)
    )
    for d in docs:
        if not d.get("review_events"):
            tail = await db.studio_reviews.find_one({"draft_id": d["_id"]}, sort=[("position", -1)])
            d["review_events"] = [tail["item"]] if tail else []
    return {"items": [public(d) for d in docs]}


@router.post("/ai-courses/drafts/{draft_id}/review")
async def review_action(draft_id: str, data: ReviewAction, user: User = Depends(staff)):
    d = await get_owned_draft(draft_id, user)
    actor = "admin" if user.role == UserRole.ADMIN else "owner"
    # Admin-owned drafts may be submitted, but never self-approved.
    if data.action in {"submit", "resubmit"} and d["owner_id"] == user.id:
        actor = "owner"
    if data.action not in {"submit", "resubmit"} and d["owner_id"] == user.id:
        raise HTTPException(403, "A different administrator must review this course")
    if data.revision != d["revision"] or (d.get("job") or {}).get("status") in BUSY:
        raise HTTPException(409, "Refresh draft or wait for generation to finish")
    try:
        target = transition(d["status"], data.action, actor, data.comment)
    except ValueError as e:
        raise HTTPException(409, str(e))
    if data.action in {"submit", "resubmit", "approve"}:
        errors = readiness(d, fingerprint)
        if errors:
            raise HTTPException(409, "; ".join(errors))
    stamp = now().isoformat()
    event = {
        "id": str(uuid4()),
        "action": data.action,
        "from": d["status"],
        "to": target,
        "actor_id": user.id,
        "actor_name": user.name,
        "comment": data.comment.strip(),
        "at": stamp,
        "revision": data.revision + 1,
    }
    updates = {"status": target, "updated_at": stamp}
    if target == "approved":
        if "studio_ids" in d:
            updates["approval_format"] = 2
        updates["approved_revision"] = data.revision + 1
        updates["approval_hash"] = approval_digest(
            {
                **d,
                **updates,
                "revision": data.revision + 1,
                "review_events": [*d.get("review_events", []), event],
            }
        )

    def apply_review(doc):
        store.check(
            approval_digest(doc) == approval_digest(d), "Draft changed. Refresh before reviewing."
        )
        doc.update(updates)
        doc.setdefault("review_events", []).append(event)

    await store.change(
        db,
        {
            "_id": draft_id,
            **draft_scope(user),
            "revision": data.revision,
            "status": d["status"],
            "job.status": {"$nin": list(BUSY)},
        },
        apply_review,
        review=True,
    )
    return public(await get_owned_draft(draft_id, user))


class AuthorAssessment(AssessmentEdit):
    kind: Literal["final", "quiz", "capstone", "assignment"]
    module: int | None = Field(default=None, ge=0)


@router.post("/ai-courses/drafts/{draft_id}/assessments")
async def add_assessment(draft_id: str, data: AuthorAssessment, user: User = Depends(staff)):
    def create(d):
        store.check(
            d.get("outline_status") == "approved" and not d.get("outline_stale"),
            "Approve this curriculum first.",
        )
        store.check(data.kind != "final" or data.module is None, "Finals must cover the whole course.")
        store.check(len(d.get("assessments", [])) < 5, "Limit of five assessments reached.")
        try:
            fp = fingerprint(d, data.module)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        entry = {
            "id": str(uuid4()),
            "assessment": data.assessment.model_dump(),
            "reviewed": False,
            "fingerprint": fp,
            "request": {
                "kind": data.kind,
                "module": data.module,
                "count": len(data.assessment.questions),
                "difficulty": "mixed",
                "types": sorted({q.question_type for q in data.assessment.questions}),
            },
        }
        d.setdefault("assessments", []).append(entry)

    await store.change(db, editable_filter(draft_id, user, data.revision), create)
    return public(await get_owned_draft(draft_id, user))


router.include_router(exams.routes(staff))
