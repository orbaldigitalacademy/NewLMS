# Payments router using Paystack.
import os
import uuid
import logging
from fastapi import APIRouter, Depends, HTTPException, Request, status
from datetime import datetime, timezone
from auth import require_roles
from models import UserRole

from auth import get_current_user
from database import db
from models.course import Course
from models.payment import Payment, PaymentInitRequest, PaymentInitResponse, PaymentSubmitRequest, PaymentReviewRequest
from models.user import User
from datetime import datetime, timezone
from services.payment_service import (
    initialize_transaction,
    is_configured,
    is_enabled,
    get_payment_mode,
    naira_to_kobo,
    verify_transaction,
    verify_webhook_signature,
)
from routers.enrollments import _create_enrollment

router = APIRouter(prefix="/payments", tags=["payments"])
logger = logging.getLogger(__name__)

@router.get("/config")
async def payment_config():

    enabled = is_enabled()

    return {
        "provider": "paystack",
        "enabled": enabled,
        "configured": enabled and is_configured(),
        "mode": get_payment_mode(),
        "public_key": (
            os.environ.get("PAYSTACK_PUBLIC_KEY", "")
            if enabled
            else ""
        ),
    }


@router.post(
    "/initialize",
    response_model=PaymentInitResponse,
)
async def initialize_payment(
    data: PaymentInitRequest,
    user: User = Depends(get_current_user),
):

    # Check whether online payments are enabled

    if not is_enabled() or not is_configured():

        raise HTTPException(
            status_code=503,
            detail="Online payment is currently unavailable",
        )

    callback_url = os.environ.get(
        "PAYSTACK_CALLBACK_URL", ""
    ).strip()

    if not callback_url:

        raise HTTPException(
            status_code=503,
            detail="Payment callback is not configured",
        )

    # Retrieve course

    course_doc = await db.courses.find_one(
        {"_id": data.course_id}
    )

    if not course_doc:

        raise HTTPException(
            status_code=404,
            detail="Course not found",
        )

    course = Course.from_mongo(course_doc)

    if course.price <= 0:

        raise HTTPException(
            status_code=400,
            detail="This course is free",
        )

    # Check whether student already has access

    existing = await db.enrollments.find_one(
        {
            "user_id": user.id,
            "course_id": course.id,
            "access_granted": True,
        }
    )

    if existing:

        raise HTTPException(
            status_code=400,
            detail="You already have access to this course",
        )

    # Generate unique reference

    reference = f"ODA-PST-{uuid.uuid4().hex}"

    # Create payment record

    payment = Payment(
        user_id=user.id,
        course_id=course.id,
        amount=course.price,
        currency="NGN",
        reference=reference,
        email=user.email,
        payment_method="paystack",
        payment_environment=get_payment_mode(),
        status="pending",
    )

    await db.payments.insert_one(
        payment.to_mongo()
    )

    # Initialize Paystack transaction

    paystack_res = await initialize_transaction(
        email=user.email,
        amount_naira=course.price,
        reference=reference,
        callback_url=callback_url,
        metadata={
            "course_id": course.id,
            "user_id": user.id,
        },
    )

    if not paystack_res.get("status"):

        # An API timeout does not prove that
        # initialization failed at Paystack.

        await db.payments.update_one(
            {"reference": reference},
            {
                "$set": {
                    "remarks": (
                        "Transaction initialization "
                        "not confirmed"
                    )
                }
            },
        )

        raise HTTPException(
            status_code=503,
            detail=paystack_res.get(
                "message",
                "Unable to initialize payment",
            ),
        )

    paystack_data = paystack_res.get("data") or {}

    if (
        not paystack_data.get("authorization_url")
        or paystack_data.get("reference") != reference
    ):

        raise HTTPException(
            status_code=502,
            detail="Invalid Paystack initialization response",
        )

    return PaymentInitResponse(
        authorization_url=paystack_data["authorization_url"],
        reference=reference,
        access_code=paystack_data.get("access_code"),
    )
    
