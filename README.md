# MiniMail

A small e-mail system built directly on sockets (Python 3.12, standard library only):

| component | what it does | port |
|---|---|---|
| `mailserver/` | accounts, mailboxes, attachments, server-to-server relay | 2525/tcp |
| `nameserver/` | authoritative A/MX server reading `zones.txt` (RFC 1035 binary DNS) | 53/udp |
| `client/` | command-line client (+ library used by tests) | – |
| `common/protocol.py` | 4-byte length-prefixed JSON framing, raw file transfer, validation | – |

Domains `a.test` (mail-a, 10.0.0.2) and `b.test` (mail-b, 10.0.0.3) are ours, `c.test` is the
course's reference server (10.0.0.4). Name server: 10.0.0.10. Everything is configured through
environment variables in `docker-compose.yml` (`DOMAIN`, `NAME_SERVER`, `DATA_DIR`, ...).

## Run

```bash
docker load -i minimail-reference-1.0.tar.gz      # once
docker compose up --build -d
docker compose run --rm client                     # interactive client on mail-a
# or from the host:  python -m client.cli --host localhost --port 2525   (mail-b: 2526)
```

Client commands: `register`, `login`, `send <to> <subject> <body> [files...]`, `list`,
`read <n|id>`, `delete <n|id>`, `quit`. After a `451` the same `send` re-uses the old `msg_id`,
so a delivery that actually succeeded cannot create a duplicate. Downloaded attachments are
saved to `downloads/<msg_id>/` only after size and SHA-256 are verified.

## Tests

```bash
python -m unittest tests.test_system -v        # no Docker needed (loopback 127.0.0.x), ~17 s
docker compose run --rm --no-deps client python -m unittest tests.test_system -v  # same suite in Docker
python -m tests.interop_reference              # needs docker compose up; talks to c.test (reference)
./scripts/outage_test.sh                       # destination down -> 451, back up -> delivered
./scripts/experiment.sh 5                      # part 4: 1 MiB normal vs 10 ms + 1 % loss, pcaps, results.csv
```

`test_system` covers: split/pipelined frames, 400/401/403/404/409/550/451 paths, mailbox
isolation, read flag, persistence across restart, hashed passwords, 6 concurrent clients,
DNS cache/TTL/retries, cross-domain delivery, idempotent RELAY (same id) and 409 (different
content), destination down, 1 MiB attachments, bad hash (451 + connection stays open),
truncated upload (server closes after 10 s), disconnect mid-upload (temp file removed),
connection cut during relay (451).

## Design notes

* **Framing**: exact reads (`recv_exact`), length 1..1 MiB else `400` + close. A half-sent
  frame is abandoned after 10 s. Idle connections between commands are kept for
  `IDLE_TIMEOUT` (300 s).
* **Concurrency**: one thread per connection; one lock around storage; every write goes to
  `state.json` atomically (tmp + fsync + rename), so restarts never see partial state.
* **Passwords**: PBKDF2-HMAC-SHA256, 100 000 iterations, random 16-byte salt per user.
* **Attachments**: raw bytes after the `202` reply, chunked 64 KiB, each recv/send with a 10 s
  timeout; stored in `tmp/` first, moved into place only if size + SHA-256 match; mails with
  attachments become visible only after all of them are verified.
* **Failure handling**: hash mismatch → read everything, answer `451`, keep the connection.
  Timeout → close. Disconnect → log. Temp files always removed. No retries, no queue.
* **DNS**: MX lookup (lowest preference) then A lookup, 1 s timeout, 3 retries, cache until
  TTL. No answer → `451`; NXDOMAIN / missing MX / missing A → `550`.
* **Idempotency**: delivered `msg_id` + content fingerprint kept forever (even after DELETE):
  same content → success without a second copy, different content → `409`.
* **Relay error mapping**: destination `550/409/451` are passed through; connection refused,
  reset or 10 s silence → `451` with the reason.

## Not implemented / limitations

* No congestion-control work (not required). No TLS. No per-user quotas. A single MX
  (lowest preference) is tried, no fallback to other MX records or to an implicit A record.
* The checked-in `results/network_report.md` and `results/network_report.pdf` document the latest
  five-run experiment and packet evidence. Reproduce the measurements with `scripts/experiment.sh 5`.

## Repository hygiene

`downloads/`, `data/`, temp files and Docker volumes are git-ignored. Submitted measurements,
packet captures, report, and verification evidence are in `results/`.
