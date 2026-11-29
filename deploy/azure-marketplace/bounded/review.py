"""Server-side approval form for the fixed report; mount only behind the operator gateway."""
from html import escape

from maintenance import ACTION, revision


def preview_form(repository, snapshot, expires, csrf_token):
    digest = revision(snapshot)
    number = snapshot["number"]
    return f'''<h1>Review checklist report request</h1>
<p>Count completed and pending Markdown checkboxes for human review.</p>
<dl><dt>Repository</dt><dd>{escape(repository)} ({escape(snapshot["repository_id"])})</dd>
<dt>Issue</dt><dd>#{number} {escape(snapshot["title"])}</dd>
<dt>Revision</dt><dd><code>{digest}</code></dd>
<dt>Approval expires at Unix time (UTC)</dt><dd>{int(expires)}</dd></dl>
<form method="post" action="./approve">
<input type="hidden" name="csrf" value="{escape(csrf_token, quote=True)}">
<input type="hidden" name="number" value="{int(number)}">
<input type="hidden" name="revision" value="{digest}">
<button>Approve checklist report</button></form>'''


def approved_grant(tracker, number, displayed_revision, instance, generation, epoch, expires, now):
    """Caller authenticates the operator and loads the preview deadline from session state."""
    if type(expires) is not int or not now < expires <= now + 60:
        raise ValueError("preview expired")
    snapshot = tracker.recheck(number, displayed_revision)
    return dict(instance=instance, generation=generation, epoch=epoch, issued=now, expires=expires,
                repository_id=snapshot["repository_id"], issue_id=snapshot["issue_id"],
                revision=displayed_revision, action=ACTION)
