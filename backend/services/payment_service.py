"""Paystack payment service for Orbal Digital Academy."""

import os
import hmac
import hashlib
import logging

from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

PAYSTACK_BASE_URL = "https://api.paystack.co"


# ======================================================
# CONFIGURATION
# ======================================================

def get_secret_key() -> str:
    return os.environ.get(
        "PAYSTACK_SECRET_KEY", ""
    ).strip()


def get_payment_mode() -> str:
    return os.environ.get(
        "PAYSTACK_MODE", "live"
    ).strip().lower()


def is_enabled() -> bool:
    return os.environ.get(
        "PAYSTACK_ENABLED", "false"
    ).strip().lower() == "true"


def is_configured() -> bool:

    secret_key = get_secret_key()
    mode = get_payment_mode()

    if not secret_key:
        return False

    if "PLACEHOLDER" in secret_key.upper():
        return False

    if mode not in ("test", "live"):
        return False

    return secret_key.startswith(f"sk_{mode}_")


def _headers() -> dict:

    return {
        "Authorization": f"Bearer {get_secret_key()}",
        "Content-Type": "application/json",
    }


# ======================================================
# CURRENCY CONVERSION
# ======================================================

def naira_to_kobo(amount_naira) -> int:

    amount = Decimal(str(amount_naira))

    return int(
        (amount * 100).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        )
    )


# ======================================================
# PAYSTACK API REQUEST
# ======================================================

async def _request(
    method: str,
    endpoint: str,
    payload: Optional[dict] = None,
) -> dict:

    if not is_configured():
        return {
            "status": False,
            "message": "Paystack is not configured correctly",
        }

    try:

        async with httpx.AsyncClient(
            timeout=30.0
        ) as client:

            response = await client.request(
                method=method,
                url=f"{PAYSTACK_BASE_URL}{endpoint}",
                headers=_headers(),
                json=payload,
            )

        result = response.json()

        if not isinstance(result, dict):
            raise ValueError("Invalid response format")

        if not response.is_success:

            logger.warning(
                "Paystack API returned HTTP %s",
                response.status_code,
            )

            return {
                "status": False,
                "message": "Paystack request unsuccessful",
            }

        return result

    except httpx.TimeoutException:

        logger.warning("Paystack request timed out")

        return {
            "status": False,
            "message": "Payment service timed out",
        }

    except httpx.RequestError:

        logger.exception("Paystack connection error")

        return {
            "status": False,
            "message": "Unable to connect to Paystack",
        }

    except ValueError:

        logger.exception("Invalid Paystack response")

        return {
            "status": False,
            "message": "Invalid payment service response",
        }


# ======================================================
# INITIALIZE TRANSACTION
# ======================================================

async def initialize_transaction(
    email: str,
    amount_naira: float,
    reference: str,
    callback_url: str,
    metadata: Optional[dict] = None,
) -> dict:

    if not is_enabled():

        return {
            "status": False,
            "message": "Online payment is currently disabled",
        }

    amount_kobo = naira_to_kobo(amount_naira)

    if amount_kobo <= 0:

        return {
            "status": False,
            "message": "Invalid payment amount",
        }

    payload = {
        "email": email,
        "amount": amount_kobo,
        "currency": "NGN",
        "reference": reference,
        "callback_url": callback_url,
    }

    if metadata:
        payload["metadata"] = metadata

    return await _request(
        method="POST",
        endpoint="/transaction/initialize",
        payload=payload,
    )


# ======================================================
# VERIFY TRANSACTION
# ======================================================

async def verify_transaction(
    reference: str,
) -> dict:

    safe_reference = quote(reference, safe="")

    return await _request(
        method="GET",
        endpoint=f"/transaction/verify/{safe_reference}",
    )


# ======================================================
# LEGACY WEBHOOK SIGNATURE VERIFICATION
# ======================================================

def verify_webhook_signature(
    raw_body: bytes,
    signature: str,
) -> bool:

    secret_key = get_secret_key()

    if not secret_key or not signature:
        return False

    computed_signature = hmac.new(
        secret_key.encode("utf-8"),
        raw_body,
        hashlib.sha512,
    ).hexdigest()

    return hmac.compare_digest(
        computed_signature,
        signature,
    )
