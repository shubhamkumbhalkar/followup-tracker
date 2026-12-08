#!/usr/bin/env python3
"""Deterministic tests for followup-tracker eligibility, carding and sending.

Nothing here touches the network, the real Gmail account, the real Slack workspace or the
real data/ directory. IMAP is a fake that enforces mailbox selection the way Gmail does,
Slack is a stub, SMTP is a stub, and every state file lives in a per-test temp directory.
No credential file is read: the config points at a temp file holding a placeholder.

    python3 -m unittest discover -s tests -v
"""
import datetime as dt
import email.utils
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import eligibility  # noqa: E402
import run as runner  # noqa: E402
import slack_followup  # noqa: E402
import tracker  # noqa: E402

ME = "sender@gmail.com"
THEM = "editor@example.org"
NOW = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.timezone.utc)
SENT_AT = dt.datetime(2026, 11, 5, 9, 0, tzinfo=dt.timezone.utc)
ORIG_MSGID = "<orig-1@mail.gmail.com>"
THRID = "1881069716464166708"
OTHER_THRID = "1899999999999999999"

SENT_BOX = "[Gmail]/Sent Mail"
ALL_BOX = "[Gmail]/All Mail"
INBOX = "INBOX"


class FakeMsg:
    def __init__(self, uid, thrid, mailboxes, frm, to, subject, date,
                 msgid="", body="", extra=None):
        self.uid = str(uid).encode()
        self.thrid = str(thrid)
        self.mailboxes = set(mailboxes)
        self.date = date
        self.body = body
        self.headers = {"From": frm, "To": to, "Subject": subject,
                        "Date": email.utils.format_datetime(date),
                        "Message-ID": msgid or "<%s@fake>" % uid}
        self.headers.update(extra or {})

    def header_bytes(self):
        return ("".join("%s: %s\r\n" % kv for kv in self.headers.items()) + "\r\n").encode()

    def full_bytes(self):
        return self.header_bytes() + self.body.encode()


class FakeIMAP:
    """Minimal Gmail-shaped IMAP. Searches only ever see the SELECTED mailbox."""

    def __init__(self, messages, fail_on=None):
        self.messages = list(messages)
        self.fail_on = fail_on or set()
        self.selected = None
        self.searches = []
        self.logged_out = False

    def _visible(self):
        box = (self.selected or "").strip('"')
        return [m for m in self.messages if box in m.mailboxes]

    def select(self, mailbox, readonly=False):
        if "select" in self.fail_on:
            raise OSError("imap select exploded")
        self.selected = mailbox
        return ("OK", [str(len(self._visible())).encode()])

    def search(self, charset, query):
        if "search" in self.fail_on:
            raise OSError("imap search exploded")
        self.searches.append((self.selected, query))
        hits = []
        thr = re.match(r"X-GM-THRID (\d+)$", query.strip())
        since = None
        sm = re.search(r"SINCE\s+(\d{1,2}-[A-Za-z]{3}-\d{4})", query)
        if sm:
            since = dt.datetime.strptime(sm.group(1), "%d-%b-%Y").date()
        conds = re.findall(r'(FROM|TO)\s+"([^"]*)"', query)
        for m in self._visible():
            if thr:
                if m.thrid != thr.group(1):
                    continue
            else:
                field = {"FROM": "From", "TO": "To"}
                if not all(v.lower() in m.headers.get(field[f], "").lower() for f, v in conds):
                    continue
                if since and m.date.date() < since:
                    continue
            hits.append(m.uid)
        return ("OK", [b" ".join(hits)])

    def fetch(self, uid, spec):
        if "fetch" in self.fail_on:
            raise OSError("imap fetch exploded")
        want = uid if isinstance(uid, bytes) else str(uid).encode()
        msg = next((m for m in self._visible() if m.uid == want), None)
        if msg is None:
            return ("OK", [None])
        if "HEADER.FIELDS" in spec:
            payload = msg.header_bytes()
        elif "BODY.PEEK[TEXT]" in spec:
            payload = msg.body.encode()
        else:
            payload = msg.full_bytes()
        prefix = ("%s (X-GM-THRID %s BODY[] {%d}"
                  % (msg.uid.decode(), msg.thrid, len(payload))).encode()
        return ("OK", [(prefix, payload), b")"])

    def logout(self):
        self.logged_out = True
        return ("BYE", [b""])


