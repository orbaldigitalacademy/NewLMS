"""Release reviewed assessments into the existing LMS quiz and attempt collections."""

import os
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import Field
from auth import require_admin
from database import db
from models.user import User
from services import ai_publication as pub
from services.studio_store import check, atomic, now

MANUAL = {"essay", "practical"}


def enabled():
    return pub.enabled() and os.getenv("ORBAL_STUDIO_EXAMS", "").lower() in ("true", "1", "yes")


def require_enabled():
    if not enabled():
        raise HTTPException(403, "Assessment publishing is disabled.")


class Plan(pub.Strict):
    revision: int = Field(ge=1)
    version: int = Field(ge=1)
    assessment_id: str = Field(min_length=1, max_length=150)
    passing_score: int = Field(ge=1, le=100)
    max_attempts: int = Field(ge=1, le=10)
    duration_minutes: int = Field(ge=1, le=480)
    randomize_questions: bool = True
    shuffle_options: bool = True


class Publish(pub.Strict):
    plan: Plan
    preview_hash: str = Field(pattern="^[0-9a-f]{64}$")
    confirmed: bool


class Pause(pub.Strict):
    version: int = Field(ge=1)
    paused: bool
    reason: str = Field(min_length=3, max_length=500)


class Marks(pub.Strict):
    points: dict[str, int]
    feedback: str = Field(min_length=2, max_length=2000)
    confirmed: bool


async def indexes(database):
    await database.studio_exam_releases.create_index([("draft_id", 1), ("assessment_id", 1)], unique=True)
    await database.studio_exam_releases.create_index("final_course", unique=True, sparse=True)
    await database.studio_exam_audit.create_index([("quiz_id", 1), ("at", -1)])
    await database.quiz_attempts.create_index(
        [("grading_status", 1), ("course_id", 1), ("submitted_at", 1)]
    )


def projection(d, release, plan):
    selected = next((x for x in d["assessments"] if x["id"] == plan.assessment_id), None)
    check(selected and selected.get("reviewed"), "Select a reviewed assessment from this approval.")
    kind = selected["request"].get("kind")
    scope = selected["request"]["module"]
    check(kind in ("final", "quiz", "assignment", "capstone"), "Unsupported assessment.")
    check(kind != "final" or scope is None, "A final examination must cover the whole course.")
    _, lessons = pub.render_release(d, pub.Listing.model_validate(release["listing"]))
    required = [l["_id"] for l in lessons if scope is None or l["module_number"] == scope + 1]
    check(required, "Missing published lessons.")
    a = selected["assessment"]
    qid = pub.source_id(d["_id"], "assessment:" + selected["id"])
    questions = [
        {**q, "id": pub.source_id(qid, "question:" + str(i))} for i, q in enumerate(a["questions"])
    ]
    check(
        a["title"].strip() and a["instructions"].strip(),
        "Complete the assessment title and instructions.",
    )
    bank = {
        "_id": qid,
        "course_id": release["course_id"],
        "title": a["title"],
        "description": a["instructions"],
        "questions": questions,
        "quiz_type": "final" if kind == "final" else "lesson",
        "lesson_id": None if kind == "final" else required[-1],
        "is_published": True,
        "passing_score": plan.passing_score,
        "max_attempts": plan.max_attempts,
        "studio_kind": kind,
        "studio_managed": True,
        "studio_lesson_ids": required,
        "studio_owner_id": d["owner_id"],
    }
    settings = {
        "_id": qid,
        "questions_per_attempt": len(questions),
        "duration_minutes": plan.duration_minutes,
        "randomize_questions": plan.randomize_questions,
        "shuffle_options": plan.shuffle_options,
        "exclude_previous_questions": False,
        "subject_counts": {},
    }
    return bank, settings


def bank_hash(bank, settings):
    return pub.digest(
        [
            {k: v for k, v in bank.items() if k not in ("created_at", "updated_at", "studio_paused")},
            settings,
        ]
    )


def brief(release):
    return {
        k: release[k]
        for k in (
            "draft_id",
            "assessment_id",
            "course_id",
            "kind",
            "title",
            "version",
            "paused",
            "published_at",
            "plan",
        )
    } | {"quiz_id": release["_id"]}


