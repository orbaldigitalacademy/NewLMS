"""Live storage for Studio. Only session-scoped code writes normalized content.

A compact root contains the lease, revision, UUID order and content checksums.
The private in-memory projection retains the reviewed 7A schema exactly. The
offline 7B collections are never used as a source of current content.
"""

from copy import deepcopy
from datetime import datetime, timezone
from uuid import UUID, uuid4
from bson import BSON
from fastapi import HTTPException
from pymongo import ReplaceOne, DeleteOne
from services.ai_storage import stable_id

TABLES = ("studio_modules", "studio_lessons", "studio_versions", "studio_assessments", "studio_reviews")
FIELDS = ("outline", "lesson_content", "assessments", "review_events")
BUSY = ("running", "queued")


def check(ok, message="Studio data did not pass verification. Contact an administrator."):
    if not ok:
        raise HTTPException(409, message)


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    from services.ai_publication import digest as canonical

    return canonical(value)


async def atomic(db, run):
    from services.ai_publication import transaction

    return await transaction(db, run)


async def indexes(db):
    for table in TABLES:
        await db[table].create_index("draft_id")
    await db.studio_versions.create_index([("draft_id", 1), ("lesson_id", 1), ("saved_at", -1)])
    await db.studio_reviews.create_index([("draft_id", 1), ("position", -1)], unique=True)
    await db.studio_migrations.create_index([("draft_id", 1), ("at", -1)])
    await db.studio_mail.create_index([("state", 1), ("due", 1)])


def modules(d):
    return (d.get("outline") or {}).get("modules", [])


def layout(d):
    if "studio_ids" in d:
        return d["studio_ids"]
    return [
        {
            "id": stable_id(d["_id"], f"m{i}"),
            "lessons": [stable_id(d["_id"], f"m{i}_l{j}") for j, _ in enumerate(m["lessons"])],
        }
        for i, m in enumerate(modules(d))
    ]


def fresh_layout(outline):
    return [
        {"id": str(uuid4()), "lessons": [str(uuid4()) for _ in m["lessons"]]} for m in outline["modules"]
    ]


def positions(d):
    return {lid: (i, j) for i, m in enumerate(layout(d)) for j, lid in enumerate(m["lessons"])}


def locate(d, lid):
    pair = positions(d).get(lid)
    if pair is None:
        raise HTTPException(404, "Lesson does not belong to this draft.")
    return pair


def validate(d):
    ids = layout(d)
    check(len(ids) == len(modules(d)))
    seen = set()
    keys = set()
    for i, (links, m) in enumerate(zip(ids, modules(d))):
        check(len(links["lessons"]) == len(m["lessons"]))
        for uid in [links["id"], *links["lessons"]]:
            check(str(UUID(uid)) == uid and uid not in seen, "Duplicate or invalid curriculum UUID.")
            seen.add(uid)
        keys.update(f"m{i}_l{j}" for j in range(len(m["lessons"])))
    check(not (set(d.get("lesson_content", {})) - keys), "A saved lesson has no outline entry.")
    for name in ("assessments", "review_events"):
        values = d.get(name, [])
        check(all(isinstance(e.get("id"), str) and e["id"] for e in values))
        check(len({e["id"] for e in values}) == len(values))
    check(not d.get("storage_manifest"), "Unknown storage format. Verify the source before migration.")


def row_id(did, kind, key):
    return stable_id(did, kind + ":" + key)