def original(**kw):
    base = dict(uid=1, thrid=THRID, mailboxes={SENT_BOX, ALL_BOX}, frm=ME, to=THEM,
                subject="Offer to judge, SpartaHack", date=SENT_AT, msgid=ORIG_MSGID)
    base.update(kw)
    return FakeMsg(**base)


def reply(subject="Re: Offer to judge, SpartaHack", body="", frm=THEM, uid=2,
          thrid=THRID, date=None, extra=None, mailboxes=None):
    return FakeMsg(uid=uid, thrid=thrid, mailboxes=mailboxes or {INBOX, ALL_BOX}, frm=frm,
                   to=ME, subject=subject, date=date or SENT_AT + dt.timedelta(days=2),
                   body=body, extra=extra)


def check(messages, recipient=THEM, now=NOW, msgid=ORIG_MSGID, sent_at=SENT_AT,
          already=False, fail_on=None, imap=None):
    M = imap or FakeIMAP(messages, fail_on=fail_on)
    try:
        M.select('"%s"' % SENT_BOX, readonly=True)  # the old, wrong selection
    except OSError:
        pass
    return M, eligibility.check_thread_eligibility(
        M, thrid=THRID, recipient=recipient, msgid=msgid, sent_at=sent_at, me=ME,
        followup_days=7, now=now, already_followed_up=already)


class RecipientValidation(unittest.TestCase):
    def test_accepts_plain_addresses(self):
        for a in ("a@b.com", "first.last@sub.example.co.uk", "hello@hacklytics.io",
                  "siya.jindal@stitchboatimmigration.com"):
            self.assertTrue(eligibility.validate_recipient(a), a)

    def test_rejects_trailing_backslash(self):
        self.assertFalse(eligibility.validate_recipient("sponsor@spartahack.com\\"))

    def test_rejects_malformed(self):
        for a in ("", None, "no-at-sign", "a@@b.com", "a@b", "a b@c.com", "a@b.com,c@d.com",
                  "<a@b.com>", "a@b.com\n", "a@b.com\r\nBcc: x@y.com", ".a@b.com",
                  "a..b@c.com", "a@b..com", "a@-b.com", "a@b.c0m", "a@b.c"):
            self.assertFalse(eligibility.validate_recipient(a), repr(a))


