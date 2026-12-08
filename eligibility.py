#!/usr/bin/env python3
"""Deterministic Gmail thread eligibility for follow-up nudges.

One question is answered here: may we send a nudge on this outreach thread?
The answer is computed from Gmail headers with fixed rules. No model is used for
eligibility or for outcome classification.

The old code selected [Gmail]/Sent Mail and then searched the *selected* mailbox for
replies, so an Inbox reply was invisible and a nudge could land on top of an answer.
Everything here selects [Gmail]/All Mail, which holds Sent, Inbox and Spam, and inspects
the thread by Gmail's own thread id (X-GM-THRID).

Fail closed. Only proven silence is eligible; every other signal, and every lookup
failure, blocks the send.
"""
import datetime as dt
import email as emaillib
import re
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

ALL_MAIL = '"[Gmail]/All Mail"'

# Caps keep a single check cheap and bound how much mail we touch.
MAX_THREAD_MESSAGES = 60
MAX_CROSS_THREAD_IDS = 60
MAX_NDR_IDS = 40
NDR_BODY_LIMIT = 8000
BODY_SNIPPET_LIMIT = 1200
SUBJECT_DISPLAY_LIMIT = 120

STATUS_ELIGIBLE = "eligible"
STATUS_INELIGIBLE = "ineligible"
STATUS_ERROR = "error"

# Why the thread is (not) nudgeable. Stable codes; safe to persist and to log.
REASON_SILENT = "silent"
REASON_EXTERNAL_REPLY = "external_reply"
REASON_AUTO_REPLY = "auto_reply"
REASON_BOUNCE = "bounce"
REASON_LATER_OUTBOUND_SAME_THREAD = "later_outbound_same_thread"
REASON_LATER_OUTBOUND_OTHER_THREAD = "later_outbound_other_thread"
REASON_LATER_INBOUND_OTHER_THREAD = "later_inbound_other_thread"
REASON_INVALID_RECIPIENT = "invalid_recipient"
REASON_LOOKUP_ERROR = "lookup_error"
REASON_MISSING_METADATA = "missing_metadata"
REASON_ALREADY_FOLLOWED_UP = "already_followed_up"
REASON_WINDOW_NOT_ELAPSED = "window_not_elapsed"

# What the other side appears to have said. Display only: any external activity is
# ineligible regardless of which label it gets.
OUTCOME_ACCEPTED = "accepted"
OUTCOME_REJECTED = "rejected"
OUTCOME_ACTION_REQUESTED = "action_requested"
OUTCOME_ACKNOWLEDGEMENT = "acknowledgement"
OUTCOME_HUMAN_REPLY = "human_reply"
OUTCOME_UNKNOWN_ACTIVITY = "unknown_activity"
OUTCOME_BOUNCED = "bounced"
OUTCOME_SILENCE = "silence"
OUTCOME_NOT_EVALUATED = "not_evaluated"

OUTCOME_LABELS = {
    OUTCOME_ACCEPTED: "accepted / selected / booked",
    OUTCOME_REJECTED: "rejected / declined",
    OUTCOME_ACTION_REQUESTED: "action requested",
    OUTCOME_ACKNOWLEDGEMENT: "acknowledgement / auto-reply",
    OUTCOME_HUMAN_REPLY: "human reply",
    OUTCOME_UNKNOWN_ACTIVITY: "unknown activity",
    OUTCOME_BOUNCED: "bounced / undeliverable",
    OUTCOME_SILENCE: "no reply",
    OUTCOME_NOT_EVALUATED: "not evaluated",
}

HEADER_FIELDS = ("FROM", "TO", "SUBJECT", "DATE", "MESSAGE-ID", "CONTENT-TYPE",
                 "AUTO-SUBMITTED", "X-AUTOREPLY", "X-AUTORESPOND", "X-AUTOREPLY-FROM",
                 "X-AUTO-RESPONSE-SUPPRESS", "PRECEDENCE", "RETURN-PATH")
THRID_RE = re.compile(rb"X-GM-THRID (\d+)")

