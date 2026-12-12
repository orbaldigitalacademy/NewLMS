"""Phase 3: authoritative, email-bound offers. No payments or course access."""
import os
import hmac
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from uuid import UUID, uuid4
import re
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, EmailStr, Field
from pymongo.errors import DuplicateKeyError
from pymongo import ReturnDocument
from auth import get_current_user
from database import db
from models.user import User

router = APIRouter(prefix='/enrollment-offers', tags=['enrollment-offers'])

def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')

def plus(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec='microseconds')

def money(value):
    return Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

def require_service(x_oda_integration_key: str = Header(default='')):
    key = os.getenv('ODA_INTEGRATION_KEY', '')
    if len(key) < 32:
        raise HTTPException(503, 'Offer integration is not configured')
    if not hmac.compare_digest(key.encode(), x_oda_integration_key.encode()):
        raise HTTPException(403, 'Integration access denied')

class OfferCreate(BaseModel):
    request_id: UUID
    lead_id: str = Field(min_length=1, max_length=150)
    student_name: str = Field(min_length=1, max_length=200)
    email: EmailStr
    course_id: str = Field(min_length=1, max_length=150)
    discount_percent: int = Field(ge=0, le=100)
    expected_price: Decimal = Field(ge=0, max_digits=15, decimal_places=2, allow_inf_nan=False)
    expected_currency: str = Field(pattern=r'^[A-Z]{3}$')
    valid_days: int = Field(ge=1, le=30)
    actor_id: str = Field(min_length=1, max_length=150)

class AuditActor(BaseModel):
    actor_id: str = Field(min_length=1, max_length=150)

class DeliveryFinish(AuditActor):
    claim_id: UUID
    status: str = Field(pattern='^(sent|failed|unknown)$')

class Revoke(AuditActor):
    reason: str = Field(min_length=3, max_length=500)

async def get_offer(offer_id: UUID):
    doc = await db.enrollment_offers.find_one({'_id': str(offer_id)})
    if not doc:
        raise HTTPException(404, 'Offer not found')
    return doc

def view(doc, student=False):
    status = doc['status']
    if status in ('pending', 'accepted') and doc['expires_at'] <= now():
        status = 'expired'
    fields = ('course_id','course_title','original_price','discount_percent','final_price','currency','expires_at','accepted_at','created_at')
    result = {k: doc.get(k) for k in fields}
    result.update(offer_id=doc['_id'], status=status)
    result.update({k: doc.get(k) for k in ("payment_reference", "paid_at", "payment_environment", "enrollment_id")})
    if not student:
        result.update({k: doc.get(k) for k in ('lead_id','student_name','email','delivery_status','last_email_at','created_by','revoked_at','revoke_reason')})
        if result['delivery_status'] == 'sending' and doc.get('next_email_at', '') <= now():
            result['delivery_status'] = 'unknown'
    return result

@router.post('/internal', dependencies=[Depends(require_service)])
async def create_offer(data: OfferCreate):
    oid = str(data.request_id)
    fingerprint = data.model_dump(mode='json', exclude={'request_id'})
    fingerprint['email'] = str(data.email).lower()
    existing = await db.enrollment_offers.find_one({'_id': oid})
    if existing:
        if existing.get('request_data') != fingerprint:
            raise HTTPException(409, 'Request ID already used with different offer details')
        return view(existing)
    course = await db.courses.find_one({'_id': data.course_id, 'is_published': True})
    if not course:
        raise HTTPException(409, 'Course is no longer published')
    try:
        raw_price = Decimal(str(course['price']))
        price = money(raw_price)
        if not raw_price.is_finite() or raw_price != price or price < 0 or price > Decimal('1000000000000'):
            raise ValueError('Invalid course price')
    except (KeyError, ValueError, InvalidOperation):
        raise HTTPException(409, 'Course price is invalid; correct the LMS catalogue first')
    currency = str(course.get('currency', 'NGN')).upper()
    if not re.fullmatch(r'[A-Z]{3}', currency) or currency != data.expected_currency or price != data.expected_price:
        raise HTTPException(409, 'Course fee changed. Refresh courses before creating an offer.')
    final = money(price * (Decimal(100) - data.discount_percent) / 100)
    stamp = now()
    doc = {'_id': oid, 'request_data': fingerprint, 'lead_id': data.lead_id,
           'student_name': data.student_name, 'email': str(data.email).lower(),
           'course_id': data.course_id, 'course_title': course['title'],
           'original_price': str(price), 'final_price': str(final), 'currency': currency,
           'discount_percent': data.discount_percent, 'status': 'pending',
           'created_at': stamp, 'expires_at': plus(data.valid_days * 86400),
           'created_by': data.actor_id, 'delivery_status': 'not_sent',
           'audit': [{'action': 'created', 'actor': data.actor_id, 'at': stamp}]}
    try:
        await db.enrollment_offers.insert_one(doc)
    except DuplicateKeyError:
        existing = await get_offer(data.request_id)
        if existing.get('request_data') != fingerprint:
            raise HTTPException(409, 'Request ID already used')
        return view(existing)
    return view(doc)

