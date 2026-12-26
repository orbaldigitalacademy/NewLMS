"""Admin router - dashboard stats, user/payment/contact management.

Implements every `/admin/*` endpoint referenced in the frontend `api.js`.
"""
from datetime import datetime, timezone
from importlib.util import find_spec
import logging
import os
import traceback
from uuid import uuid4

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pymongo.errors import ConnectionFailure, DuplicateKeyError, ExecutionTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException
from typing import List, Literal, Optional
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
import re

from auth import require_admin
from database import db
from models.course import Course
from models.enrollment import AdminEnrollRequest
from models.enrollment import Enrollment
from models.payment import Payment, PaymentReviewRequest
from models.testimonial import Testimonial
from models.user import (AdminCreateUser, User, UserPublic, UserRole,)
from routers.enrollments import _create_enrollment
from services import account_activation as activation
from pydantic import BaseModel


router = APIRouter(prefix="/admin", tags=["admin"])


def _hidden_for_enrollment(course: dict) -> bool:
    """Keep the Studio visibility rule even on a standalone LMS sharing course data."""
    if find_spec("services.ai_catalogue") is not None:
        from services.ai_catalogue import studio_hidden

        return studio_hidden(course)
    return bool(course.get("studio_managed") and course.get("is_published") is not True)



class EnrollmentDateUpdate(BaseModel):
    enrollment_date: str

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_public(user: User) -> UserPublic:
    role = user.role.value if isinstance(user.role, UserRole) else user.role
    return UserPublic(
        id=user.id,
        email=user.email,
        name=user.name,
        role=role,
        avatar_url=user.avatar_url,
        bio=user.bio,
        blocked=user.blocked,
        is_verified=user.is_verified,
        verified_at=user.verified_at,
        created_at=user.created_at,
    )