_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)
# A trailing backslash is the one we actually shipped into pending.json, but anything that
# could break out of an SMTP header or an IMAP search string is rejected the same way.
_FORBIDDEN_CHARS = set("\\\"'<>,;:()[]{} \t\r\n")

_BOUNCE_SENDERS = ("mailer-daemon", "postmaster", "mail-delivery", "maildelivery")
_BOUNCE_SUBJECTS = ("delivery status notification (failure)", "undeliverable",
                    "undelivered mail returned to sender", "delivery has failed",
                    "returned mail", "mail delivery failed", "delivery failure",
                    "address not found", "message not delivered")
_NDR_BODY_MARKERS = ("not found", "does not exist", "no such user", "user unknown",
                     "undeliver", "550", "5.1.1", "permanent error", "delivery failed")

_AUTO_SUBJECTS = ("automatic reply", "auto-reply", "autoreply", "out of office",
                  "out-of-office", "auto response", "automated response",
                  "thank you for your submission", "we received your",
                  "your message has been received", "ticket received", "case received")
_ACCEPT_STRONG = ("congratulations", "you have been selected", "you've been selected",
                  "you were selected", "selected as a judge", "selected to judge",
                  "we'd love to have you", "we would love to have you",
                  "happy to have you", "welcome aboard", "you're confirmed",
                  "you are confirmed", "booking confirmed", "glad to have you")
_REJECT = ("unfortunately", "we regret", "regret to inform", "not moving forward",
           "not a fit", "not the right fit", "decline", "declined", "declining",
           "we have filled", "already filled", "no longer accepting", "we'll pass",
           "we will pass", "unable to accommodate", "not able to accommodate",
           "will not be moving", "not selected")
_ACCEPT_WEAK = ("accepted", "approved", "let's schedule", "lets schedule",
                "calendar invite", "scheduling link", "book a time", "confirmed",
                "see you then", "added you")
_ACTION = ("could you", "can you", "please send", "please provide", "please fill",
           "please complete", "please share", "would you be able", "send over",
           "fill out", "let us know", "we need", "next steps", "a few questions",
           "what time", "are you available")


def validate_recipient(addr):
    """True only for a single, plainly well-formed address we would hand to SMTP.

    The string is judged exactly as stored. Surrounding whitespace is a rejection, not
    something to clean up, so a stray newline cannot smuggle an extra SMTP header through.
    """
    if not isinstance(addr, str):
        return False
    a = addr
    if not a or len(a) > 254 or a.count("@") != 1:
        return False
    for c in a:
        if c in _FORBIDDEN_CHARS or ord(c) < 32 or ord(c) == 127:
            return False
    if not _EMAIL_RE.match(a):
        return False
    local, domain = a.split("@")
    if len(local) > 64 or ".." in domain:
        return False
    tld = domain.rsplit(".", 1)[1]
    return len(tld) >= 2 and tld.isalpha()


def _dec(s):
    try:
        return str(make_header(decode_header(s or "")))
    except Exception:
        return s or ""


def safe_line(s, limit=SUBJECT_DISPLAY_LIMIT):
    """Collapse to one short printable line. Used for anything shown on a Slack card."""
    t = re.sub(r"[\x00-\x1f\x7f]+", " ", (s or "")).strip()
    t = re.sub(r"\s+", " ", t)
    return t[:limit]


def _utc(d):
    if d is None:
        return None
    return d.replace(tzinfo=dt.timezone.utc) if d.tzinfo is None else d.astimezone(dt.timezone.utc)


def _parse_date(raw):
    try:
        return _utc(parsedate_to_datetime(raw))
    except Exception:
        return None


def fetch_payload(data):
    """(prefix, raw) from an IMAP FETCH response, or (b"", b"") if it carried no literal."""
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2:
            return item[0] or b"", item[1] or b""
    return b"", b""


def _ids(M, query):
    typ, data = M.search(None, query)
    if typ != "OK":
        raise LookupError("IMAP search %s returned %s" % (query, typ))
    return data[0].split() if data and data[0] else []