@router.get('/internal', dependencies=[Depends(require_service)])
async def list_offers(skip: int = 0, limit: int = 50, paid_only: bool = False):
    if skip < 0 or not 1 <= limit <= 100:
        raise HTTPException(400, 'Invalid pagination')
    docs = await db.enrollment_offers.find({'status': 'paid', 'payment_environment': 'live'} if paid_only else {}).sort([('created_at', -1), ('_id', -1)]).skip(skip).limit(limit+1).to_list(limit+1)
    return {'items': [view(d) for d in docs[:limit]], 'has_more': len(docs)>limit}

@router.post('/internal/{offer_id}/revoke', dependencies=[Depends(require_service)])
async def revoke_offer(offer_id: UUID, data: Revoke):
    if len(data.reason.strip()) < 3:
        raise HTTPException(400, 'Enter a revocation reason')
    stamp = now()
    doc = await db.enrollment_offers.find_one_and_update(
        {'_id': str(offer_id), 'status': {'$in': ['pending','accepted']}, 'expires_at': {'$gt': stamp}},
        {'$set': {'status': 'revoked', 'revoked_at': stamp, 'revoke_reason': data.reason.strip()},
         '$push': {'audit': {'action': 'revoked', 'at': stamp, 'actor': data.actor_id, 'reason': data.reason.strip()}}},
        return_document=ReturnDocument.AFTER)
    if not doc:
        raise HTTPException(409, 'Offer cannot be revoked in its current state')
    return view(doc)

@router.post('/internal/{offer_id}/claim-email', dependencies=[Depends(require_service)])
async def claim_email(offer_id: UUID, data: AuditActor):
    stamp = now(); claim = str(uuid4())
    doc = await db.enrollment_offers.find_one_and_update(
        {'_id': str(offer_id), 'status': 'pending', 'expires_at': {'$gt': stamp},
         '$or': [{'next_email_at': {'$exists': False}}, {'next_email_at': {'$lte': stamp}}]},
        {'$set': {'delivery_status': 'sending', 'email_claim': claim, 'next_email_at': plus(300), 'last_email_at': stamp},
         '$push': {'audit': {'action': 'email_claimed', 'at': stamp, 'actor': data.actor_id}}},
        return_document=ReturnDocument.AFTER)
    if not doc:
        raise HTTPException(409, 'Offer is inactive or email cooldown is in effect (5 minutes)')
    return {**view(doc), 'claim_id': claim}

@router.post('/internal/{offer_id}/finish-email', dependencies=[Depends(require_service)])
async def finish_email(offer_id: UUID, data: DeliveryFinish):
    doc = await db.enrollment_offers.find_one_and_update(
        {'_id': str(offer_id), 'email_claim': str(data.claim_id), 'delivery_status': 'sending'},
        {'$set': {'delivery_status': data.status}, '$unset': {'email_claim': ''},
         '$push': {'audit': {'action': 'email_'+data.status, 'at': now(), 'actor': data.actor_id}}},
        return_document=ReturnDocument.AFTER)
    if not doc:
        raise HTTPException(409, 'Email claim no longer active')
    return view(doc)

async def student_offer(offer_id: UUID, user: User):
    if not user.is_verified or user.role != 'student':
        raise HTTPException(403, 'A verified student account is required')
    doc = await db.enrollment_offers.find_one({'_id': str(offer_id), 'email': str(user.email).lower()})
    if not doc:
        raise HTTPException(404, 'Offer not found for this account')
    if doc.get('accepted_user_id') and doc['accepted_user_id'] != user.id:
        raise HTTPException(404, 'Offer not found for this account')
    return doc

@router.get('/{offer_id}')
async def read_student_offer(offer_id: UUID, response: Response, user: User = Depends(get_current_user)):
    response.headers['Cache-Control'] = 'no-store'
    return view(await student_offer(offer_id, user), student=True)

@router.post('/{offer_id}/accept')
async def accept_offer(offer_id: UUID, response: Response, user: User = Depends(get_current_user)):
    response.headers['Cache-Control'] = 'no-store'
    doc = await student_offer(offer_id, user)
    if view(doc)['status'] == 'accepted':
        return view(doc, student=True)
    if view(doc)['status'] != 'pending':
        raise HTTPException(409, 'Offer is no longer available')
    if not await db.courses.find_one({'_id': doc['course_id'], 'is_published': True}, {'_id': 1}):
        raise HTTPException(409, 'Course is no longer published')
    stamp = now()
    updated = await db.enrollment_offers.find_one_and_update(
        {'_id': str(offer_id), 'email': str(user.email).lower(), 'status': 'pending', 'expires_at': {'$gt': stamp}},
        {'$set': {'status': 'accepted', 'accepted_at': stamp, 'accepted_user_id': user.id},
         '$push': {'audit': {'action': 'accepted', 'actor': user.id, 'at': stamp}}},
        return_document=ReturnDocument.AFTER)
    if not updated:
        latest = await student_offer(offer_id, user)
        if view(latest)['status'] == 'accepted':
            return view(latest, student=True)
        raise HTTPException(409, 'Offer changed. Reload to review.')
    return view(updated, student=True)


@router.post('/{offer_id}/checkout')
async def checkout_offer(offer_id: UUID, response: Response, user: User = Depends(get_current_user)):
    from routers.payments import initialize_offer_payment
    response.headers['Cache-Control'] = 'no-store'
    return await initialize_offer_payment(offer_id, user)