def pack(d):
    """Split a full, verified projection without changing an assessment or review."""
    validate(d)
    did = d["_id"]
    root = {k: deepcopy(v) for k, v in d.items() if k not in FIELDS and k != "studio_store"}
    links = root["studio_ids"] = deepcopy(layout(d))
    rows = {k: {} for k in TABLES}
    meta = {"format": 2, "present": [k for k in FIELDS if k in d], "counts": {}}

    def emit(table, key, **data):
        uid = row_id(did, table, key)
        check(uid not in rows[table])
        row = {"_id": uid, "draft_id": did, **data}
        if table == "studio_versions":
            row["checksum"] = digest(data)
        rows[table][uid] = row

    if "outline" in d:
        root["outline"] = {k: v for k, v in d["outline"].items() if k != "modules"}
    for i, m in enumerate(modules(d)):
        mid = links[i]["id"]
        emit("studio_modules", mid, module_id=mid, item={k: v for k, v in m.items() if k != "lessons"})
        for j, l in enumerate(m["lessons"]):
            lid = links[i]["lessons"][j]
            details = {"module_id": mid, "lesson_id": lid, "item": l}
            key = f"m{i}_l{j}"
            if key in d.get("lesson_content", {}):
                body = d["lesson_content"][key]
                details["body"] = {k: v for k, v in body.items() if k != "history"}
                if "history" in body:
                    details["version_ids"] = []
                    for prior in body["history"]:
                        vid = prior["id"]
                        details["version_ids"].append(vid)
                        emit(
                            "studio_versions",
                            lid + ":" + vid,
                            lesson_id=lid,
                            saved_at=prior["saved_at"],
                            item=prior,
                        )
            emit("studio_lessons", lid, **details)
    for n, a in enumerate(d.get("assessments", [])):
        scope = a["request"].get("module")
        check(
            scope is None or (type(scope) is int and 0 <= scope < len(links)),
            "Invalid assessment module.",
        )
        emit(
            "studio_assessments",
            a["id"],
            position=n,
            module_id=links[scope]["id"] if scope is not None else None,
            item=a,
        )
    for n, event in enumerate(d.get("review_events", [])):
        emit("studio_reviews", event["id"], position=n, item=event)
    meta["counts"] = {k: len(items) for k, items in rows.items()}
    meta["checksum"] = digest([links, {k: d[k] for k in meta["present"]}])
    root["studio_store"] = meta
    return root, rows


def install_new(d):
    d["studio_ids"] = []
    return pack(d)[0]


def checked_version(row):
    check(
        row
        and row["checksum"]
        == digest({k: v for k, v in row.items() if k not in {"_id", "draft_id", "checksum"}})
    )
    return row["item"]


async def unpack(db, raw, s):
    if not raw or "studio_store" not in raw:
        return raw, {}
    try:
        meta = raw["studio_store"]
        check(meta["format"] == 2)
        did = raw["_id"]
        rows = {}
        for table in TABLES:
            query = {"draft_id": did}
            if table == "studio_versions":
                query["_id"] = {
                    "$in": [
                        row_id(did, table, x["lesson_id"] + ":" + vid)
                        for x in rows["studio_lessons"].values()
                        for vid in x.get("version_ids", [])
                    ]
                }
            rows[table] = {x["_id"]: x async for x in db[table].find(query, session=s)}
            check(len(rows[table]) == meta["counts"][table])
        d = deepcopy(raw)
        d.pop("studio_store")
        if "outline" in meta["present"]:
            d["outline"]["modules"] = []
        if "lesson_content" in meta["present"]:
            d["lesson_content"] = {}
        for i, links in enumerate(d["studio_ids"]):
            mid = links["id"]
            m = deepcopy(rows["studio_modules"][row_id(did, "studio_modules", mid)]["item"])
            d["outline"]["modules"].append(m)
            m["lessons"] = []
            for j, lid in enumerate(links["lessons"]):
                r = rows["studio_lessons"][row_id(did, "studio_lessons", lid)]
                m["lessons"].append(r["item"])
                if "body" in r:
                    body = d["lesson_content"][f"m{i}_l{j}"] = deepcopy(r["body"])
                    if "version_ids" in r:
                        body["history"] = [
                            checked_version(
                                rows["studio_versions"][row_id(did, "studio_versions", lid + ":" + vid)]
                            )
                            for vid in r["version_ids"]
                        ]
        for field, table in (("assessments", "studio_assessments"), ("review_events", "studio_reviews")):
            if field in meta["present"]:
                d[field] = [v["item"] for v in sorted(rows[table].values(), key=lambda x: x["position"])]
        canonical, expected = pack(d)
        check(canonical == raw and expected == rows)
        return deepcopy(d), rows
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        raise HTTPException(
            409, "Incomplete Studio records. Verify the draft before continuing."
        ) from None