def _record(M, uid):
    """Header-only view of one message. No body is read here."""
    spec = "(X-GM-THRID BODY.PEEK[HEADER.FIELDS (%s)])" % " ".join(HEADER_FIELDS)
    typ, data = M.fetch(uid, spec)
    if typ != "OK":
        raise LookupError("IMAP fetch returned %s" % typ)
    prefix, raw = fetch_payload(data)
    if not raw:
        return None
    hdr = emaillib.message_from_bytes(raw)
    m = THRID_RE.search(prefix)
    return {
        "uid": uid,
        "thrid": m.group(1).decode() if m else "",
        "from": parseaddr(hdr.get("From", ""))[1].lower(),
        "to": parseaddr(hdr.get("To", ""))[1].lower(),
        "subject": _dec(hdr.get("Subject", "")),
        "date": _parse_date(hdr.get("Date", "")),
        "msgid": (hdr.get("Message-ID", "") or "").strip(),
        "content_type": (hdr.get("Content-Type", "") or "").lower(),
        "return_path": parseaddr(hdr.get("Return-Path", ""))[1].lower(),
        "auto_submitted": (hdr.get("Auto-Submitted", "") or "").lower(),
        "precedence": (hdr.get("Precedence", "") or "").lower(),
        "autoreply": any(hdr.get(h) for h in ("X-Autoreply", "X-Autorespond",
                                              "X-Autoreply-From",
                                              "X-Auto-Response-Suppress")),
    }


def _text_snippet(M, uid, limit=BODY_SNIPPET_LIMIT):
    """A capped slice of one in-thread reply, used only to pick a display label.

    Never returned, never logged, never persisted. A failure here is harmless: the reply
    falls back to the generic 'human reply' label and stays ineligible either way.
    """
    try:
        typ, data = M.fetch(uid, "(BODY.PEEK[TEXT]<0.%d>)" % limit)
        if typ != "OK":
            return ""
        return fetch_payload(data)[1].decode("utf-8", errors="ignore")[:limit].lower()
    except Exception:
        return ""


def _is_bounce(rec):
    frm = rec["from"] or rec["return_path"]
    subj = (rec["subject"] or "").lower()
    if any(s in frm for s in _BOUNCE_SENDERS):
        return True
    if "report-type=delivery-status" in rec["content_type"]:
        return True
    return any(s in subj for s in _BOUNCE_SUBJECTS)


def _is_auto(rec):
    if rec["autoreply"]:
        return True
    if rec["auto_submitted"] and rec["auto_submitted"].strip() != "no":
        return True
    if rec["precedence"].strip() in ("auto_reply", "bulk", "junk", "list"):
        return True
    subj = (rec["subject"] or "").lower()
    return any(s in subj for s in _AUTO_SUBJECTS)


def classify_outcome(rec, snippet=""):
    """Fixed-order keyword rules over subject plus a capped reply snippet. Display only."""
    if _is_bounce(rec):
        return OUTCOME_BOUNCED
    if _is_auto(rec):
        return OUTCOME_ACKNOWLEDGEMENT
    text = ((rec["subject"] or "") + "\n" + (snippet or "")).lower()
    for words, outcome in ((_ACCEPT_STRONG, OUTCOME_ACCEPTED),
                           (_REJECT, OUTCOME_REJECTED),
                           (_ACCEPT_WEAK, OUTCOME_ACCEPTED),
                           (_ACTION, OUTCOME_ACTION_REQUESTED)):
        if any(w in text for w in words):
            return outcome
    return OUTCOME_HUMAN_REPLY


def _result(status, reason, summary, outcome=OUTCOME_NOT_EVALUATED, counts=None,
            latest_external=None, now=None):
    return {
        "status": status,
        "eligible": status == STATUS_ELIGIBLE,
        "reason": reason,
        "outcome": outcome,
        "outcome_label": OUTCOME_LABELS.get(outcome, outcome),
        "counts": counts or {"thread_total": 0, "outbound": 0, "external": 0,
                             "external_after_outreach": 0},
        "latest_external": latest_external,
        "summary": summary,
        "checked_at": (now or dt.datetime.now(dt.timezone.utc)).isoformat(),
    }