class ThreadEligibility(unittest.TestCase):
    def test_reply_in_all_mail_is_seen_while_sent_is_selected(self):
        msgs = [original(), reply(body="happy to talk, send details")]
        M, v = check(msgs)
        # The old bug, reproduced: scoped to Sent, the thread search sees only our own send.
        M.select('"%s"' % SENT_BOX, readonly=True)
        self.assertEqual(M.search(None, "X-GM-THRID %s" % THRID)[1][0].split(), [b"1"])
        # The fix: eligibility re-selects All Mail, where both messages live.
        M.select('"%s"' % ALL_BOX, readonly=True)
        self.assertEqual(M.search(None, "X-GM-THRID %s" % THRID)[1][0].split(), [b"1", b"2"])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["status"], eligibility.STATUS_INELIGIBLE)
        self.assertEqual(v["reason"], eligibility.REASON_EXTERNAL_REPLY)
        self.assertEqual(v["counts"]["external_after_outreach"], 1)
        self.assertEqual(v["latest_external"]["from"], THEM)

    def test_acceptance(self):
        _, v = check([original(), reply(body="Congratulations, you have been selected as a judge.")])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["outcome"], eligibility.OUTCOME_ACCEPTED)
        self.assertEqual(v["reason"], eligibility.REASON_EXTERNAL_REPLY)

    def test_rejection(self):
        _, v = check([original(), reply(body="Unfortunately we have filled the panel.")])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["outcome"], eligibility.OUTCOME_REJECTED)

    def test_action_requested(self):
        _, v = check([original(), reply(body="Could you send over a short bio?")])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["outcome"], eligibility.OUTCOME_ACTION_REQUESTED)

    def test_auto_acknowledgement(self):
        _, v = check([original(), reply(subject="Automatic reply: Offer to judge",
                                        extra={"Auto-Submitted": "auto-replied"})])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_AUTO_REPLY)
        self.assertEqual(v["outcome"], eligibility.OUTCOME_ACKNOWLEDGEMENT)

    def test_bounce_in_thread(self):
        ndr = reply(frm="mailer-daemon@googlemail.com",
                    subject="Delivery Status Notification (Failure)",
                    body="550 5.1.1 the email account that you tried to reach "
                         "does not exist: editor@example.org")
        _, v = check([original(), ndr])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_BOUNCE)
        self.assertEqual(v["outcome"], eligibility.OUTCOME_BOUNCED)

    def test_bounce_filed_in_its_own_thread(self):
        ndr = FakeMsg(uid=9, thrid=OTHER_THRID, mailboxes={INBOX, ALL_BOX},
                      frm="mailer-daemon@googlemail.com", to=ME,
                      subject="Delivery Status Notification (Failure)",
                      date=SENT_AT + dt.timedelta(minutes=5),
                      body="550 5.1.1 address not found, user unknown: editor@example.org")
        _, v = check([original(), ndr])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_BOUNCE)

    def test_later_outbound_same_thread(self):
        mine = FakeMsg(uid=3, thrid=THRID, mailboxes={SENT_BOX, ALL_BOX}, frm=ME, to=THEM,
                       subject="Re: Offer to judge, SpartaHack",
                       date=SENT_AT + dt.timedelta(days=3), msgid="<nudge-1@mail.gmail.com>")
        _, v = check([original(), mine])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_LATER_OUTBOUND_SAME_THREAD)

    def test_later_outbound_other_thread(self):
        mine = FakeMsg(uid=4, thrid=OTHER_THRID, mailboxes={SENT_BOX, ALL_BOX}, frm=ME,
                       to=THEM, subject="Another note", date=SENT_AT + dt.timedelta(days=4))
        _, v = check([original(), mine])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_LATER_OUTBOUND_OTHER_THREAD)

    def test_later_inbound_other_thread(self):
        theirs = FakeMsg(uid=5, thrid=OTHER_THRID, mailboxes={INBOX, ALL_BOX}, frm=THEM,
                         to=ME, subject="Separate question",
                         date=SENT_AT + dt.timedelta(days=4))
        _, v = check([original(), theirs])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_LATER_INBOUND_OTHER_THREAD)
        self.assertEqual(v["outcome"], eligibility.OUTCOME_UNKNOWN_ACTIVITY)
        self.assertEqual(v["latest_external"]["kind"], "other_thread")

    def test_invalid_recipient_short_circuits_before_imap(self):
        M = FakeIMAP([original()])
        v = eligibility.check_thread_eligibility(
            M, thrid=THRID, recipient="sponsor@spartahack.com\\", msgid=ORIG_MSGID,
            sent_at=SENT_AT, me=ME, followup_days=7, now=NOW)
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_INVALID_RECIPIENT)
        self.assertEqual(M.searches, [])
        self.assertIsNone(M.selected)

    def test_gmail_failure_is_an_error_not_a_green_light(self):
        for mode in ("select", "search", "fetch"):
            with self.subTest(mode=mode):
                _, v = check([original()], fail_on={mode})
                self.assertFalse(v["eligible"])
                self.assertEqual(v["status"], eligibility.STATUS_ERROR)
                self.assertEqual(v["reason"], eligibility.REASON_LOOKUP_ERROR)

    def test_empty_thread_is_an_error(self):
        _, v = check([])
        self.assertFalse(v["eligible"])
        self.assertEqual(v["status"], eligibility.STATUS_ERROR)

    def test_missing_metadata(self):
        for kw in ({"msgid": ""}, {"sent_at": None}):
            with self.subTest(**kw):
                _, v = check([original()], **kw)
                self.assertEqual(v["reason"], eligibility.REASON_MISSING_METADATA)

    def test_invalid_configured_sender(self):
        M = FakeIMAP([original()])
        v = eligibility.check_thread_eligibility(
            M, thrid=THRID, recipient=THEM, msgid=ORIG_MSGID, sent_at=SENT_AT,
            me='me@example.com" OR "x', followup_days=7, now=NOW)
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_MISSING_METADATA)
        self.assertEqual(M.searches, [])

    def test_already_followed_up(self):
        _, v = check([original()], already=True)
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_ALREADY_FOLLOWED_UP)

    def test_inside_window(self):
        _, v = check([original()], now=SENT_AT + dt.timedelta(days=3))
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_WINDOW_NOT_ELAPSED)

    def test_true_silence_is_eligible(self):
        _, v = check([original()])
        self.assertTrue(v["eligible"])
        self.assertEqual(v["status"], eligibility.STATUS_ELIGIBLE)
        self.assertEqual(v["reason"], eligibility.REASON_SILENT)
        self.assertEqual(v["outcome"], eligibility.OUTCOME_SILENCE)
        self.assertEqual(v["counts"], {"thread_total": 1, "outbound": 1, "external": 0,
                                       "external_after_outreach": 0})
        self.assertIsNone(v["latest_external"])
        self.assertTrue(v["summary"])
        self.assertTrue(dt.datetime.fromisoformat(v["checked_at"]))

    def test_summary_carries_no_body_text(self):
        secret = "confidential-body-marker"
        _, v = check([original(), reply(body="Congratulations! %s" % secret)])
        self.assertNotIn(secret, json.dumps(v))

    def test_unparseable_reply_date_fails_closed(self):
        msgs = [original(), reply()]
        msgs[1].headers["Date"] = "not a date"
        _, v = check(msgs)
        self.assertFalse(v["eligible"])
        self.assertEqual(v["reason"], eligibility.REASON_EXTERNAL_REPLY)


