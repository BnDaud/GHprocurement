"""Who changed a draft, when, and what. Autosave saves every second or two, so saves by the same person close together are
merged into one line, and a save that changes nothing leaves no trace."""
import hashlib
import json
from datetime import timedelta

from django.utils import timezone

from .models import DraftEdit

MERGE_WINDOW = timedelta(minutes=10)
SHORT = {"recipient": "Recipient", "recipient_name": "Recipient name", "subject": "Subject", "title": "Heading",
         "kind": "Email type", "valid_days": "Valid for (days)", "currency": "Currency", "shipping": "Logistic Fee",
         "service_charge": "Service Charge", "service_mode": "Service charge type", "vat_percent": "VAT %"}
KINDS = {"outreach": "Reach out", "rfq_reply": "Reply to a quote request"}


def _clip(v, n=80):
    v = "" if v is None else str(v)
    return v if len(v) <= n else v[: n - 1] + "…"


def _rows(raw):
    try:
        rows = json.loads(raw) if isinstance(raw, str) and raw else (raw or [])
        return rows if isinstance(rows, list) else []
    except ValueError:
        return []


def _fp(text):
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def snapshot(record):
    """The fields of a draft that the history cares about, as they are now."""
    d = record.draft or {}
    return {"kind": record.kind, "recipient": record.recipient, "recipient_name": record.recipient_name, "cc": list(record.cc or []),
            "bcc": list(record.bcc or []), "subject": record.subject, "title": record.title, "body": record.body,
            "valid_days": record.valid_days, "items": _rows(d.get("items")), "currency": d.get("currency", ""),
            "shipping": d.get("shipping", ""), "service_charge": d.get("service_charge", ""), "service_mode": d.get("service_mode", "fixed"),
            "vat_percent": d.get("vat_percent", "")}


def diff(old, new):
    out = []
    for k in ("recipient", "recipient_name", "subject", "title", "valid_days", "currency", "shipping", "service_charge", "service_mode", "vat_percent"):
        if (old.get(k) or "") != (new.get(k) or ""):
            out.append({"f": k, "old": _clip(old.get(k)), "new": _clip(new.get(k))})
    if old["kind"] != new["kind"]:
        out.append({"f": "kind", "old": old["kind"], "new": new["kind"]})
    if old["body"] != new["body"]:
        # lengths for the line of text, and short fingerprints so an edit that was undone later is recognised (the text itself is never kept)
        out.append({"f": "body", "old": len(old["body"]), "new": len(new["body"]), "oh": _fp(old["body"]), "nh": _fp(new["body"])})
    for k in ("cc", "bcc"):
        if old[k] != new[k]:
            out.append({"f": k, "old": old[k], "new": new[k]})
    if old["items"] != new["items"]:
        out.append({"f": "items", "old": len(old["items"]), "new": len(new["items"]), "edited": len(old["items"]) == len(new["items"])})
    return out


def merge(earlier, later):
    """Two runs of changes become one: each field keeps its first 'old' and its last 'new'; a field that ended up where it
    started is dropped."""
    by = {c["f"]: dict(c) for c in earlier}
    for c in later:
        if c["f"] in by:
            first = by[c["f"]]
            first["new"] = c["new"]
            if "nh" in c:
                first["nh"] = c["nh"]
                if first.get("oh") == first["nh"]:
                    del by[c["f"]]      # typed and then undone: back to where it started
                    continue
            if "edited" in c:
                first["edited"] = first.get("edited", False) or c["edited"] or first["old"] == c["new"]
            if c["f"] != "body" and first["old"] == first["new"] and not first.get("edited"):
                del by[c["f"]]
        else:
            by[c["f"]] = dict(c)
    return list(by.values())


def describe(c):
    f, old, new = c["f"], c.get("old"), c.get("new")
    if f == "created":
        return "Started the draft"
    if f == "sent":
        return "Sent the email"
    if f == "body":
        gap = (new or 0) - (old or 0)
        return "Message edited (" + (f"+{gap} characters" if gap > 0 else f"{gap} characters".replace("-", "−") if gap < 0 else "rewritten") + ")"
    if f in ("cc", "bcc"):
        label = "Cc" if f == "cc" else "Bcc"
        added = [a for a in new if a not in old]
        removed = [a for a in old if a not in new]
        return "; ".join(filter(None, [f"Added {label}: {', '.join(added)}" if added else "", f"Removed {label}: {', '.join(removed)}" if removed else ""]))
    if f == "items":
        if c.get("edited"):
            return f"Price table: a row was edited ({new} row{'s' if new != 1 else ''})"
        return f"Price table: {old} row{'s' if old != 1 else ''} → {new} row{'s' if new != 1 else ''}"
    label = SHORT.get(f, f)
    if f == "kind":
        old, new = KINDS.get(old, old), KINDS.get(new, new)
    if f == "service_mode":
        old, new = {"fixed": "fixed amount", "percent": "percentage"}.get(old, old), {"fixed": "fixed amount", "percent": "percentage"}.get(new, new)
    if not old:
        return f'{label} set to "{new}"'
    if not new:
        return f'{label} cleared (was "{old}")'
    return f'{label}: "{old}" → "{new}"'


def who(user):
    if user is None:
        return "", ""
    return (getattr(user, "full_name", "") or user.username or "").strip(), (getattr(user, "designation", "") or "").strip()


def record_edit(draft, user, changes, now=None):
    """Write the history line (or fold the changes into the person's last one) and stamp the draft."""
    if not changes:
        return None
    now = now or timezone.now()
    name, title = who(user)
    last = draft.edits.first()
    if last and last.user_id == (user.pk if user else None) and now - last.at <= MERGE_WINDOW and not any(c["f"] == "created" for c in last.changes):
        last.changes = merge(last.changes, changes)
        last.saves += 1
        last.at = now
        last.user_name, last.user_title = name, title
        last.save()
        edit = last
    else:
        edit = DraftEdit.objects.create(draft=draft, user=user, user_name=name, user_title=title, at=now, changes=changes)
    draft.updated_at = now
    draft.updated_by = user
    draft.save(update_fields=["updated_at", "updated_by"])
    return edit


def carry_over(draft, sent, user, now=None):
    """The email has just been sent. Whatever was recorded while it was a draft moves to the sent email (so 'updated at' and
    'updated by' stay), the draft row is removed, and sending itself becomes the newest line. An email sent without a
    draft still gets that one line, so every email says who sent it."""
    now = now or timezone.now()
    if draft is not None:
        DraftEdit.objects.filter(draft=draft).update(draft=sent)
        sent.created_by = draft.created_by or user
        draft.delete()
    else:
        sent.created_by = user
    name, title = who(user)
    DraftEdit.objects.create(draft=sent, user=user, user_name=name, user_title=title, at=now, changes=[{"f": "sent"}])
    sent.updated_at = now
    sent.updated_by = user
    sent.save(update_fields=["created_by", "updated_at", "updated_by"])
