#!/bin/bash
cd "$(dirname "$0")" || exit 1
export PATH="$HOME/.local/bin:$HOME/bin:$PATH"
# Drop any queued card Gmail now says is unsendable before adding new ones.
python3 slack_followup.py --revalidate >> run.log 2>&1
python3 run.py >> run.log 2>&1
if ! ps -eo args | grep -q "[s]lack_followup.py --tag followup"; then
  setsid nohup python3 slack_followup.py --tag followup </dev/null >> poll.log 2>&1 &
fi