async def read(db, query, session=None):
    async def load(s):
        return (await unpack(db, await db.ai_course_drafts.find_one(query, session=s), s))[0]

    if session is not None:
        return await load(session)
    raw = await db.ai_course_drafts.find_one(query)
    if not raw or "studio_store" not in raw:
        return raw
    return await atomic(db, load)


async def store(db, d, old, s):
    root, rows = pack(d)
    for table, after in rows.items():
        before = old.get(table, {})
        ops = []
        if table != "studio_versions":
            if table == "studio_reviews":
                check(before.keys() <= after.keys(), "Review history is immutable.")
            ops.extend(
                DeleteOne({"_id": uid, "draft_id": d["_id"]}) for uid in before.keys() - after.keys()
            )
        for uid, r in after.items():
            if r == before.get(uid):
                continue
            if table in ("studio_reviews", "studio_versions"):
                prior = await db[table].find_one({"_id": uid}, session=s)
                check(not prior or prior == r, "A saved version or review cannot be overwritten.")
            ops.append(ReplaceOne({"_id": uid, "draft_id": d["_id"]}, r, upsert=True))
        if ops:
            await db[table].bulk_write(ops, session=s)
    return root


async def change(db, query, mutate, *, worker=False, review=False):
    """The caller supplies either an edit revision or the exact active worker lease."""

    async def commit(s):
        raw = await db.ai_course_drafts.find_one(query, session=s)
        if not raw:
            if worker:
                return False
            raise HTTPException(409, "Draft changed or locked. Refresh before retrying.")
        d, old = await unpack(db, deepcopy(raw), s)
        mutate(d)
        d["revision"] = raw["revision"] + 1
        d["updated_at"] = now()
        # Keep legacy review-only operations readable during a rolling staging upgrade.
        root = d if review and "studio_store" not in raw else await store(db, d, old, s)
        if review:
            from services.studio_mail import enqueue

            await enqueue(db, d, s)
        if worker:
            query_now = {**query, "job.lease_until": {"$gt": now()}}
        else:
            query_now = query
        saved = await db.ai_course_drafts.replace_one(
            {**query_now, "revision": raw["revision"]}, root, session=s
        )
        check(saved.matched_count, "Changes were not saved. Refresh the draft.")
        return True

    return await atomic(db, commit)


async def remove(db, query):
    async def drop(s):
        raw = await db.ai_course_drafts.find_one(query, session=s)
        check(raw and not raw.get("studio_store", {}).get("counts", {}).get("studio_reviews"))
        check((await db.ai_course_drafts.delete_one(query, session=s)).deleted_count)
        for table in TABLES:
            await db[table].delete_many({"draft_id": raw["_id"]}, session=s)

    await atomic(db, drop)


def expose(d):
    """Put UUIDs on the wire only. Old fingerprints never include storage keys."""
    out = deepcopy(d)
    order = layout(d)
    out.pop("studio_ids", None)
    out.pop("studio_store", None)
    for m, ids in zip(modules(out), order):
        m["stable_id"] = ids["id"]
        for l, lid in zip(m["lessons"], ids["lessons"]):
            l["stable_id"] = lid
    for a in out.get("assessments", []):
        from services.ai_assessments import fingerprint

        try:
            a["stale"] = fingerprint(d, a["request"]["module"]) != a["fingerprint"]
        except (ValueError, KeyError, IndexError, TypeError):
            a["stale"] = True
    return out