@router.post("/submit")
async def submit_bank_payment(
    data: PaymentSubmitRequest,
    user: User = Depends(get_current_user),
):
    """
    Submit a bank transfer payment for manual review.
    """

    # Check that the course exists
    course_doc = await db.courses.find_one({"_id": data.course_id})

    if not course_doc:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Course not found",
        )

    course = Course.from_mongo(course_doc)

    # Prevent duplicate enrolment
    existing_enrollment = await db.enrollments.find_one(
        {
            "user_id": user.id,
            "course_id": course.id,
            "access_granted": True,
        }
    )

    if existing_enrollment:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Already enrolled in this course",
        )

    # Prevent duplicate pending payment
    existing_payment = await db.payments.find_one(
        {
            "user_id": user.id,
            "course_id": course.id,
            "payment_method": "bank_transfer",
            "status": "pending",
        }
    )

    if existing_payment:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "A payment for this course is already awaiting review.",
        )

    reference = f"PAY-{uuid.uuid4().hex[:12].upper()}"
    payment = Payment(
        user_id=user.id,
        course_id=course.id,
        amount=course.price,
        email=user.email,
        payment_method="bank_transfer",
        payment_proof_url=data.payment_proof_url,
        reference=reference,
        status="pending",
    )
    await db.payments.insert_one(payment.to_mongo())

    return {
        "success": True,
        "message": (
            "Your payment proof has been submitted successfully. "
            "An administrator will review it shortly."
        ),
        "payment_id": payment.id,
    }

async def _finalize_payment(reference: str) -> dict:

    # Retrieve original payment record

    payment_doc = await db.payments.find_one(
        {
            "reference": reference,
            "payment_method": "paystack",
        }
    )

    if not payment_doc:

        return {
            "status": "failed",
            "message": "Unknown payment reference",
        }

    payment = Payment.from_mongo(payment_doc)

    mode = get_payment_mode()

    # Verify payment environment

    if payment.payment_environment not in (None, mode):

        raise HTTPException(
            status_code=400,
            detail="Payment environment mismatch",
        )

    # Prevent test payments on a live deployment

    if mode == "test" and os.environ.get(
        "PAYSTACK_ALLOW_TEST_FULFILLMENT", "false"
    ).lower() != "true":

        raise HTTPException(
            status_code=403,
            detail="Test payment fulfillment is disabled",
        )

    # Check whether payment has already been processed

    if payment.status == "success":

        existing = await db.enrollments.find_one(
            {
                "user_id": payment.user_id,
                "course_id": payment.course_id,
                "access_granted": True,
            }
        )

        if existing:

            return {
                "status": "success",
                "already": True,
                "course_id": payment.course_id,
            }

    # Verify directly with Paystack

    result = await verify_transaction(reference)

    if not result.get("status"):

        raise HTTPException(
            status_code=503,
            detail="Unable to confirm payment currently",
        )

    transaction = result.get("data") or {}

    transaction_status = transaction.get("status")

    # Payment has not been completed

    if transaction_status != "success":

        return {
            "status": (
                transaction_status
                if transaction_status in (
                    "failed", "abandoned"
                )
                else "pending"
            ),
            "message": "Payment not yet confirmed",
        }

    # Validate transaction reference

    if transaction.get("reference") != reference:

        raise HTTPException(
            status_code=400,
            detail="Transaction reference mismatch",
        )

    # Validate amount

    expected_amount = naira_to_kobo(payment.amount)

    if transaction.get("amount") != expected_amount:

        logger.error(
            "Amount mismatch for payment %s",
            reference,
        )

        raise HTTPException(
            status_code=400,
            detail="Payment amount mismatch",
        )

    # Validate currency

    if transaction.get("currency") != payment.currency:

        raise HTTPException(
            status_code=400,
            detail="Payment currency mismatch",
        )

    # Validate Paystack transaction environment

    if transaction.get("domain") != mode:

        raise HTTPException(
            status_code=400,
            detail="Invalid transaction environment",
        )

    # Validate customer email

    customer = transaction.get("customer") or {}

    customer_email = str(
        customer.get("email") or ""
    ).strip().lower()

    if customer_email != str(payment.email).lower():

        raise HTTPException(
            status_code=400,
            detail="Payment customer mismatch",
        )

    # Retrieve student and course

    course_doc = await db.courses.find_one(
        {"_id": payment.course_id}
    )

    user_doc = await db.users.find_one(
        {"_id": payment.user_id}
    )

    if not course_doc or not user_doc:

        raise HTTPException(
            status_code=503,
            detail="Payment confirmed but enrollment unavailable",
        )

    # Activate course access

    await _create_enrollment(
        User.from_mongo(user_doc),
        Course.from_mongo(course_doc),
    )

    # Confirm enrollment activation

    enrollment = await db.enrollments.find_one(
        {
            "user_id": payment.user_id,
            "course_id": payment.course_id,
            "access_granted": True,
        }
    )

    if not enrollment:

        raise HTTPException(
            status_code=503,
            detail="Enrollment activation incomplete",
        )

    # Record successful payment

    await db.payments.update_one(
        {"reference": reference},
        {
            "$set": {
                "status": "success",
                "payment_method": "paystack",
                "payment_environment": mode,
                "paystack_transaction_id": transaction.get("id"),
                "payment_channel": transaction.get("channel"),
                "paid_at": transaction.get("paid_at"),
                "verified_at": datetime.now(
                    timezone.utc
                ).isoformat(),
            }
        },
    )

    return {
        "status": "success",
        "course_id": payment.course_id,
        "message": (
            "Payment confirmed. Course access granted."
        ),
    }

