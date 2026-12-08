#!/usr/bin/env python3
"""followup-tracker runner: find due outreach, draft nudges, post to #followups for approval.

Only threads that Gmail confirms are still silent get a card, and only a card for such a
thread carries the ✅ send instruction. Anything else is reported and dropped: it never
reaches pending.json or nudged.json, so no emoji can ever send it.

Usage:
  python3 run.py --dry-run   # show every candidate with its Gmail verdict, post nothing
  python3 run.py             # post nudge cards for eligible threads only
"""
import argparse
import json
import logging
from pathlib import Path

import requests
import yaml

import tracker

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("followup-run")
HERE = Path(__file__).resolve().parent
CONF = HERE / "config.yaml"
NUDGED = HERE / "data" / "nudged.json"      # thread ids already surfaced (no nagging)
PENDING = HERE / "data" / "pending.json"    # ts -> item, for the approve-then-send poller
API = "https://slack.com/api"


def _load(p, d):
    try:
        return json.loads(p.read_text())
    except Exception:
        return d


def _save(p, o):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(o, indent=2))


def build_card(it, nudge=""):
    v = it["eligibility"]
    card = (f"\U0001f514 *Follow-up due \u2014 no reply in {it['days']} days*\n"
            f"*{it['subject']}*\n"
            f"\U0001f4e7 to: {it['to']}  \u00b7  sent {it['sent']}\n"
            f"\U0001f50e Gmail check: {v['summary']}\n")
    if nudge:
        card += "\u270d\ufe0f *Draft nudge:*\n> " + nudge.replace("\n", "\n> ") + "\n"
    if v["eligible"]:
        card += "React \u2705 to send this as a reply on the original thread."
    else:
        card += (f"\u26d4 Not eligible ({v['reason']}) \u2014 this card carries no send "
                 f"instruction. Outcome: {v['outcome_label']}.")
    return card


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="print every candidate with its Gmail verdict; write and post nothing")
    args = ap.parse_args()
    cfg = yaml.safe_load(CONF.read_text())

    nudged = set(_load(NUDGED, []))
    one_per_thread = cfg.get("one_nudge_per_thread", True)
    items = tracker.evaluate_candidates(cfg, already_nudged=nudged if one_per_thread else None)
    due = [it for it in items if it["eligibility"]["eligible"]]
    logger.info("%d candidate(s); %d eligible after the Gmail check (%d-day window)",
                len(items), len(due), cfg.get("followup_days", 7))

    if args.dry_run:
        for it in items:
            print("\n" + "-" * 70 + "\n" + build_card(it))
        return

    due = due[:cfg.get("max_per_run", 6)]
    if not due:
        logger.info("nothing eligible to nudge"); return

    tok = Path(cfg["slack"]["token_file"]).expanduser().read_text().strip()
    ch = cfg["slack"].get("channel_id", "")
    pending = _load(PENDING, {})
    posted = 0

    for it in due:
        nudge = tracker.draft_nudge(cfg, it)
        if not (tok and ch):
            logger.warning("slack token/channel missing"); break
        r = requests.post(f"{API}/chat.postMessage", headers={"Authorization": "Bearer " + tok},
                          json={"channel": ch, "text": build_card(it, nudge),
                                "unfurl_links": False}, timeout=15).json()
        if r.get("ok"):
            nudged.add(it["thrid"])
            pending[r["ts"]] = {**it, "nudge": nudge}
            posted += 1
        else:
            logger.warning("post failed: %s", r.get("error"))

    if posted:
        _save(NUDGED, sorted(nudged))
        _save(PENDING, pending)
    logger.info("posted %d nudge card(s); awaiting approval", posted)


if __name__ == "__main__":
    main()