def make_cfg(tmp):
    pw = Path(tmp) / "fake_app_password"
    pw.write_text("placeholder-not-a-real-credential\n")
    tokf = Path(tmp) / "fake_slack_token"
    tokf.write_text("xoxb-placeholder\n")
    return {"gmail": {"from": ME, "app_password_file": str(pw)},
            "followup_days": 7, "lookback_days": 45, "max_per_run": 6,
            "one_nudge_per_thread": True,
            "exclude_addresses": [], "exclude_domains": ["amazon.com"],
            "outreach_subject_keywords": ["judge", "pitch"], "always_track": [],
            "llm": {"timeout": 1}, "humanize_guidelines": str(Path(tmp) / "nope.md"),
            "slack": {"token_file": str(tokf), "channel_id": "C0TEST", "poll_interval": 1}}


class FindDue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = make_cfg(self.tmp)

    def test_returns_only_eligible_items_with_check_metadata(self):
        silent = original()
        answered = FakeMsg(uid=10, thrid=OTHER_THRID, mailboxes={SENT_BOX, ALL_BOX}, frm=ME,
                           to="other@example.net", subject="Guest pitch for the show",
                           date=SENT_AT, msgid="<orig-2@mail.gmail.com>")
        their_reply = FakeMsg(uid=11, thrid=OTHER_THRID, mailboxes={INBOX, ALL_BOX},
                              frm="other@example.net", to=ME, subject="Re: Guest pitch",
                              date=SENT_AT + dt.timedelta(days=1), body="yes please")
        M = FakeIMAP([silent, answered, their_reply])
        self.cfg["outreach_subject_keywords"] = ["judge", "pitch"]
        items = tracker.evaluate_candidates(self.cfg, imap=M, now=NOW)
        self.assertEqual(len(items), 2)
        due = tracker.find_due(self.cfg, imap=M, now=NOW)
        self.assertEqual([d["thrid"] for d in due], [THRID])
        self.assertTrue(due[0]["eligibility_checked_at"])
        self.assertIn("no reply", due[0]["thread_summary"])
        self.assertFalse(M.logged_out)  # injected connections are the caller's to close

    def test_already_nudged_thread_is_not_due(self):
        M = FakeIMAP([original()])
        due = tracker.find_due(self.cfg, already_nudged={THRID}, imap=M, now=NOW)
        self.assertEqual(due, [])

    def test_non_outreach_subject_is_not_a_candidate(self):
        msg = original(subject="dinner on saturday")
        items = tracker.evaluate_candidates(self.cfg, imap=FakeIMAP([msg]), now=NOW)
        self.assertEqual(items, [])

    def test_card_shows_gmail_check_and_gates_the_emoji(self):
        M = FakeIMAP([original()])
        due = tracker.find_due(self.cfg, imap=M, now=NOW)
        card = runner.build_card(due[0], nudge="short nudge")
        self.assertIn("Gmail check:", card)
        self.assertIn("\u2705", card)

        _, verdict = check([original(), reply(body="Congratulations, you are selected")])
        blocked = {**due[0], "eligibility": verdict, "thread_summary": verdict["summary"]}
        card = runner.build_card(blocked)
        self.assertIn("Gmail check:", card)
        self.assertNotIn("\u2705", card)
        self.assertIn("Not eligible", card)


