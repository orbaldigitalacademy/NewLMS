"""Verify shadow snapshots against authoritative Phase 7A drafts. No live cutover."""
from copy import deepcopy
from services.ai_storage import split_draft


def reconstruct(rows):
    manifest = rows['ai_storage_manifests'][0]['payload']
    contents = {}
    by_id = {}
    for row in rows['ai_lesson_contents']:
        p = row['payload']; entry = deepcopy(p['entry'])
        contents[p['legacy_key']] = entry
        by_id[p['lesson_id']] = entry
    for row in sorted(rows['ai_lesson_versions'], key=lambda r:r['payload']['position']):
        p = row['payload']; by_id[p['lesson_id']].setdefault('history', []).append(deepcopy(p['version']))
    def ordered(name):
        return [deepcopy(r['payload']['entry']) for r in sorted(rows[name], key=lambda r:r['payload']['position'])]
    return {'outline':deepcopy(manifest['outline']), 'lesson_content':contents,
            'assessments':ordered('ai_assessments'), 'review_events':ordered('ai_review_audit'),
            'status':manifest['status'], 'approved_revision':manifest['approved_revision']}


def verify_roundtrip(draft, rows):
    if rows != split_draft(draft): raise ValueError('Snapshot does not match source')
    restored = reconstruct(rows)
    original = deepcopy(draft.get('lesson_content') or {})
    for entries in (original, restored['lesson_content']):
        for entry in entries.values():
            if not entry.get('history'): entry.pop('history', None)
    if original != restored['lesson_content']: raise ValueError('Lesson roundtrip mismatch')
    for key in ('assessments','review_events'):
        if (draft.get(key) or []) != restored[key]: raise ValueError(key+' mismatch')
    return restored


async def verify_snapshot(db, draft):
    expected = split_draft(draft)
    actual = {}
    for name, docs in expected.items():
        actual[name] = []
        for doc in docs:
            found = await db[name].find_one({'_id':doc['_id']})
            if found != doc: raise ValueError(f'{name}: missing or changed record')
            actual[name].append(found)
        count = await db[name].count_documents({'draft_id':str(draft['_id']), 'source_revision':draft['revision']})
        if count != len(docs): raise ValueError(f'{name}: unexpected record count')
    verify_roundtrip(draft, actual)
    current = await db.ai_course_drafts.find_one({'_id':draft['_id']})
    if current != draft: raise ValueError('Source changed during verification')
    return {name:len(docs) for name,docs in actual.items()}


async def discard_shadow(db, draft):
    """Only discard verified current-revision shadow copies, never authoritative data.
    Requires all writers stopped. Manifest removed first so partial cleanup is not valid.
    """
    await verify_snapshot(db,draft)
    rows = split_draft(draft)
    for name in ['ai_storage_manifests','ai_lesson_versions','ai_lesson_contents','ai_assessments','ai_review_audit']:
        for doc in rows[name]:
            result = await db[name].delete_one(doc)
            if result.deleted_count != 1: raise RuntimeError('Cleanup interrupted; inspect remaining shadow records')
