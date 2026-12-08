#!/usr/bin/env python3
"""followup-tracker poller: on a ✅ reaction, send the drafted nudge as a THREADED reply on the
original outreach thread (In-Reply-To + References), from the user's Gmail. Approve-then-send.

A card can sit in Slack for days, and the recipient can answer in the meantime. So the ✅ is
not the decision, it is the request: the moment a reaction is seen, Gmail is re-checked and
only a thread still confirmed silent is sent. A failed or negative recheck cancels the card
instead of sending it.

Stale cards from before this check existed are handled by `--revalidate`, which also runs
once at startup. It backs pending.json up before its first write and never touches
nudged.json, so one-nudge-per-thread history stays intact.
"""
import argparse
import datetime as dt
import json
import logging
import smtplib
import ssl
import time
from email.message import EmailMessage
from pathlib import Path

import requests
import yaml

import eligibility
import tracker

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("followup-poller")
HERE = Path(__file__).resolve().parent
CONF = HERE / "config.yaml"
PENDING = HERE / "data" / "pending.json"
API = "https://slack.com/api"
APPROVE = {"white_check_mark", "heavy_check_mark", "+1"}
SIG = ("\n\nBest,\nShubham Kumbhalkar\n(312) 687-0118 | "
       "https://www.linkedin.com/in/shubham-kumbhalkar/")

_backed_up = False


def _load(p, d):
    try:
        return json.loads(p.read_text())
    except Exception:
        return d


def _save(p, o):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(o, indent=2))


def backup_pending():
    """Copy pending.json aside once per process, before anything mutates it."""
    global _backed_up
    if _backed_up or not PENDING.exists():
        _backed_up = True
        return None
    stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    dest = PENDING.with_suffix(".json.%s.bak" % stamp)
    dest.write_text(PENDING.read_text())
    _backed_up = True
    logger.info("backed up pending.json to %s", dest.name)
    return dest


def _slack_reply(tok, ch, ts, text):
    if not (tok and ch):
        logger.info("slack not configured; would reply on %s: %s", ts, text)
        return
    try:
        requests.post(f"{API}/chat.postMessage", headers={"Authorization": "Bearer " + tok},
                      json={"channel": ch, "thread_ts": ts, "text": text}, timeout=10)
    except Exception as e:
        logger.warning("slack reply failed: %s", e)


def recheck(cfg, item):
    """Fresh Gmail verdict for a queued card. Never raises; a failure is an error verdict."""
    try:
        return tracker.recheck(cfg, item)
    except Exception as e:
        return {"status": eligibility.STATUS_ERROR, "eligible": False,
                "reason": eligibility.REASON_LOOKUP_ERROR,
                "outcome": eligibility.OUTCOME_NOT_EVALUATED,
                "outcome_label": "not evaluated",
                "counts": {}, "latest_external": None,
                "summary": "Gmail recheck failed (%s: %s)" % (type(e).__name__,
                                                              eligibility.safe_line(str(e))),
                "checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}


def send_reply(cfg, item):
    frm = cfg["gmail"]["from"]
    to = item.get("to") or ""
    if not eligibility.validate_recipient(to):
        raise ValueError("refusing to send: invalid recipient address")
    pw = "".join(Path(cfg["gmail"]["app_password_file"]).expanduser().read_text().split())
    m = EmailMessage()
    m["From"] = frm
    m["To"] = to
    subj = item["subject"]
    m["Subject"] = subj if subj.lower().startswith("re:") else "Re: " + subj
    if item.get("msgid"):
        m["In-Reply-To"] = item["msgid"]
        m["References"] = item["msgid"]
    m.set_content((item.get("nudge", "").strip() or "Just following up on my note below.") + SIG)
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=30) as s:
        s.login(frm, pw)
        s.send_message(m)