async def audit(database, quiz_id, actor, action, s, **data):
    await database.studio_exam_audit.insert_one(
        {
            "_id": str(uuid4()),
            "quiz_id": quiz_id,
            "actor_id": actor,
            "action": action,
            "at": now(),
            **data,
        },
        session=s,
    )


async def check_bank(database, bank, s=None):
    record = await database.studio_exam_releases.find_one({"_id": bank["_id"]}, session=s)
    settings = await database.quiz_exam_settings.find_one({"_id": bank["_id"]}, session=s)
    check(
        record
        and record["bank_hash"] == bank_hash(bank, settings)
        and record["paused"] == bank.get("studio_paused"),
        "Exam verification failed. Contact the Academy.",
    )
    return record


async def prepare(database, did, actor, plan, s):
    d = await pub.source(database, did, actor, s)
    release = await database.ai_publications.find_one({"_id": did}, session=s)
    check(
        release
        and release["is_published"]
        and release["version"] == plan.version
        and release["revision"] == plan.revision,
        "Publish the reviewed course first or refresh its status.",
    )
    await pub.verify_release(database, release, s)
    bank, settings = projection(d, release, plan)
    seal = pub.digest(
        [release["source_hash"], release["approval_event"], plan.model_dump(), bank, settings]
    )
    return bank, settings, seal, release


async def publish(database, did, actor, data):
    require_enabled()
    check(data.confirmed, "Explicit administrator confirmation is required.")

    async def write(s):
        bank, settings, seal, release = await prepare(database, did, actor, data.plan, s)
        check(seal == data.preview_hash, "Preview changed. Review the assessment again.")
        qid = bank["_id"]
        existing = await database.studio_exam_releases.find_one({"_id": qid}, session=s)
        if existing:
            check(existing["preview_hash"] == seal, "This assessment already has a different release.")
            saved = await database.quizzes.find_one({"_id": qid}, session=s)
            check(saved)
            return brief(await check_bank(database, saved, s))
        cid = bank["course_id"]
        if bank["quiz_type"] == "final":
            check(
                not await database.quizzes.find_one({"course_id": cid, "quiz_type": "final"}, session=s),
                "This course already has a final assessment. Existing results must be preserved.",
            )
        # Serialize with changing catalogue visibility, including concurrent withdrawal.
        lock = await database.ai_publications.update_one(
            {"_id": did, "version": data.plan.version, "is_published": True},
            {"$inc": {"assessment_count": 1}},
            session=s,
        )
        check(lock.matched_count)
        item = {
            "_id": qid,
            "draft_id": did,
            "course_id": cid,
            "assessment_id": data.plan.assessment_id,
            "kind": bank["studio_kind"],
            "title": bank["title"],
            "plan": data.plan.model_dump(),
            "published_at": now(),
            "publisher": actor.id,
            "version": 1,
            "paused": False,
            "approval_event": release["approval_event"],
            "preview_hash": seal,
            "bank_hash": bank_hash(bank, settings),
        }
        if item["kind"] == "final":
            item["final_course"] = cid
        stamp = datetime.now(timezone.utc)
        await database.studio_exam_releases.insert_one(item, session=s)
        await database.quizzes.insert_one(
            {**bank, "created_at": stamp, "updated_at": stamp, "studio_paused": False}, session=s
        )
        await database.quiz_exam_settings.insert_one(settings, session=s)
        await audit(database, qid, actor.id, "published", s, version=1, preview_hash=seal)
        return brief(item)

    return await atomic(database, write)


async def authorize_grade(database, bank, user, s=None):
    if not bank or not bank.get("studio_managed"):
        raise HTTPException(404, "Assessment not found.")
    if user.role != "admin" and bank["studio_owner_id"] != user.id:
        raise HTTPException(403, "You do not teach this course.")
    await check_bank(database, bank, s)


