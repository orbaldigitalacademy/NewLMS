"""Run with all AI Studio writers and workers stopped, from backend."""
import argparse, asyncio
from database import db
from services.ai_storage_verify import verify_snapshot, discard_shadow

async def main(args):
    draft = await db.ai_course_drafts.find_one({'_id':args.draft_id})
    if not draft: raise SystemExit('Draft not found')
    if (draft.get('job') or {}).get('status') in ('queued','running'): raise SystemExit('Active job; stop before verification')
    if draft['revision'] != args.revision: raise SystemExit('Revision mismatch')
    print(await verify_snapshot(db,draft))
    if args.discard:
        await discard_shadow(db,draft)
        print('Verified shadow records discarded; original draft unchanged.')

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('draft_id'); p.add_argument('revision',type=int); p.add_argument('--discard',action='store_true'); asyncio.run(main(p.parse_args()))
