from typing import Optional, Literal
from pydantic import BaseModel, EmailStr
from .base import BaseDocument


# ======================================================
# PAYMENT STATUS AND METHODS
# ======================================================

PaymentStatus = Literal[
    "pending",
    "success",
    "failed",
    "abandoned",
    "rejected",
]

PaymentMethod = Literal[
    "paystack",
    "bank_transfer",
]


# ======================================================
# PAYMENT MODEL
# ======================================================

class Payment(BaseDocument):

    user_id: str
    course_id: str

    amount: float
    currency: str = "NGN"

    email: EmailStr

    payment_method: PaymentMethod = "paystack"

    status: PaymentStatus = "pending"

    offer_id: Optional[str] = None

    # Transaction reference
    reference: Optional[str] = None

    # Paystack transaction information
    paystack_transaction_id: Optional[int] = None

    payment_channel: Optional[str] = None

    payment_environment: Optional[
        Literal["test", "live"]
    ] = None

    paid_at: Optional[str] = None
    verified_at: Optional[str] = None

    # Additional Paystack information
    paystack_response: Optional[dict] = None

    # Manual bank transfer evidence
    payment_proof_url: Optional[str] = None

    # Manual review information
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[str] = None
    remarks: Optional[str] = None


# ======================================================
# INITIALIZE PAYMENT
# ======================================================

class PaymentInitRequest(BaseModel):

    course_id: str

    # Retained for compatibility with existing frontend.
    # The backend will use its configured callback URL.
    callback_url: Optional[str] = None


class PaymentInitResponse(BaseModel):

    authorization_url: str
    reference: str
    access_code: Optional[str] = None


# ======================================================
# MANUAL BANK PAYMENT
# ======================================================

class PaymentSubmitRequest(BaseModel):

    course_id: str
    payment_proof_url: str


class PaymentReviewRequest(BaseModel):

    remarks: Optional[str] = None


# ======================================================
# CONTACT MODEL
# ======================================================

class Contact(BaseDocument):

    name: str
    email: EmailStr

    subject: Optional[str] = None

    message: str

    is_read: bool = False


class ContactCreate(BaseModel):

    name: str
    email: EmailStr

    subject: Optional[str] = None

    message: str
