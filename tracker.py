#!/usr/bin/env python3
"""followup-tracker core: find outreach emails you sent that got no reply and are past the
follow-up window, and draft a short threaded nudge for each (approve-then-send).

Two passes, and the split matters. The first pass reads [Gmail]/Sent Mail only to enumerate
candidate outreach threads. The second pass hands each candidate to
`eligibility.check_thread_eligibility`, which selects [Gmail]/All Mail and inspects the
thread by X-GM-THRID. Searching while Sent was selected is what used to hide Inbox replies.

`find_due` returns eligible threads only. Everything else is reported but never queued.
"""
import datetime as dt
import email as emaillib
import imaplib
import logging
import re
import subprocess
from email.utils import parseaddr, parsedate_to_datetime
from email.header import decode_header, make_header
from pathlib import Path

import eligibility

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("followup")

SENT_MAIL = '"[Gmail]/Sent Mail"'


def _dec(s):
    try:
        return str(make_header(decode_header(s or "")))
    except Exception:
        return s or ""


def imap_login(cfg):
    pw = "".join(Path(cfg["gmail"]["app_password_file"]).expanduser().read_text().split())
    M = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    M.login(cfg["gmail"]["from"], pw)
    return M


def _is_outreach(cfg, to_addr, subject):
    a = (to_addr or "").lower()
    s = (subject or "").lower()
    if any(a == x.lower() for x in cfg.get("exclude_addresses", [])):
        return False
    if any(d.lower() in a for d in cfg.get("exclude_domains", [])):
        return False
    if any(a == x.lower() for x in cfg.get("always_track", [])):
        return True
    return any(k.lower() in s for k in cfg.get("outreach_subject_keywords", []))


