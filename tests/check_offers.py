import sys, types, importlib.util, asyncio, os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
from fastapi import HTTPException
from pydantic import BaseModel
from decimal import Decimal
# Stub only unavailable runtime dependencies. No live database or network.
class User(BaseModel):
    id:str; email:str; is_verified:bool=True; role:str='student'
mods={'auth':{'get_current_user':lambda:None},'database':{'db':SimpleNamespace()},'models.user':{'User':User},'pymongo':{'ReturnDocument':SimpleNamespace(AFTER=True)},'pymongo.errors':{'DuplicateKeyError':type('DuplicateKeyError',(Exception,),{})}}
for n,attrs in mods.items():
    m=types.ModuleType(n); m.__dict__.update(attrs);sys.modules[n]=m
spec=importlib.util.spec_from_file_location('offers',str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'NewLMS/backend/routers/enrollment_offers.py')); m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
async def run():
    oid=uuid4(); data=m.OfferCreate(request_id=oid,lead_id='lead',student_name='Test',email='test@example.com',course_id='c',discount_percent=20,expected_price='150000',expected_currency='NGN',valid_days=7,actor_id='admin')
    coll=SimpleNamespace(find_one=AsyncMock(return_value=None),insert_one=AsyncMock())
    m.db.enrollment_offers=coll; m.db.courses=SimpleNamespace(find_one=AsyncMock(return_value={'price':150000,'currency':'NGN','title':'Analytics'}))
    result=await m.create_offer(data); doc=coll.insert_one.call_args.args[0]
    assert result['final_price']=='120000.00' and result['status']=='pending'; print('PASS server-calculated price')
    coll.find_one.return_value=doc; assert (await m.create_offer(data))['offer_id']==str(oid); assert coll.insert_one.await_count==1;print('PASS idempotent creation')
    try: await m.create_offer(data.model_copy(update={'discount_percent':30})); assert False
    except HTTPException as e: assert e.status_code==409;print('PASS request ID conflict')
    coll.find_one.return_value=None
    try: await m.create_offer(data.model_copy(update={'expected_price':Decimal('1')})); assert False
    except HTTPException as e: assert e.status_code==409;print('PASS stale quote rejection')
    assert m.view({**doc,'expires_at':'2000-01-01T00:00:00.000000+00:00'})['status']=='expired'; print('PASS expiration')
    try: await m.student_offer(oid,User(id='x',email='wrong@example.com',is_verified=False)); assert False
    except HTTPException as e: assert e.status_code==403; print('PASS unverified account rejection')
    try: await m.student_offer(oid,User(id='x',email='wrong@example.com')); assert False
    except HTTPException as e: assert e.status_code==404; print('PASS nonmatching email query/rejection (mock)')
    os.environ['ODA_INTEGRATION_KEY']='x'*40
    try: m.require_service('bad');assert False
    except HTTPException as e: assert e.status_code==403;print('PASS bad integration key rejection')
    m.require_service('x'*40);print('PASS valid integration key')
    assert 'email' not in m.view(doc,student=True);print('PASS student response excludes private admin fields')
asyncio.run(run())
