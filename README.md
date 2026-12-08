# followup-tracker

Stops outreach from going cold. Scans Gmail for emails I sent, asks Gmail whether the
thread is still silent, and surfaces only the silent ones past the follow-up window.
Drafts a short, humanized nudge in MY voice; approve-then-send (react on the Slack card
sends it as a threaded reply on the original thread).

Complements inbox-triage (which handles INBOUND mail). This watches OUTBOUND + silence.

    python3 run.py --dry-run                   # every candidate with its Gmail verdict
    ./run_daily.sh                             # revalidate, post cards, keep the poller alive
    python3 slack_followup.py --revalidate     # re-check queued cards, drop the dead ones
    python3 -m unittest discover -s tests -t . # deterministic tests, no network

Set `slack.channel_id` in config.yaml first.

## The Gmail eligibility gate

Everything hangs off one function, `eligibility.check_thread_eligibility`. It selects
`[Gmail]/All Mail` and inspects the thread by Gmail's own thread id (`X-GM-THRID`), then
returns a structured verdict: status, `eligible`, reason code, outcome, message counts,
the latest external activity, and a one-line summary safe to show on a Slack card.

The rules are fixed keyword and header rules. No model is involved in deciding eligibility
or in labelling an outcome.

It fails closed. Only proven silence past `followup_days` is eligible. Each of these
blocks the nudge:

| Reason code | What it means |
|---|---|
| `external_reply` | someone other than me wrote in the thread after the outreach |
| `auto_reply` | that message was an auto-reply or acknowledgement |
| `bounce` | a delivery failure for this recipient, in the thread or in its own thread |
| `later_outbound_same_thread` | I already sent a later message on this thread |
| `later_outbound_other_thread` | I emailed this person again in a different thread |
| `later_inbound_other_thread` | this person emailed me in a different thread |
| `invalid_recipient` | the stored address is not a single well-formed address |
| `lookup_error` | Gmail could not be read, so nothing is assumed |
| `missing_metadata` | no thread id, message-id, sender or sent date |
| `already_followed_up` | one nudge per thread, already used |
| `window_not_elapsed` | still inside the grace window |

Outcomes are display only. `accepted`, `rejected`, `action_requested`, `acknowledgement`,
`human_reply`, `unknown_activity` and `bounced` all mean the same thing operationally:
there was activity, so no nudge. The label just tells me what happened without my having
to open the thread.

### What this fixed

`find_due` used to select `[Gmail]/Sent Mail` and then search the *selected* mailbox for
replies. An Inbox reply is not in Sent, so it was invisible, and a nudge could land on top
of an answer, an acceptance or a rejection. The reply check now always runs against All
Mail. `tests/test_followup.py` pins that case: a fake IMAP that honours mailbox selection
shows the Sent-scoped search missing the reply and the real check finding it.

The second hole was time. A card can sit in Slack for days, so the ✅ was a stale decision.
Gmail is now re-checked the moment a reaction is seen and before any SMTP call. A negative
or failed recheck cancels the card, posts a reply saying the emoji is no longer actionable,
and removes it from `pending.json`.

## Safeguards

- Ineligible threads never enter `pending.json` or `nudged.json`, so no emoji can send them.
- Only an eligible card carries the ✅ send instruction.
- `--revalidate` (also run at poller startup) re-checks queued cards. It backs
  `pending.json` up to `pending.json.<timestamp>.bak` before its first write, removes cards
  with a definite ineligible verdict, announces them in Slack, and never touches
  `nudged.json`. A card whose recheck errored is kept, because the pre-send recheck still
  gates the send and a transient Gmail problem must not empty the queue.
- Recipient addresses are validated verbatim before SMTP. Whitespace, commas, angle
  brackets and a trailing backslash are all rejections, not things to clean up.
- One nudge per thread, ever. No nagging.
- Outreach-only: filters to outreach-looking subjects plus an always-track list; excludes
  work and personal mail.
- The nudge prompt stays in the sender's voice and invents no new facts.

## Reading mail

Only what the decision needs. Thread and cross-thread checks read headers. One capped slice
of an in-thread reply is read to pick a display label, and it is never stored, logged or
returned. Delivery-failure mail is the only body opened in full, capped, because the
recipient address is inside it.

## Tests

`tests/test_followup.py` runs offline: a fake IMAP that enforces mailbox selection, a stub
Slack and a stub SMTP. No credential file is read, no network call is made, and state files
live in per-test temp directories, so `data/pending.json` and `data/nudged.json` are
untouched by a test run.
