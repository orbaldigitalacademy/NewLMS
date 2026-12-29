"""Offline migration. The default is read-only. Never automatically switch a live site."""

import argparse, asyncio, sys
from fastapi import HTTPException
from database import db
from services import studio_store as store


async def main(args):
    if args.require_normalized and args.mode != "check":
        sys.exit("Use --require-normalized with check only.")
    if args.commit:
        if args.database != db.name:
            sys.exit("Confirm the configured database with --database NAME")
        if args.mode == "check":
            sys.exit("Check is read-only.")
        await store.indexes(db)
    query = {} if args.all else {"_id": args.draft}
    ids = await db.ai_course_drafts.distinct("_id", query)
    if args.draft and not ids:
        sys.exit("Unknown draft")
    failures = 0
    for did in sorted(ids):
        try:
            result = await store.migrate(db, did, args.mode, args.commit)
            if args.require_normalized and result["source"] != "normalized":
                raise HTTPException(409, "Embedded draft still needs migration.")
            print(result)
        except (HTTPException, KeyError, ValueError, TypeError, IndexError) as exc:
            print(did, "FAILED", exc.detail if isinstance(exc, HTTPException) else type(exc).__name__)
            failures += 1
    print(len(ids), "checked,", failures, "failed")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["apply", "check", "rollback"], nargs="?", default="check")
    scope = p.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--draft")
    p.add_argument("--commit", action="store_true")
    p.add_argument("--database")
    p.add_argument("--require-normalized", action="store_true")
    asyncio.run(main(p.parse_args()))
