"""Pure review rules; no publishing side effects."""
TRANSITIONS = {
    'submit': ({'draft'}, 'submitted', 'owner'),
    'resubmit': ({'changes_requested'}, 'resubmitted', 'owner'),
    'begin': ({'submitted','resubmitted'}, 'under_review', 'admin'),
    'comment': ({'under_review'}, 'under_review', 'admin'),
    'request_changes': ({'under_review'}, 'changes_requested', 'admin'),
    'approve': ({'under_review'}, 'approved', 'admin'),
    'reject': ({'under_review'}, 'rejected', 'admin'),
}

def transition(state, action, actor, comment):
    allowed, target, role = TRANSITIONS[action]
    if actor != role or state not in allowed:
        raise ValueError('Action not permitted in this review state')
    if action in {'comment','request_changes','reject'} and not comment.strip():
        raise ValueError('A review comment is required')
    return target

def readiness(d, fingerprint):
    errors=[]
    outline=d.get('outline') or {}
    if not d.get('title','').strip() or not outline.get('description','').strip(): errors.append('Complete title and description')
    if d.get('outline_status')!='approved' or d.get('outline_stale'): errors.append('Approve current curriculum')
    modules=outline.get('modules') or []
    if not modules: errors.append('Add modules')
    for i,m in enumerate(modules):
        if not m.get('lessons'): errors.append(f'Module {i+1} has no lessons')
        for j,_ in enumerate(m.get('lessons',[])):
            e=d.get('lesson_content',{}).get(f'm{i}_l{j}',{})
            if not e.get('reviewed') or not e.get('content'): errors.append(f'Review lesson {i+1}.{j+1}')
    assessments=d.get('assessments') or []
    if not assessments: errors.append('Create and review at least one assessment')
    for a in assessments:
        try: valid=a.get('reviewed') and fingerprint(d,a['request']['module'])==a['fingerprint']
        except (ValueError,KeyError,IndexError,TypeError): valid=False
        if not valid: errors.append('Review or regenerate assessment '+str(a.get('id','')))
    return errors