def routes(staff):
    r = APIRouter(tags=["studio-exams"])
    base = "/admin/ai-studio/exams/{draft_id}"

    @r.get(base)
    async def status(draft_id: str, admin: User = Depends(require_admin)):
        docs = await db.studio_exam_releases.find({"draft_id": draft_id}).to_list(100)
        items = []
        for doc in docs:
            events = (
                await db.studio_exam_audit.find(
                    {"quiz_id": doc["_id"], "action": {"$in": ["published", "paused", "resumed"]}},
                    {"_id": 0, "preview_hash": 0},
                )
                .sort("at", -1)
                .limit(12)
                .to_list(12)
            )
            items.append({**brief(doc), "events": events})
        return {"enabled": enabled(), "items": items}

    @r.post(base + "/preview")
    async def preview(
        draft_id: str, plan: Plan, response: Response, admin: User = Depends(require_admin)
    ):
        response.headers["Cache-Control"] = "private, no-store"

        async def read(s):
            bank, settings, seal, _ = await prepare(db, draft_id, admin, plan, s)
            return {
                "title": bank["title"],
                "kind": bank["studio_kind"],
                "instructions": bank["description"],
                "required_lessons": len(bank["studio_lesson_ids"]),
                "points": sum(q["points"] for q in bank["questions"]),
                "manual": sum(q["question_type"] in MANUAL for q in bank["questions"]),
                "questions": [
                    {k: q[k] for k in ("question", "options", "question_type", "points")}
                    for q in bank["questions"]
                ],
                "preview_hash": seal,
            }

        return await atomic(db, read)

    @r.post(base + "/publish")
    async def publish_exam(draft_id: str, data: Publish, admin: User = Depends(require_admin)):
        return await publish(db, draft_id, admin, data)

    @r.post(base + "/{quiz_id}/verify")
    async def verify(draft_id: str, quiz_id: str, admin: User = Depends(require_admin)):
        async def read(s):
            bank = await db.quizzes.find_one({"_id": quiz_id, "studio_managed": True}, session=s)
            check(bank)
            rec = await check_bank(db, bank, s)
            check(rec["draft_id"] == draft_id)
            release = await db.ai_publications.find_one({"_id": draft_id}, session=s)
            check(release and release["approval_event"] == rec["approval_event"])
            await pub.verify_release(db, release, s)
            from services.studio_store import read as load

            d = await load(db, {"_id": draft_id}, session=s)
            expected, settings = projection(d, release, Plan.model_validate(rec["plan"]))
            check(bank_hash(expected, settings) == rec["bank_hash"])
            check(
                await db.studio_exam_audit.count_documents(
                    {"quiz_id": quiz_id, "version": {"$exists": True}}, session=s
                )
                == rec["version"]
            )
            return {"verified": True, "version": rec["version"]}

        return await atomic(db, read)

    @r.post(base + "/{quiz_id}/availability")
    async def pause(draft_id: str, quiz_id: str, data: Pause, admin: User = Depends(require_admin)):
        if not data.paused:
            require_enabled()

        async def update(s):
            await pub.source(db, draft_id, admin, s)
            bank = await db.quizzes.find_one({"_id": quiz_id, "studio_managed": True}, session=s)
            check(bank)
            rec = await check_bank(db, bank, s)
            check(
                rec["draft_id"] == draft_id
                and rec["paused"] != data.paused
                and rec["version"] == data.version
            )
            if not data.paused:
                release = await db.ai_publications.find_one({"_id": draft_id}, session=s)
                check(
                    release and release["is_published"], "Relist the course before reopening assessments."
                )
                await pub.verify_release(db, release, s)
            await db.quizzes.update_one(
                {"_id": quiz_id}, {"$set": {"studio_paused": data.paused}}, session=s
            )
            await db.studio_exam_releases.update_one(
                {"_id": quiz_id}, {"$set": {"paused": data.paused}, "$inc": {"version": 1}}, session=s
            )
            await audit(
                db,
                quiz_id,
                admin.id,
                "paused" if data.paused else "resumed",
                s,
                version=data.version + 1,
                reason=data.reason,
            )
            return {"version": data.version + 1, "paused": data.paused}

        return await atomic(db, update)

    @r.get("/ai-courses/marking")
    async def pending(response: Response, user: User = Depends(staff), skip: int = Query(0, ge=0)):
        response.headers["Cache-Control"] = "private, no-store"
        q = {"grading_status": "pending", "studio_managed": True, "user_id": {"$ne": user.id}}
        if user.role != "admin":
            q["studio_owner_id"] = user.id
        rows = []
        async for doc in db.quiz_attempts.find(q).sort("submitted_at", 1).skip(skip).limit(10):
            bank = await db.quizzes.find_one({"_id": doc["quiz_id"]})
            await authorize_grade(db, bank, user)
            rows.append(
                {
                    "id": doc["_id"],
                    "title": bank["title"],
                    "submitted_at": doc["submitted_at"],
                    "automatic_points": doc["earned_points"],
                    "total_points": doc["total_points"],
                    "questions": [
                        {
                            "id": x["id"],
                            "question": x["question"],
                            "points": x["points"],
                            "rubric": x["rubric"],
                            "answer": doc["answers"].get(x["id"], ""),
                        }
                        for x in bank["questions"]
                        if x["question_type"] in MANUAL
                    ],
                }
            )
        return {"items": rows, "total": await db.quiz_attempts.count_documents(q)}

    @r.post("/ai-courses/marking/{attempt_id}")
    async def grade(attempt_id: str, data: Marks, user: User = Depends(staff)):
        check(data.confirmed, "Confirm the marks before submission.")

        async def write(s):
            doc = await db.quiz_attempts.find_one({"_id": attempt_id, "studio_managed": True}, session=s)
            if not doc:
                raise HTTPException(404, "Attempt not found.")
            bank = await db.quizzes.find_one({"_id": doc["quiz_id"]}, session=s)
            await authorize_grade(db, bank, user, s)
            check(
                doc["grading_status"] == "pending" and doc["user_id"] != user.id,
                "Attempt already graded or self-grading is not permitted.",
            )
            bounds = {x["id"]: x["points"] for x in bank["questions"] if x["question_type"] in MANUAL}
            check(
                bounds.keys() == data.points.keys()
                and all(0 <= v <= bounds[k] for k, v in data.points.items()),
                "Enter a valid mark for every written response.",
            )
            earned = doc["earned_points"] + sum(data.points.values())
            score = round(100 * earned / doc["total_points"], 2)
            passed = score >= bank["passing_score"]
            updated = {
                "manual_points": data.points,
                "earned_points": earned,
                "feedback": data.feedback,
                "graded_by": user.id,
                "graded_at": now(),
                "grading_status": "graded",
                "score": score,
                "passed": passed,
            }
            written = await db.quiz_attempts.update_one(
                {"_id": attempt_id, "grading_status": "pending"}, {"$set": updated}, session=s
            )
            check(written.matched_count)
            doc.update(updated)
            if passed:
                await grant(db, bank, doc["user_id"], s)
            await record_pass(db, bank, doc, s)
            await audit(
                db,
                bank["_id"],
                user.id,
                "graded",
                s,
                attempt_id=attempt_id,
                points=data.points,
                score=score,
                passed=passed,
            )
            return doc

        attempt = await atomic(db, write)
        await activate(attempt)
        return {"score": attempt["score"], "passed": attempt["passed"]}

    return r