def _external_view(rec, kind, outcome):
    return {
        "from": rec["from"],
        "date": rec["date"].isoformat() if rec["date"] else None,
        "subject": safe_line(rec["subject"]),
        "kind": kind,
        "outcome": outcome,
    }


def _after(rec, sent_at):
    """True if this message plausibly came after the outreach.

    An unparseable Date counts as 'after' so a malformed header cannot hide a reply.
    """
    return rec["date"] is None or rec["date"] > sent_at


def check_thread_eligibility(M, thrid, recipient, msgid, sent_at, me,
                             followup_days=7, now=None, already_followed_up=False):
    """Decide whether one outreach thread may receive a nudge.

    `M` is a logged-in IMAP connection; this selects [Gmail]/All Mail on it. Returns the
    structured result described in the module docstring. Never raises for mail problems:
    a lookup failure comes back as status 'error' with eligible False.
    """
    now = _utc(now) or dt.datetime.now(dt.timezone.utc)
    me = (me or "").strip().lower()
    recipient = recipient or ""
    sent_at = _utc(sent_at)

    if already_followed_up:
        return _result(STATUS_INELIGIBLE, REASON_ALREADY_FOLLOWED_UP,
                       "already nudged once; one nudge per thread", now=now)
    if not me or not str(thrid or "").isdigit() or not msgid or sent_at is None:
        return _result(STATUS_INELIGIBLE, REASON_MISSING_METADATA,
                       "missing thread id, message-id, sender or sent date", now=now)
    # Both addresses are interpolated into IMAP search strings below, so neither may carry
    # a quote or a space.
    if not validate_recipient(me):
        return _result(STATUS_INELIGIBLE, REASON_MISSING_METADATA,
                       "configured sender address is not a valid single address", now=now)
    if not validate_recipient(recipient):
        return _result(STATUS_INELIGIBLE, REASON_INVALID_RECIPIENT,
                       "recipient address is not a valid single address", now=now)
    if now - sent_at < dt.timedelta(days=followup_days):
        age = (now - sent_at).days
        return _result(STATUS_INELIGIBLE, REASON_WINDOW_NOT_ELAPSED,
                       "sent %d day(s) ago, inside the %d-day window" % (age, followup_days),
                       now=now)

    recipient_l = recipient.lower()
    thrid = str(thrid)
    try:
        typ, _ = M.select(ALL_MAIL, readonly=True)
        if typ != "OK":
            raise LookupError("could not select %s (%s)" % (ALL_MAIL, typ))
        thread = []
        for uid in _ids(M, "X-GM-THRID %s" % thrid)[:MAX_THREAD_MESSAGES]:
            rec = _record(M, uid)
            if rec:
                thread.append(rec)
    except Exception as e:
        return _result(STATUS_ERROR, REASON_LOOKUP_ERROR,
                       "Gmail lookup failed (%s: %s)" % (type(e).__name__, safe_line(str(e))),
                       now=now)

    if not thread:
        return _result(STATUS_ERROR, REASON_LOOKUP_ERROR,
                       "thread %s returned no messages" % thrid, now=now)

    outbound = [r for r in thread if r["from"] == me]
    external = [r for r in thread if r["from"] and r["from"] != me]
    external_after = [r for r in external if _after(r, sent_at)]
    counts = {"thread_total": len(thread), "outbound": len(outbound),
              "external": len(external), "external_after_outreach": len(external_after)}

    def done(reason, summary, outcome, latest=None):
        return _result(STATUS_INELIGIBLE, reason, summary, outcome=outcome,
                       counts=counts, latest_external=latest, now=now)

    bounces = [r for r in thread if _is_bounce(r)]
    if bounces:
        rec = max(bounces, key=lambda r: r["date"] or now)
        return done(REASON_BOUNCE, "bounce/undeliverable in the thread for %s" % recipient_l,
                    OUTCOME_BOUNCED, _external_view(rec, "thread", OUTCOME_BOUNCED))

    if external_after:
        rec = max(external_after, key=lambda r: r["date"] or now)
        outcome = classify_outcome(rec, _text_snippet(M, rec["uid"]))
        reason = REASON_AUTO_REPLY if outcome == OUTCOME_ACKNOWLEDGEMENT else REASON_EXTERNAL_REPLY
        when = rec["date"].date().isoformat() if rec["date"] else "unknown date"
        return done(reason, "%s from %s on %s" % (OUTCOME_LABELS[outcome], rec["from"], when),
                    outcome, _external_view(rec, "thread", outcome))

    later_mine = [r for r in outbound
                  if r["msgid"] != msgid and r["date"] and r["date"] > sent_at]
    if later_mine:
        rec = max(later_mine, key=lambda r: r["date"])
        return done(REASON_LATER_OUTBOUND_SAME_THREAD,
                    "you already sent a later message in this thread on %s"
                    % rec["date"].date().isoformat(), OUTCOME_NOT_EVALUATED)

    try:
        since = sent_at.strftime("%d-%b-%Y")
        if _recipient_bounced(M, recipient_l, since):
            return done(REASON_BOUNCE, "delivery failure on file for %s" % recipient_l,
                        OUTCOME_BOUNCED)

        newer_sent = _cross_thread(M, '(FROM "%s" TO "%s" SINCE %s)' % (me, recipient_l, since),
                                   thrid, sent_at, sender=me)
        if newer_sent:
            return done(REASON_LATER_OUTBOUND_OTHER_THREAD,
                        "you emailed %s again on %s in another thread"
                        % (recipient_l, newer_sent["date"].date().isoformat()),
                        OUTCOME_NOT_EVALUATED)

        newer_in = _cross_thread(M, '(FROM "%s" SINCE %s)' % (recipient_l, since),
                                 thrid, sent_at, sender=recipient_l)
        if newer_in:
            return done(REASON_LATER_INBOUND_OTHER_THREAD,
                        "%s emailed you on %s in another thread"
                        % (recipient_l, newer_in["date"].date().isoformat()),
                        OUTCOME_UNKNOWN_ACTIVITY,
                        _external_view(newer_in, "other_thread", OUTCOME_UNKNOWN_ACTIVITY))
    except Exception as e:
        return _result(STATUS_ERROR, REASON_LOOKUP_ERROR,
                       "Gmail lookup failed (%s: %s)" % (type(e).__name__, safe_line(str(e))),
                       counts=counts, now=now)

    return _result(STATUS_ELIGIBLE, REASON_SILENT,
                   "no reply in %d day(s); %d message(s) in thread, none external"
                   % ((now - sent_at).days, counts["thread_total"]),
                   outcome=OUTCOME_SILENCE, counts=counts, now=now)