def scan_sent(cfg, M, now=None):
    """Newest sent message per thread that looks like trackable outreach.

    Reads headers from [Gmail]/Sent Mail only. No reply or bounce decision is made here.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    typ, _ = M.select(SENT_MAIL, readonly=True)
    if typ != "OK":
        raise LookupError("could not select %s (%s)" % (SENT_MAIL, typ))
    since = (now.date() - dt.timedelta(days=cfg.get("lookback_days", 45))).strftime("%d-%b-%Y")
    typ, data = M.search(None, "(SINCE %s)" % since)
    ids = data[0].split() if typ == "OK" and data and data[0] else []

    candidates, seen = [], set()
    for i in reversed(ids):  # newest first, so the per-thread winner is the latest send
        typ, d = M.fetch(i, "(X-GM-THRID BODY.PEEK[HEADER.FIELDS (TO SUBJECT DATE MESSAGE-ID)])")
        if typ != "OK" or not d or not d[0]:
            continue
        prefix, raw = eligibility.fetch_payload(d)
        mt = re.search(r"X-GM-THRID (\d+)", prefix.decode(errors="ignore"))
        thrid = mt.group(1) if mt else ""
        if not thrid or thrid in seen or not raw:
            continue
        seen.add(thrid)
        hdr = emaillib.message_from_bytes(raw)
        to_addr = parseaddr(hdr.get("To", ""))[1]
        subject = _dec(hdr.get("Subject", ""))
        try:
            sent_dt = parsedate_to_datetime(hdr.get("Date", ""))
        except Exception:
            continue
        if sent_dt is None:
            continue
        if sent_dt.tzinfo is None:
            sent_dt = sent_dt.replace(tzinfo=dt.timezone.utc)
        if not _is_outreach(cfg, to_addr, subject):
            continue
        candidates.append({"thrid": thrid, "to": to_addr, "subject": subject,
                           "msgid": (hdr.get("Message-ID", "") or "").strip(),
                           "sent": sent_dt.date().isoformat(),
                           "sent_at": sent_dt.isoformat(),
                           "days": (now - sent_dt).days})
    return candidates


def evaluate_candidates(cfg, already_nudged=None, imap=None, now=None):
    """Every outreach candidate with its Gmail eligibility attached.

    Returns items in scan order. Each carries `eligibility` (the structured result),
    `eligibility_checked_at` and `thread_summary`. Callers must honour `eligible`.
    """
    me = cfg["gmail"]["from"]
    nudged = set(already_nudged or ())
    now = now or dt.datetime.now(dt.timezone.utc)
    M = imap or imap_login(cfg)
    owns = imap is None
    try:
        candidates = scan_sent(cfg, M, now=now)
        out = []
        for it in candidates:
            sent_at = dt.datetime.fromisoformat(it["sent_at"])
            verdict = eligibility.check_thread_eligibility(
                M, thrid=it["thrid"], recipient=it["to"], msgid=it["msgid"],
                sent_at=sent_at, me=me, followup_days=cfg.get("followup_days", 7),
                now=now, already_followed_up=it["thrid"] in nudged)
            out.append({**it, "eligibility": verdict,
                        "eligibility_checked_at": verdict["checked_at"],
                        "thread_summary": verdict["summary"]})
        return out
    finally:
        if owns:
            try:
                M.logout()
            except Exception:
                pass


def find_due(cfg, already_nudged=None, imap=None, now=None):
    """Outreach threads that are past the window, verified silent, and safe to nudge."""
    items = evaluate_candidates(cfg, already_nudged=already_nudged, imap=imap, now=now)
    for it in items:
        v = it["eligibility"]
        if not v["eligible"]:
            logger.info("skip %s (%s): %s", it["to"], v["reason"], v["summary"])
    return [it for it in items if it["eligibility"]["eligible"]]


def recheck(cfg, item, imap=None, now=None):
    """Re-run eligibility for an already-queued item, straight from Gmail.

    Used right before SMTP. `already_followed_up` is deliberately False here: being queued
    means a card was surfaced, not that a nudge was sent. A nudge that did go out shows up
    as a later outbound message in the thread, which blocks the send on its own.
    """
    me = cfg["gmail"]["from"]
    sent_at = item.get("sent_at") or item.get("sent")
    try:
        parsed = dt.datetime.fromisoformat(sent_at) if sent_at else None
    except Exception:
        parsed = None
    M = imap or imap_login(cfg)
    owns = imap is None
    try:
        return eligibility.check_thread_eligibility(
            M, thrid=item.get("thrid"), recipient=item.get("to"),
            msgid=item.get("msgid"), sent_at=parsed, me=me,
            followup_days=cfg.get("followup_days", 7), now=now)
    finally:
        if owns:
            try:
                M.logout()
            except Exception:
                pass


def _humanize(cfg):
    try:
        return Path(cfg["humanize_guidelines"]).expanduser().read_text()[:2500]
    except Exception:
        return "No em dashes. Short plain sentences. No AI-tell words. State things directly."


def draft_nudge(cfg, item):
    rules = _humanize(cfg)
    prompt = (
        "I sent an outreach email and got no reply in "
        f"{item['days']} days. Write a brief, polite follow-up that nudges a response. "
        f"The original subject was: '{item['subject']}'.\n"
        "CRITICAL: I am the one who REACHED OUT (applying, pitching myself, or offering to help). "
        "Write from MY perspective as the sender. Do NOT write as the recipient. Never say 'our "
        "listeners', 'our readers', 'our panel', or imply I run their outlet, podcast, or event. "
        "I am asking THEM to consider me.\n"
        "Two to four sentences. Warm, not pushy. One line recalling the original ask, one line of "
        "value, and make it easy to reply yes or no. Do NOT invent any new facts, names, numbers, "
        "or claims not in the original ask. No subject line, no greeting, no sign-off.\n\n"
        f"Writing rules:\n{rules}\n\nReturn ONLY the email body."
    )
    try:
        r = subprocess.run(["kiro-cli", "chat", prompt, "--trust-tools=", "--agent", "gpu-minimal"],
                           capture_output=True, text=True, timeout=cfg["llm"].get("timeout", 90))
        raw = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", r.stdout).replace("\r", "\n")
        body = "\n".join(l for l in raw.split("\n")
                         if not any(k in l for k in ["Thinking", "WARNING", "hooks", "Credits",
                                                     "Model:", "changelog", "⠋", "⠙", "⠹", "⠸", "⠧"])).strip()
        return body
    except Exception as e:
        logger.warning("nudge draft failed: %s", e)
        return ""