async def grant(database, bank, uid, s=None):
    enrollment = await database.enrollments.find_one(
        {"course_id": bank["course_id"], "user_id": uid, "access_granted": True}, session=s
    )
    if (
        not enrollment
        or enrollment.get("payment_status") not in (None, "approved")
        or not set(bank["studio_lesson_ids"]).issubset(enrollment.get("completed_lessons") or [])
        or (bank["quiz_type"] == "final" and enrollment.get("is_completed") is not True)
    ):
        raise HTTPException(
            403, "Granted course access and completion of the required lessons are necessary."
        )
    return enrollment


async def start(database, quiz, user):
    """An explicit launch starts one timer. Listing a course does not start an exam."""
    from routers.quiz import choose_questions, ExamSettings, utc_date

    async def begin(s):
        bank = await database.quizzes.find_one(
            {"_id": quiz.id, "is_published": True, "studio_managed": True}, session=s
        )
        check(bank)
        record = await check_bank(database, bank, s)
        await grant(database, bank, user.id, s)
        q = {"quiz_id": quiz.id, "user_id": user.id}
        used = await database.quiz_attempts.count_documents(q, session=s)
        if await database.quiz_attempts.find_one({**q, "grading_status": "pending"}, session=s):
            raise HTTPException(409, "Your last attempt is awaiting marking.")
        if used >= quiz.max_attempts:
            raise HTTPException(403, "Maximum attempts reached.")
        sid = f"{quiz.id}:{user.id}:{used+1}"
        current = await database.quiz_exam_sessions.find_one({"_id": sid}, session=s)
        if current:
            check(current["state"] == "active")
            return current, used
        check(not record["paused"], "New attempts are paused.")
        settings = ExamSettings.model_validate(
            await database.quiz_exam_settings.find_one({"_id": quiz.id}, session=s)
        )
        from datetime import timedelta
        from secrets import SystemRandom

        sampled = choose_questions(quiz, settings, set(), {})
        order = {
            q.id: (
                SystemRandom().sample(q.options, len(q.options))
                if settings.shuffle_options
                else q.options
            )
            for q in sampled
        }
        stamp = datetime.now(timezone.utc)
        doc = {
            "_id": sid,
            **q,
            "attempt_number": used + 1,
            "state": "active",
            "question_ids": [x.id for x in sampled],
            "option_orders": order,
            "saved_answers": {},
            "created_at": stamp,
            "duration_minutes": settings.duration_minutes,
            "deadline_at": stamp + timedelta(minutes=settings.duration_minutes),
        }
        # Lock the same release document as pause/resume. Retry sees a concurrent session.
        guard = await database.studio_exam_releases.update_one(
            {"_id": quiz.id, "paused": False}, {"$inc": {"starts": 1}}, session=s
        )
        check(guard.matched_count)
        await database.quiz_exam_sessions.insert_one(doc, session=s)
        return doc, used

    session, used = await atomic(database, begin)
    if datetime.now(timezone.utc) >= utc_date(session["deadline_at"]):
        await finish(database, quiz, user, session["_id"], {})
        raise HTTPException(410, "Time expired. Your saved answers have been submitted.")
    from routers.quiz import public_session_status, quiz_public_response

    out = quiz_public_response(quiz, False)
    bank = await database.quizzes.find_one({"_id": quiz.id})
    await check_bank(database, bank)
    by_id = {x["id"]: x for x in bank["questions"]}
    out["questions"] = [
        {
            **{k: by_id[qid][k] for k in ("id", "question", "question_type", "points")},
            "options": session["option_orders"][qid],
        }
        for qid in session["question_ids"]
    ]
    out.update(
        public_session_status(session), attempts_used=used, attempts_remaining=quiz.max_attempts - used
    )
    return out


