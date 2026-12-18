#!/usr/bin/env bash
# Part 2/4 failure tests against the running Docker system (destination down, then back up).
set -euo pipefail
export MSYS_NO_PATHCONV=1
MSG_ID=$(docker compose run --rm -T --no-deps client python -c 'import uuid; print(uuid.uuid4())')
echo "-- preparing bob and message $MSG_ID --"
docker compose run --rm -T --no-deps client python - <<'PY'
from client.client import MiniMailClient
c = MiniMailClient("mail-b", 2525)
r = c.register("bob", "bob-pass")
assert r["code"] in (200, 409), r
assert c.login("bob", "bob-pass")["code"] == 200
c.close()
PY
docker compose stop mail-b
echo "-- mail-b is down: sending from a.test must give 451 --"
docker compose run --rm -T --no-deps -e MSG_ID="$MSG_ID" client python - <<'PY'
import os
from client.client import MiniMailClient
c = MiniMailClient("mail-a", 2525); c.register("alice", "alice-pass"); c.login("alice", "alice-pass")
mid = os.environ["MSG_ID"]
r = c.send("bob@b.test", "outage", "x", msg_id=mid)
assert r["code"] == 451 and r["msg_id"] == mid, r
print(r)
c.close()
PY
docker compose start mail-b; sleep 2
echo "-- mail-b is back: same mail goes through --"
docker compose run --rm -T --no-deps -e MSG_ID="$MSG_ID" client python - <<'PY'
import os
from client.client import MiniMailClient
c = MiniMailClient("mail-a", 2525); c.login("alice", "alice-pass")
mid = os.environ["MSG_ID"]
r = c.send("bob@b.test", "outage", "x", msg_id=mid)
assert r["code"] == 200 and r["msg_id"] == mid, r
print(r)
c.close()
PY
