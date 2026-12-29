"""Non-destructive Phase 7B shadow storage. Legacy drafts remain authoritative."""

from uuid import UUID, uuid5
from copy import deepcopy
import hashlib
import json

NS = UUID("c3b7f062-209a-4d77-a818-78c143805b51")


def stable_id(draft_id, key):
    return str(uuid5(NS, f"{draft_id}:{key}"))


def split_draft(draft):
    if "studio_store" in draft or "studio_ids" in draft:
        raise ValueError("Use scripts.studio_storage for live Studio drafts, including reverted ones.")
    did = str(draft["_id"])
    revision = draft["revision"]
    prefix = f"{did}:{revision}"
    rows = {
        k: []
        for k in (
            "ai_lesson_contents",
            "ai_lesson_versions",
            "ai_assessments",
            "ai_review_audit",
            "ai_storage_manifests",
        )
    }
    outline = deepcopy(draft.get("outline") or {})
    seen = set()

    def row(kind, key, payload):
        rows[kind].append(
            {
                "_id": stable_id(prefix, kind + ":" + key),
                "draft_id": did,
                "source_revision": revision,
                "payload": deepcopy(payload),
            }
        )

    for i, module in enumerate(outline.get("modules", [])):
        module["stable_id"] = module.get("stable_id") or stable_id(did, f"m{i}")
        for j, lesson in enumerate(module.get("lessons", [])):
            key = f"m{i}_l{j}"
            lid = lesson.get("stable_id") or stable_id(did, key)
            if lid in seen:
                raise ValueError("Duplicate lesson identifier")
            seen.add(lid)
            lesson["stable_id"] = lid
            entry = deepcopy(draft.get("lesson_content", {}).get(key))
            if entry is not None:
                history = entry.pop("history", [])
                row("ai_lesson_contents", lid, {"lesson_id": lid, "legacy_key": key, "entry": entry})
                for n, version in enumerate(history):
                    row(
                        "ai_lesson_versions",
                        f"{lid}:{n}",
                        {"lesson_id": lid, "position": n, "version": version},
                    )
    valid = {
        f"m{i}_l{j}"
        for i, m in enumerate(outline.get("modules", []))
        for j, _ in enumerate(m.get("lessons", []))
    }
    if set(draft.get("lesson_content", {})) - valid:
        raise ValueError("Orphaned lesson content; migration stopped")
    for n, a in enumerate(draft.get("assessments", [])):
        row("ai_assessments", str(n), {"position": n, "entry": a})
    for n, e in enumerate(draft.get("review_events", [])):
        row("ai_review_audit", str(n), {"position": n, "entry": e})
    counts = {k: len(v) for k, v in rows.items() if k != "ai_storage_manifests"}
    row(
        "ai_storage_manifests",
        "manifest",
        {
            "outline": outline,
            "counts": counts,
            "status": draft.get("status"),
            "approved_revision": draft.get("approved_revision"),
        },
    )
    return rows


async def copy_snapshot(db, draft):
    rows = split_draft(draft)
    for name, docs in rows.items():
        if name == "ai_storage_manifests":
            continue
        for doc in docs:
            await db[name].replace_one({"_id": doc["_id"]}, doc, upsert=True)
            if await db[name].find_one({"_id": doc["_id"]}) != doc:
                raise RuntimeError("Read-back mismatch")
    current = await db.ai_course_drafts.find_one({"_id": draft["_id"]}, {"revision": 1})
    if not current or current["revision"] != draft["revision"]:
        raise RuntimeError("Source changed; rerun snapshot")
    manifest = rows["ai_storage_manifests"][0]
    await db.ai_storage_manifests.replace_one({"_id": manifest["_id"]}, manifest, upsert=True)
    return manifest