async def record_pass(database, bank, doc, s):
    if not doc["passed"]:
        return
    target = {"course_id": bank["course_id"], "user_id": doc["user_id"], "access_granted": True}
    if bank["quiz_type"] == "final":
        update = {
            "$set": {"course_completed": True, "final_quiz_id": bank["_id"]},
            "$min": {"course_completed_at": datetime.now(timezone.utc)},
            "$max": {"final_quiz_score": doc["score"]},
        }
        # The LMS can initialize the date to null, which sorts below a BSON date.
        await database.enrollments.update_one(
            {**target, "course_completed_at": None},
            {"$set": {"course_completed_at": datetime.now(timezone.utc)}},
            session=s,
        )
    else:
        update = {"$addToSet": {"completed_quizzes": bank["_id"]}}
    await database.enrollments.update_one(target, update, session=s)


async def activate(doc):
    if doc["passed"] and doc.get("studio_kind") == "final" and doc.get("grading_status") == "graded":
        from services.alumni_service import activate_alumni

        try:
            await activate_alumni(user_id=doc["user_id"], course_id=doc["course_id"])
        except Exception:
            import logging

            logging.getLogger(__name__).exception(
                "Alumni activation failed after committed Studio result"
            )


def result(doc):
    return {
        k: doc.get(k)
        for k in (
            "quiz_id",
            "course_id",
            "grading_status",
            "feedback",
            "score",
            "passed",
            "timed_out",
            "submitted_at",
            "passing_score",
            "total_points",
            "earned_points",
            "attempts_remaining",
        )
    } | {"id": doc["_id"], "attempt_id": doc["_id"]}


