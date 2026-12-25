"""Run from backend: python -m scripts.phase7b_snapshot [--apply]."""
import argparse, asyncio
from database import db
from services.ai_storage import split_draft, copy_snapshot

async def main(apply):
    if apply:
        for name in ('ai_lesson_contents','ai_lesson_versions','ai_assessments','ai_review_audit','ai_storage_manifests'):
            await db[name].create_index([('draft_id',1),('source_revision',1)])
    async for draft in db.ai_course_drafts.find({}):
        rows=split_draft(draft)
        print(str(draft['_id']),draft['revision'],{k:len(v) for k,v in rows.items()})
        if apply: await copy_snapshot(db,draft)

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--apply',action='store_true'); asyncio.run(main(p.parse_args().apply))