def update_outline(d, outline):
    """Rebind by identity only. Explicit removal is required for material with work."""
    prior = layout(d)
    old = positions(d)
    oldmods = {m["id"] for m in prior}
    links = []
    used = set()
    moved = {}
    for i, m in enumerate(outline["modules"]):
        mid = m.pop("stable_id", None)
        check(mid is None or mid in oldmods, "Unknown module UUID.")
        mid = mid or str(uuid4())
        check(mid not in used, "Duplicate module.")
        used.add(mid)
        item = {"id": mid, "lessons": []}
        links.append(item)
        for j, l in enumerate(m["lessons"]):
            lid = l.pop("stable_id", None)
            check(lid is None or lid in old, "Unknown lesson UUID.")
            lid = lid or str(uuid4())
            check(lid not in used, "Duplicate lesson.")
            used.add(lid)
            item["lessons"].append(lid)
            if lid in old:
                a, b = old[lid]
                entry = d.get("lesson_content", {}).get(f"m{a}_l{b}")
                if entry is not None:
                    if (
                        l != modules(d)[a]["lessons"][b]
                        or mid != prior[a]["id"]
                        or m["title"] != modules(d)[a]["title"]
                    ):
                        entry["reviewed"] = False
                    moved[f"m{i}_l{j}"] = entry
    check(
        len(moved) == len(d.get("lesson_content", {})),
        "Cannot remove a lesson containing work. Keep it or explicitly clear saved content first.",
    )
    if "lesson_content" in d:
        d["lesson_content"] = moved
    for a in d.get("assessments", []):
        idx = a["request"]["module"]
        if idx is not None:
            new = next((i for i, x in enumerate(links) if x["id"] == prior[idx]["id"]), None)
            check(new is not None, "Remove the assessment attached to this module first.")
            a["request"]["module"] = new
    d.update(
        outline=outline,
        studio_ids=links,
        outline_status="review",
        outline_stale=False,
        outline_updated_at=now(),
        outline_approved_at=None,
        outline_approved_by=None,
    )


def lease(d):
    job = d["job"]
    return {
        "_id": d["_id"],
        "revision": d["revision"],
        "status": {"$in": ["draft", "changes_requested"]},
        "job.id": job["id"],
        "job.status": "running",
        "job.lease_until": job["lease_until"],
        "$expr": {"$gt": ["$job.lease_until", now()]},
    }


async def migrate(db, did, mode="check", apply=False):
    from services.ai_publication import check_approval, verify_release

    async def run(s):
        raw = await db.ai_course_drafts.find_one({"_id": did}, session=s)
        check(raw and (raw.get("job") or {}).get("status") not in BUSY, "Missing draft or an active job.")
        current = "studio_store" in raw
        d, old = await unpack(db, deepcopy(raw), s)
        before = deepcopy(d)
        validate(d)
        if d.get("status") == "approved":
            check_approval(d, d["revision"])
        if current:
            async for row in db.studio_versions.find({"draft_id": did}, session=s):
                version = checked_version(row)
                check(
                    row["_id"] == row_id(did, "studio_versions", row["lesson_id"] + ":" + version["id"])
                )
        if not current:
            for name in TABLES:
                if name != "studio_versions":
                    check(
                        not await db[name].find_one({"draft_id": did}, session=s),
                        "Unexpected external rows exist for this embedded draft.",
                    )
        pub = await db.ai_publications.find_one({"_id": did}, session=s)
        check(bool(pub) == bool(d.get("publication")))
        if pub:
            await verify_release(db, pub, s)
        result = {
            "draft": did,
            "revision": d["revision"],
            "source": "normalized" if current else "embedded",
            "action": "verified",
        }
        if mode == "check" or (mode == "apply" and current) or (mode == "rollback" and not current):
            if not current:
                pack(d)
            return result
        if mode == "rollback":
            dest = d
            check(
                len(BSON.encode(dest)) < 16777216,
                "Draft is too large for legacy storage. Keep this runtime and restore a verified backup if needed.",
            )
        else:
            check(mode == "apply")
            dest = pack(d)[0]
        result["action"] = mode if apply else "would " + mode
        if not apply:
            return result
        if mode == "apply":
            dest = await store(db, d, old, s)
        else:
            for table in TABLES:
                if table != "studio_versions":
                    await db[table].delete_many({"draft_id": did}, session=s)
        check(
            (
                await db.ai_course_drafts.replace_one(
                    {"_id": did, "revision": d["revision"]}, dest, session=s
                )
            ).matched_count
        )
        saved = await read(db, {"_id": did}, session=s)
        before["studio_ids"] = layout(before)
        check(saved == before, "Read-back differs from source.")
        if pub:
            await verify_release(db, pub, s)
        await db.studio_migrations.insert_one(
            {**result, "at": now(), "checksum": digest(before)}, session=s
        )
        return result

    return await atomic(db, run)