async def finish(database, quiz, user, sid, answers):
    from routers.quiz import utc_date, is_answer_correct

    check(sid, "Start the assessment or update the quiz page before submitting.")

    async def submit(s):
        session = await database.quiz_exam_sessions.find_one(
            {"_id": sid, "user_id": user.id, "quiz_id": quiz.id}, session=s
        )
        check(session, "This exam session does not belong to this account.")
        bank = await database.quizzes.find_one(
            {"_id": quiz.id, "is_published": True, "studio_managed": True}, session=s
        )
        check(bank)
        record = await check_bank(database, bank, s)
        await grant(database, bank, user.id, s)
        previous = await database.quiz_attempts.find_one({"_id": sid}, session=s)
        if previous:
            return previous, False
        check(session["state"] == "active" and session["attempt_number"] <= quiz.max_attempts)
        stamp = datetime.now(timezone.utc)
        late = stamp >= utc_date(session["deadline_at"])
        values = dict(session["saved_answers"])
        if not late:
            values.update(answers)
        qmap = {x["id"]: x for x in bank["questions"]}
        check(set(values) <= set(session["question_ids"]) == set(qmap), "Unknown question.")
        for qid, answer in values.items():
            if len(answer) > 10000 or (
                qmap[qid]["options"] and answer and answer not in qmap[qid]["options"]
            ):
                raise HTTPException(400, "Invalid answer.")
        manual = any(x["question_type"] in MANUAL for x in qmap.values())
        total = sum(x["points"] for x in qmap.values())
        earned = sum(
            qmap[q.id]["points"]
            for q in quiz.questions
            if q.question_type not in MANUAL and is_answer_correct(q, values.get(q.id))
        )
        score = None if manual else round(100 * earned / total, 2)
        doc = {
            "_id": sid,
            "session_id": sid,
            "user_id": user.id,
            "course_id": quiz.course_id,
            "quiz_id": quiz.id,
            "lesson_id": quiz.lesson_id,
            "question_ids": session["question_ids"],
            "answers": values,
            "submitted_at": stamp,
            "timed_out": late,
            "studio_managed": True,
            "studio_owner_id": bank["studio_owner_id"],
            "studio_kind": record["kind"],
            "score": score,
            "passing_score": bank["passing_score"],
            "passed": not manual and score >= bank["passing_score"],
            "total_points": total,
            "earned_points": earned,
            "grading_status": "pending" if manual else "graded",
            "attempts_remaining": quiz.max_attempts - session["attempt_number"],
        }
        locked = await database.quiz_exam_sessions.update_one(
            {"_id": sid, "state": "active"},
            {
                "$set": {
                    "state": "submitted",
                    "submitted_at": stamp,
                    "saved_answers": values,
                    "timed_out": late,
                }
            },
            session=s,
        )
        check(locked.matched_count)
        await database.quiz_attempts.insert_one(doc, session=s)
        await record_pass(database, bank, doc, s)
        await audit(
            database, quiz.id, user.id, "submitted", s, attempt_id=sid, status=doc["grading_status"]
        )
        return doc, True

    doc, new = await atomic(database, submit)
    if new:
        await activate(doc)
    return result(doc)


async def student_view(database, bank, student, enrollment):
    rec = await check_bank(database, bank)
    if not enrollment.get("access_granted"):
        raise HTTPException(403, "Course access required.")
    q = {"user_id": student.id, "quiz_id": bank["_id"]}
    attempts = await database.quiz_attempts.find(q).sort("submitted_at", -1).to_list(10)
    active = await database.quiz_exam_sessions.find_one({**q, "state": "active"}, {"_id": 1})
    required = bank["studio_lesson_ids"]
    missing = len(set(required) - set(enrollment.get("completed_lessons", [])))
    return {
        "studio_managed": True,
        "kind": rec["kind"],
        "paused": rec["paused"],
        "duration_minutes": rec["plan"]["duration_minutes"],
        "missing_lessons": missing,
        "in_progress": bool(active),
        "attempts_remaining": max(0, bank["max_attempts"] - len(attempts)),
        "attempts": [result(a) for a in attempts],
    }


async def certificate_ok(database, bank, enrollment, attempt):
    if not bank or not bank.get("studio_managed"):
        return True
    if (
        not attempt
        or attempt.get("grading_status") != "graded"
        or not attempt.get("passed")
        or attempt.get("score", 0) < bank["passing_score"]
    ):
        return False
    await check_bank(database, bank)
    return bool(
        enrollment.get("access_granted")
        and enrollment.get("payment_status") in (None, "approved")
        and enrollment.get("is_completed")
        and set(bank["studio_lesson_ids"]).issubset(enrollment.get("completed_lessons", []))
    )