@router.get("/verify/{reference}")
async def verify_payment(
    reference: str,
    user: User = Depends(get_current_user),
):

    payment = await db.payments.find_one(
        {
            "reference": reference,
            "user_id": user.id,
            "payment_method": "paystack",
        }
    )

    if not payment:

        raise HTTPException(
            status_code=404,
            detail="Payment not found",
        )

    return await _finalize_payment(reference)
    
@router.get("/pending")
async def get_pending_payments(
    current_user: User = Depends(
        require_roles(UserRole.ADMIN)
    ),
):
    """
    List all pending bank transfer payments.
    """

    payments = []

    cursor = db.payments.find(
        {
            "payment_method": "bank_transfer",
            "status": "pending",
        }
    )

    async for payment in cursor:
        student = await db.users.find_one({"_id": payment["user_id"]})
        course = await db.courses.find_one({"_id": payment["course_id"]})

        payments.append(
            {
                "id": payment["_id"],
                "student_name": student.get("full_name") if student else "",
                "student_email": student.get("email") if student else "",
                "course_title": course.get("title") if course else "",
                "amount": payment["amount"],
                "payment_proof_url": payment.get("payment_proof_url"),
                "submitted_at": payment.get("created_at"),
            }
        )

    return payments


@router.get("/me")
async def my_payments(
    current_user: User = Depends(get_current_user),
):

    payments = []

    cursor = db.payments.find(
        {
            "user_id": current_user.id
        }
    ).sort("created_at", -1)

    async for payment in cursor:

        course = await db.courses.find_one(
            {"_id": payment["course_id"]}
        )

        payments.append(
            {
                "id": payment["_id"],

                "course_id": payment["course_id"],

                "course_title": (
                    course["title"] if course else ""
                ),

                "amount": payment["amount"],

                "currency": payment.get(
                    "currency", "NGN"
                ),

                "status": payment["status"],

                "payment_method": payment.get(
                    "payment_method"
                ),

                "reference": payment.get(
                    "reference"
                ),

                "payment_channel": payment.get(
                    "payment_channel"
                ),

                "payment_proof_url": payment.get(
                    "payment_proof_url"
                ),

                "submitted_at": payment.get(
                    "created_at"
                ),

                "paid_at": payment.get(
                    "paid_at"
                ),

                "remarks": payment.get(
                    "remarks"
                ),
            }
        )

    return payments

@router.post("/webhook")
async def paystack_webhook(request: Request):

    signature = request.headers.get(
        "x-paystack-signature", ""
    )

    body = await request.body()

    # Authenticate webhook

    if not verify_webhook_signature(
        body,
        signature,
    ):

        raise HTTPException(
            status_code=401,
            detail="Invalid webhook signature",
        )

    event = await request.json()

    event_type = event.get("event")

    if event_type == "charge.success":

        transaction = event.get("data") or {}

        reference = transaction.get("reference")

        if not reference:

            raise HTTPException(
                status_code=400,
                detail="Missing transaction reference",
            )

        # Check whether transaction belongs to the LMS

        payment = await db.payments.find_one(
            {
                "reference": reference,
                "payment_method": "paystack",
            }
        )

        if not payment:

            return {"status": "ignored"}

        result = await _finalize_payment(reference)

        if result.get("status") != "success":

            raise HTTPException(
                status_code=503,
                detail="Payment processing incomplete",
            )

    return {"status": "ok"}
    
async def create_payment_indexes():

    # Unique Paystack or manual transaction reference

    await db.payments.create_index(
        [("reference", 1)],
        unique=True,
        partialFilterExpression={
            "reference": {
                "$type": "string"
            }
        },
        name="unique_payment_reference",
    )

    # Efficient student payment history queries

    await db.payments.create_index(
        [
            ("user_id", 1),
            ("course_id", 1),
        ],
        name="payment_user_course",
    )

    # Efficient admin payment queries

    await db.payments.create_index(
        [
            ("payment_method", 1),
            ("status", 1),
        ],
        name="payment_method_status",
    )

    # Prevent duplicate enrollment

    await db.enrollments.create_index(
        [
            ("user_id", 1),
            ("course_id", 1),
        ],
        unique=True,
        name="unique_student_course_enrollment",
    )

    logger.info(
        "Payment and enrollment indexes initialized"
    )