def _cross_thread(M, query, thrid, sent_at, sender):
    """Newest message matching `query` that sits outside `thrid` and after `sent_at`."""
    hits = []
    for uid in _ids(M, query)[-MAX_CROSS_THREAD_IDS:]:
        rec = _record(M, uid)
        if not rec or rec["thrid"] == thrid or rec["from"] != sender:
            continue
        if rec["date"] and rec["date"] > sent_at:
            hits.append(rec)
    return max(hits, key=lambda r: r["date"]) if hits else None


def _recipient_bounced(M, recipient_l, since):
    """True if a delivery-failure naming this recipient exists anywhere in All Mail.

    Gmail often files the NDR in its own thread, so the thread scan alone misses it. Only
    mailer-daemon mail is opened, and only a capped head of it.
    """
    for uid in _ids(M, '(FROM "mailer-daemon" SINCE %s)' % since)[-MAX_NDR_IDS:]:
        try:
            typ, data = M.fetch(uid, "(BODY.PEEK[]<0.%d>)" % NDR_BODY_LIMIT)
            if typ != "OK":
                continue
            body = fetch_payload(data)[1].decode("utf-8", errors="ignore").lower()
        except Exception:
            continue
        if recipient_l in body and any(k in body for k in _NDR_BODY_MARKERS):
            return True
    return False
