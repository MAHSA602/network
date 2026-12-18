#!/usr/bin/env bash
# Part 2/4 failure tests against the running Docker system (destination down, then back up).
set -euo pipefail
docker compose stop mail-b
echo "-- mail-b is down: sending from a.test must give 451 --"
docker compose run --rm -T client python - <<'PY'
from client.client import MiniMailClient
c = MiniMailClient("mail-a", 2525); c.register("alice", "alice-pass"); c.login("alice", "alice-pass")
print(c.send("bob@b.test", "outage", "x"))
PY
docker compose start mail-b; sleep 2
echo "-- mail-b is back: same mail goes through --"
docker compose run --rm -T client python - <<'PY'
from client.client import MiniMailClient
c = MiniMailClient("mail-a", 2525); c.login("alice", "alice-pass")
print(c.send("bob@b.test", "outage", "x"))
PY