class FakeSMTP:
    sent = []

    def __init__(self, host, port, context=None, timeout=None):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, pw):
        self.user = user

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


class FakeSlack:
    def __init__(self, reactions=None):
        self.reactions = reactions or {}
        self.posts = []

    def get(self, url, headers=None, params=None, timeout=None):
        msgs = [{"ts": ts, "reactions": [{"name": n} for n in names]}
                for ts, names in self.reactions.items()]
        return _Resp({"ok": True, "messages": msgs})

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append(json)
        return _Resp({"ok": True, "ts": "9999.0001"})


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


class SendPath(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = make_cfg(self.tmp)
        self.item = {"thrid": THRID, "to": THEM, "subject": "Offer to judge, SpartaHack",
                     "msgid": ORIG_MSGID, "sent": SENT_AT.date().isoformat(),
                     "sent_at": SENT_AT.isoformat(), "days": 15, "nudge": "quick nudge"}
        self.pending = self.tmp / "pending.json"
        self.pending.write_text(json.dumps({"1794592905.880819": self.item}, indent=2))
        self._orig = (slack_followup.PENDING, slack_followup.requests,
                      slack_followup.smtplib.SMTP_SSL, slack_followup.tracker.imap_login,
                      slack_followup._backed_up)
        slack_followup.PENDING = self.pending
        slack_followup.smtplib.SMTP_SSL = FakeSMTP
        slack_followup._backed_up = False
        FakeSMTP.sent = []

    def tearDown(self):
        (slack_followup.PENDING, slack_followup.requests, slack_followup.smtplib.SMTP_SSL,
         slack_followup.tracker.imap_login, slack_followup._backed_up) = self._orig

    def _wire(self, messages, reactions, fail_login=False):
        slack = FakeSlack(reactions)
        slack_followup.requests = slack

        def fake_login(cfg):
            if fail_login:
                raise OSError("imap login refused")
            return FakeIMAP(messages)

        slack_followup.tracker.imap_login = fake_login
        return slack

    def test_eligible_card_sends_a_threaded_reply(self):
        slack = self._wire([original()], {"1794592905.880819": ["white_check_mark"]})
        slack_followup.poll_once(self.cfg, "tok", "C0TEST")
        self.assertEqual(len(FakeSMTP.sent), 1)
        m = FakeSMTP.sent[0]
        self.assertEqual(m["To"], THEM)
        self.assertEqual(m["In-Reply-To"], ORIG_MSGID)
        self.assertEqual(m["References"], ORIG_MSGID)
        self.assertTrue(m["Subject"].lower().startswith("re:"))
        self.assertEqual(json.loads(self.pending.read_text()), {})
        self.assertIn("Follow-up sent", slack.posts[0]["text"])

    def test_reply_arriving_after_the_card_cancels_the_send(self):
        slack = self._wire([original(), reply(body="Congratulations, you have been selected")],
                           {"1794592905.880819": ["white_check_mark"]})
        slack_followup.poll_once(self.cfg, "tok", "C0TEST")
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(json.loads(self.pending.read_text()), {})
        text = slack.posts[0]["text"]
        self.assertIn("Not sent", text)
        self.assertIn("no longer actionable", text)

    def test_recheck_failure_cancels_the_send(self):
        slack = self._wire([original()], {"1794592905.880819": ["white_check_mark"]},
                           fail_login=True)
        slack_followup.poll_once(self.cfg, "tok", "C0TEST")
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(json.loads(self.pending.read_text()), {})
        self.assertIn("Not sent", slack.posts[0]["text"])

    def test_no_reaction_means_no_recheck_and_no_send(self):
        self._wire([original()], {"1794592905.880819": []})
        slack_followup.poll_once(self.cfg, "tok", "C0TEST")
        self.assertEqual(FakeSMTP.sent, [])
        self.assertIn("1794592905.880819", json.loads(self.pending.read_text()))

    def test_invalid_recipient_is_refused_at_the_smtp_boundary(self):
        bad = {**self.item, "to": "sponsor@spartahack.com\\"}
        with self.assertRaises(ValueError):
            slack_followup.send_reply(self.cfg, bad)
        self.assertEqual(FakeSMTP.sent, [])


class Revalidation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = make_cfg(self.tmp)
        self.stale = {"thrid": THRID, "to": THEM, "subject": "Offer to judge, SpartaHack",
                      "msgid": ORIG_MSGID, "sent": SENT_AT.date().isoformat(),
                      "sent_at": SENT_AT.isoformat(), "days": 15, "nudge": "n"}
        self.fresh = {**self.stale, "thrid": OTHER_THRID, "to": "quiet@example.net",
                      "msgid": "<orig-2@mail.gmail.com>"}
        self.pending = self.tmp / "pending.json"
        self.pending.write_text(json.dumps({"1.1": self.stale, "2.2": self.fresh}, indent=2))
        self.nudged = self.tmp / "nudged.json"
        self.nudged.write_text(json.dumps([THRID, OTHER_THRID], indent=2))
        self.nudged_before = self.nudged.read_bytes()
        self._orig = (slack_followup.PENDING, slack_followup.requests,
                      slack_followup.tracker.recheck, slack_followup._backed_up)
        slack_followup.PENDING = self.pending
        slack_followup._backed_up = False

    def tearDown(self):
        (slack_followup.PENDING, slack_followup.requests, slack_followup.tracker.recheck,
         slack_followup._backed_up) = self._orig

    def _verdicts(self, mapping):
        def fake_recheck(cfg, item, imap=None, now=None):
            return mapping[item["thrid"]]
        slack_followup.tracker.recheck = fake_recheck

    def test_stale_card_is_removed_backed_up_and_announced(self):
        _, answered = check([original(), reply(body="Unfortunately we have filled the panel")])
        _, quiet = check([original()])
        self._verdicts({THRID: answered, OTHER_THRID: quiet})
        slack = FakeSlack()
        slack_followup.requests = slack

        stats = slack_followup.revalidate_pending(self.cfg, "tok", "C0TEST")

        self.assertEqual(stats, {"checked": 2, "removed": 1, "kept": 1, "errors": 0})
        self.assertEqual(list(json.loads(self.pending.read_text())), ["2.2"])
        backups = list(self.tmp.glob("pending.json.*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(list(json.loads(backups[0].read_text())), ["1.1", "2.2"])
        self.assertIn("no longer actionable", slack.posts[0]["text"])
        self.assertEqual(self.nudged.read_bytes(), self.nudged_before)

    def test_lookup_error_keeps_the_card(self):
        _, broken = check([original()], fail_on={"search"})
        _, quiet = check([original()])
        self._verdicts({THRID: broken, OTHER_THRID: quiet})
        slack_followup.requests = FakeSlack()

        stats = slack_followup.revalidate_pending(self.cfg, "tok", "C0TEST")

        self.assertEqual(stats, {"checked": 2, "removed": 0, "kept": 2, "errors": 1})
        self.assertEqual(sorted(json.loads(self.pending.read_text())), ["1.1", "2.2"])
        self.assertEqual(list(self.tmp.glob("pending.json.*.bak")), [])

    def test_all_eligible_leaves_pending_untouched(self):
        _, quiet = check([original()])
        self._verdicts({THRID: quiet, OTHER_THRID: quiet})
        slack_followup.requests = FakeSlack()
        before = self.pending.read_bytes()

        stats = slack_followup.revalidate_pending(self.cfg, "tok", "C0TEST")

        self.assertEqual(stats["removed"], 0)
        self.assertEqual(self.pending.read_bytes(), before)
        self.assertEqual(list(self.tmp.glob("pending.json.*.bak")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