def poll_once(cfg, tok, ch):
    pending = _load(PENDING, {})
    if not pending:
        return
    hist = requests.get(f"{API}/conversations.history", headers={"Authorization": "Bearer " + tok},
                        params={"channel": ch, "limit": 50}, timeout=15).json()
    by_ts = {m.get("ts"): m for m in hist.get("messages", [])}
    done = []
    for ts, item in list(pending.items()):
        msg = by_ts.get(ts)
        if not msg:
            continue
        if not any(r.get("name") in APPROVE for r in msg.get("reactions", [])):
            continue

        verdict = recheck(cfg, item)
        if not verdict["eligible"]:
            _slack_reply(tok, ch, ts,
                         f"\U0001f6ab Not sent to {item['to']} \u2014 Gmail recheck says "
                         f"{verdict['reason']}: {verdict['summary']}. "
                         "This card is closed; the \u2705 is no longer actionable.")
            logger.info("cancelled %s (%s): %s", item.get("to"), verdict["reason"],
                        verdict["summary"])
            done.append(ts)
            continue

        try:
            send_reply(cfg, item)
            _slack_reply(tok, ch, ts, f"\u2705 Follow-up sent to {item['to']}.")
            logger.info("sent follow-up to %s", item["to"])
        except Exception as e:
            _slack_reply(tok, ch, ts, f"\u26a0\ufe0f Send failed: {str(e)[:200]}")
            logger.warning("send failed %s: %s", item["to"], e)
        done.append(ts)

    if done:
        backup_pending()
        for ts in done:
            pending.pop(ts, None)
        _save(PENDING, pending)


def revalidate_pending(cfg, tok="", ch=""):
    """Re-check every queued card against Gmail and drop the ones that can no longer send.

    A definite 'ineligible' verdict removes the card. A lookup error leaves it queued and
    logs a warning: the pre-send recheck in `poll_once` still gates the actual send, so a
    transient Gmail problem must not silently empty the queue. nudged.json is untouched.
    """
    pending = _load(PENDING, {})
    if not pending:
        logger.info("revalidate: nothing pending")
        return {"checked": 0, "removed": 0, "kept": 0, "errors": 0}
    removed, errors, total = [], 0, len(pending)
    for ts, item in list(pending.items()):
        verdict = recheck(cfg, item)
        if verdict["eligible"]:
            continue
        if verdict["status"] == eligibility.STATUS_ERROR:
            errors += 1
            logger.warning("revalidate: keeping %s, recheck failed: %s",
                           item.get("to"), verdict["summary"])
            continue
        _slack_reply(tok, ch, ts,
                     f"\U0001f6ab Stale card for {item.get('to')} \u2014 {verdict['reason']}: "
                     f"{verdict['summary']}. The \u2705 is no longer actionable; "
                     "this follow-up will not be sent.")
        logger.info("revalidate: removing %s (%s): %s", item.get("to"), verdict["reason"],
                    verdict["summary"])
        removed.append(ts)
    if removed:
        backup_pending()
        for ts in removed:
            pending.pop(ts, None)
        _save(PENDING, pending)
    stats = {"checked": total, "removed": len(removed),
             "kept": total - len(removed), "errors": errors}
    logger.info("revalidate: checked %d, removed %d, kept %d, errors %d",
                stats["checked"], stats["removed"], stats["kept"], stats["errors"])
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="followup")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--revalidate", action="store_true",
                    help="revalidate pending.json against Gmail and exit")
    ap.add_argument("--no-revalidate", action="store_true",
                    help="skip the startup revalidation pass")
    args = ap.parse_args()
    cfg = yaml.safe_load(CONF.read_text())
    tok = Path(cfg["slack"]["token_file"]).expanduser().read_text().strip()
    ch = cfg["slack"]["channel_id"]
    if not ch:
        logger.error("channel_id not set"); return

    if args.revalidate:
        revalidate_pending(cfg, tok, ch)
        return
    if not args.no_revalidate and cfg["slack"].get("revalidate_on_start", True):
        try:
            revalidate_pending(cfg, tok, ch)
        except Exception as e:
            logger.warning("startup revalidate failed: %s", e)

    interval = cfg["slack"].get("poll_interval", 90)
    logger.info("followup poller up (every %ss)", interval)
    while True:
        try:
            poll_once(cfg, tok, ch)
        except Exception as e:
            logger.warning("poll error: %s", e)
        if args.once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    main()