# =====================================================================
# STATS
# =====================================================================
@router.get("/stats")
async def stats(_: User = Depends(require_admin)):
    users_count = await db.users.count_documents({})
    students = await db.users.count_documents({"role": UserRole.STUDENT.value})
    courses = await db.courses.count_documents({})
    published_courses = await db.courses.count_documents({"is_published": True})
    enrollments = await db.enrollments.count_documents({})
    completed = await db.enrollments.count_documents({"is_completed": True})
    payments_success = await db.payments.count_documents({"status": "success"})
    contacts_unread = await db.contacts.count_documents({"is_read": False})

    revenue = 0.0
    async for r in db.payments.aggregate(
        [
            {"$match": {"status": "success"}},
            {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
        ]
    ):
        revenue = r.get("total", 0) or 0

    return {
        "users": users_count,
        "students": students,
        "courses": courses,
        "published_courses": published_courses,
        "enrollments": enrollments,
        "completed_enrollments": completed,
        "successful_payments": payments_success,
        "revenue": revenue,
        "currency": "NGN",
        "contacts_unread": contacts_unread,
    }


# =====================================================================
# USERS
# =====================================================================
@router.get("/users", response_model=List[UserPublic])
async def list_users(_: User = Depends(require_admin)):
    docs = await db.users.find().sort("created_at", -1).to_list(1000)
    return [_to_public(User.from_mongo(d)) for d in docs]


@router.get("/students", response_model=List[UserPublic])
async def list_students(_: User = Depends(require_admin)):
    docs = await db.users.find({"role": UserRole.STUDENT.value}).sort("created_at", -1).to_list(1000)
    return [_to_public(User.from_mongo(d)) for d in docs]


class _AccountCreationRoute(APIRoute):
    """Keep unexpected create failures inside the existing origin and auth policy."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def protected_create(request):
            try:
                # Includes dependency resolution, the endpoint and response validation.
                return await handle(request)
            except (StarletteHTTPException, RequestValidationError):
                # Preserve FastAPI's normal authentication and validation responses.
                raise
            except Exception as exc:
                reference = uuid4().hex[:16]
                if isinstance(exc, DuplicateKeyError):
                    code = 409
                    detail = "An account field conflicts with an existing record."
                elif isinstance(exc, (ConnectionFailure, ExecutionTimeout, TimeoutError)):
                    code = 503
                    detail = "The account service did not confirm the request in time."
                else:
                    code = 500
                    detail = "The server could not confirm account creation."

                # Keep inputs, raw exception text, tokens and connection strings out of logs.
                frames = [
                    f"{os.path.basename(frame.f_code.co_filename)}:{line}:{frame.f_code.co_name}"
                    for frame, line in traceback.walk_tb(exc.__traceback__)
                ]
                db_code = getattr(exc, "code", None)
                logging.getLogger(__name__).error(
                    "admin_create_user ref=%s status=%d error=%s code=%s frames=%s",
                    reference, code, type(exc).__name__,
                    db_code if isinstance(db_code, int) else "-",
                    " > ".join(frames[-10:]),
                )
                # The insert may have committed. Return one response without retrying the write.
                return JSONResponse(
                    status_code=code,
                    headers={"Cache-Control": "no-store"},
                    content={
                        "detail": detail + " Check the account list before trying again.",
                        "reference": reference,
                    },
                )

        return protected_create


async def create_user(
    payload: AdminCreateUser, background: BackgroundTasks, current: User = Depends(require_admin)
):
    user = await activation.create(db, background, payload, payload.role, actor_id=current.id)
    return _to_public(user)


# Limit special handling to this one route, including when mounted under /api.
router.add_api_route(
    "/users",
    create_user,
    methods=["POST"],
    response_model=UserPublic,
    status_code=status.HTTP_201_CREATED,
    route_class_override=_AccountCreationRoute,
)


@router.post("/users/{user_id}/resend-verification", status_code=202)
async def resend_user_verification(
    user_id: str, background: BackgroundTasks, current: User = Depends(require_admin)
):
    result = await activation.rotate(db, {"_id": user_id}, current.id)
    if not result:
        raise HTTPException(
            409, "Only an unblocked account awaiting verification can receive another link."
        )
    background.add_task(activation.deliver, db, *result, None)
    return {
        "message": "Verification email queued. Only the newest link will work.",
        "retry_after": activation.COOLDOWN_SECONDS,
    }


@router.get("/verification")
async def verification_status(
    response: Response,
    state: Literal["pending", "verified", "all"] = "all",
    q: str = Query("", max_length=120),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    _: User = Depends(require_admin),
):
    response.headers["Cache-Control"] = "private, no-store"
    match = {}
    if state != "all":
        match["is_verified"] = True if state == "verified" else {"$ne": True}
    if q.strip():
        match["$or"] = [
            {k: {"$regex": re.escape(q.strip()), "$options": "i"}} for k in ("name", "email")
        ]
    # Explicit allowlist. Never include hashes, reset material or links in a roster.
    fields = {
        k: 1
        for k in (
            "name",
            "role",
            "email",
            "is_verified",
            "blocked",
            "verified_at",
            "verification_sent_at",
            "verification_delivery",
            "verification_token_expires_at",
        )
    }
    docs = (
        await db.users.find(match, fields)
        .sort([("created_at", -1), ("_id", 1)])
        .skip(skip)
        .limit(limit)
        .to_list(limit)
    )
    rows = []
    for doc in docs:
        expiry = activation.utc(doc.get("verification_token_expires_at"))
        rows.append(
            {
                "id": str(doc["_id"]),
                "name": doc.get("name", ""),
                "email": doc.get("email", ""),
                "role": doc.get("role", "student"),
                "is_verified": doc.get("is_verified") is True,
                "blocked": bool(doc.get("blocked")),
                "verified_at": activation.utc(doc.get("verified_at")),
                "last_requested_at": activation.utc(doc.get("verification_sent_at")),
                "delivery": doc.get("verification_delivery") or "unknown",
                "expired": bool(expiry and expiry <= activation.now()),
                "retry_after": activation.retry_after(doc),
            }
        )
    return {
        "items": rows,
        "total": await db.users.count_documents(match),
        "pending": await db.users.count_documents({"is_verified": {"$ne": True}}),
        "verified": await db.users.count_documents({"is_verified": True}),
    }


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, current: User = Depends(require_admin)):
    if user_id == current.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Cannot delete yourself")
    res = await db.users.delete_one({"_id": user_id})
    if not res.deleted_count:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    # Clean up related documents
    await db.enrollments.delete_many({"user_id": user_id})
    return {"success": True, "message": "User deleted"}


async def _set_blocked(user_id: str, blocked: bool, current: User) -> UserPublic:
    if user_id == current.id and blocked:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Cannot block yourself")

    res = await db.users.update_one(
        {"_id": user_id},
        {"$set": {"blocked": blocked, "updated_at": _now_iso()}},
    )
    if not res.matched_count:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    doc = await db.users.find_one({"_id": user_id})
    return _to_public(User.from_mongo(doc))


@router.put("/users/{user_id}/block", response_model=UserPublic)
async def block_user(user_id: str, current: User = Depends(require_admin)):
    return await _set_blocked(user_id, True, current)


@router.put("/users/{user_id}/unblock", response_model=UserPublic)
async def unblock_user(user_id: str, current: User = Depends(require_admin)):
    return await _set_blocked(user_id, False, current)


@router.patch("/users/{user_id}/role")
async def update_user_role(
    user_id: str, role: UserRole, _: User = Depends(require_admin)
):
    res = await db.users.update_one(
        {"_id": user_id},
        {"$set": {"role": role.value, "updated_at": _now_iso()}},
    )
    if not res.matched_count:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return {"success": True}


# =====================================================================
# ENROLL (manual admin enrollment)
# =====================================================================
@router.post("/enroll")
async def admin_enroll(payload: AdminEnrollRequest, _: User = Depends(require_admin)):
    user_doc = await db.users.find_one({"_id": payload.user_id})
    course_doc = await db.courses.find_one({"_id": payload.course_id})
    if not user_doc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if not course_doc or _hidden_for_enrollment(course_doc):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Course not found")

    enrollment = await _create_enrollment(
        User.from_mongo(user_doc), Course.from_mongo(course_doc)
    )
    return {"success": True, "enrollment_id": enrollment.id}

# ============================================================
# ADMIN: GET STUDENT COURSE ENROLLMENTS
# ============================================================

@router.get("/students/{student_id}/enrollments")
async def get_student_enrollments(
    student_id: str,
    _: User = Depends(require_admin),
):
    student = await db.users.find_one({"_id": student_id})

    if not student:
        raise HTTPException(
            status_code=404,
            detail="Student not found"
        )

    enrollments = await db.enrollments.find({
        "user_id": student_id
    }).to_list(length=500)

    results = []

    for enrollment in enrollments:
        date_value = (
            enrollment.get("enrollment_date")
            or enrollment.get("created_at")
        )

        results.append({
            "id": str(enrollment["_id"]),
            "course_id": enrollment.get("course_id"),
            "course_title": enrollment.get("course_title"),
            "enrollment_date": (
                date_value.isoformat()
                if isinstance(date_value, datetime)
                else date_value
            ),
            "payment_status": enrollment.get("payment_status"),
            "is_completed": enrollment.get("is_completed", False),
        })

    return results

# ============================================================
# ADMIN: UPDATE STUDENT ENROLLMENT DATE
# ============================================================

@router.put("/enrollments/{enrollment_id}/date")
async def update_enrollment_date(
    enrollment_id: str,
    payload: EnrollmentDateUpdate,
    current: User = Depends(require_admin),
):
    # Validate the submitted date
    try:
        selected_date = datetime.strptime(
            payload.enrollment_date,
            "%Y-%m-%d"
        ).replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid date. Use YYYY-MM-DD."
        )

    if selected_date.date() > datetime.now(timezone.utc).date():
        raise HTTPException(
            status_code=400,
            detail="Enrollment date cannot be in the future."
        )

    # Find enrollment
    enrollment = await db.enrollments.find_one({
        "_id": enrollment_id
    })

    if not enrollment:
        raise HTTPException(
            status_code=404,
            detail="Enrollment not found."
        )

    # Preserve the previous date for auditing
    previous_date = (
        enrollment.get("enrollment_date")
        or enrollment.get("created_at")
    )

    # Update only the enrollment date
    await db.enrollments.update_one(
        {"_id": enrollment_id},
        {
            "$set": {
                "enrollment_date": selected_date,
                "enrollment_date_updated_at": datetime.now(timezone.utc),
                "enrollment_date_updated_by": current.id,
            }
        }
    )

    # Keep an audit record
    await db.enrollment_date_audit.insert_one({
        "enrollment_id": enrollment_id,
        "student_id": enrollment["user_id"],
        "course_id": enrollment["course_id"],
        "previous_date": previous_date,
        "new_date": selected_date,
        "updated_by": current.id,
        "updated_at": datetime.now(timezone.utc),
    })

    return {
        "success": True,
        "message": "Enrollment date updated successfully.",
        "enrollment_id": enrollment_id,
        "enrollment_date": selected_date.isoformat(),
    }

# =====================================================================
# PAYMENTS
# =====================================================================
@router.get("/payments", response_model=List[Payment])
async def list_payments(
    status_filter: Optional[str] = Query(None, alias="status"),
    _: User = Depends(require_admin),
):
    query = {"status": status_filter} if status_filter else {}
    docs = await db.payments.find(query).sort("created_at", -1).to_list(1000)
    return [Payment.from_mongo(d) for d in docs]


@router.put("/payments/{payment_id}/approve")
async def approve_payment(
    payment_id: str,
    review: PaymentReviewRequest,
    current: User = Depends(require_admin),
):
    payment_doc = await db.payments.find_one({"_id": payment_id})
    if not payment_doc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")

    payment = Payment.from_mongo(payment_doc)
    if payment.offer_id:
        raise HTTPException(409, "Offer-linked Paystack payments must be reconciled through Paystack verification.")
    if payment.status != "pending":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Payment has already been processed."
        )

    user_doc = await db.users.find_one({"_id": payment.user_id})
    course_doc = await db.courses.find_one({"_id": payment.course_id})
    if not user_doc or not course_doc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User or course not found.")

    await db.payments.update_one(
        {"_id": payment.id},
        {
            "$set": {
                "status": "success",
                "reviewed_by": current.id,
                "reviewed_at": _now_iso(),
                "remarks": review.remarks,
                "updated_at": _now_iso(),
            }
        },
    )

    await _create_enrollment(
        User.from_mongo(user_doc), Course.from_mongo(course_doc)
    )

    return {"success": True, "message": "Payment approved successfully."}


@router.put("/payments/{payment_id}/reject")
async def reject_payment(
    payment_id: str,
    review: PaymentReviewRequest,
    current: User = Depends(require_admin),
):
    payment_doc = await db.payments.find_one({"_id": payment_id})
    if not payment_doc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")

    payment = Payment.from_mongo(payment_doc)
    if payment.offer_id:
        raise HTTPException(409, "Offer-linked Paystack payments must be reconciled through Paystack verification.")
    if payment.status != "pending":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Payment has already been processed."
        )

    await db.payments.update_one(
        {"_id": payment.id},
        {
            "$set": {
                "status": "rejected",
                "reviewed_by": current.id,
                "reviewed_at": _now_iso(),
                "remarks": review.remarks,
                "updated_at": _now_iso(),
            }
        },
    )

    return {"success": True, "message": "Payment rejected."}


# =====================================================================
# CONTACTS
# =====================================================================
@router.get("/contacts")
async def list_contacts(_: User = Depends(require_admin)):
    docs = await db.contacts.find().sort("created_at", -1).to_list(1000)
    # Return raw dicts (with id mapped from _id) so any legacy fields survive.
    result = []
    for d in docs:
        item = dict(d)
        item["id"] = item.pop("_id", None)
        result.append(item)
    return result


@router.put("/contacts/{contact_id}/read")
async def mark_contact_read(contact_id: str, _: User = Depends(require_admin)):
    res = await db.contacts.update_one(
        {"_id": contact_id},
        {"$set": {"is_read": True, "updated_at": _now_iso()}},
    )
    if not res.matched_count:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Contact not found")
    return {"success": True}


# =====================================================================
# TESTIMONIALS
# =====================================================================
@router.get("/testimonials", response_model=List[Testimonial])
async def get_admin_testimonials(_: User = Depends(require_admin)):
    docs = await db.testimonials.find().sort("created_at", -1).to_list(1000)
    return [Testimonial.from_mongo(d) for d in docs]
