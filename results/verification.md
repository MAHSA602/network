# Project Verification Record

**Run date:** 2026-12-18  
**Environment:** Docker Compose on the project checkout at commit `0a13a8a` plus the verification updates in this revision.

## System test suite

Command: `docker compose run --rm --no-deps client python -m unittest tests.test_system -v`

Result: **16 tests passed**. Coverage includes TCP framing, login and mailbox behavior, persistence, concurrent clients, DNS cache and errors, cross-domain relay, 1 MiB attachment integrity, malformed hashes, truncated uploads, and interrupted relay connections.

## Reference interoperability

Command: `docker compose run --rm --no-deps client python -m tests.interop_reference --a-host mail-a --a-port 2525 --ref-host reference --ref-port 2525`

Result: text and attachment delivery succeeded in both directions. Each attachment was 200,000 bytes; the test verified its SHA-256 after FETCH. All four FETCH checks passed with no attachment errors.

## Destination outage

Command: `scripts/outage_test.sh` from Git Bash.

Result: sending to `mail-b` while it was stopped returned 451. After it restarted, the retry with the **same `msg_id`** returned 200. The script now creates the destination account and asserts both responses.

## Packet-loss experiment

Command: `scripts/experiment.sh 5` from Git Bash after `docker compose up --build -d`.

Result: all five send and five download operations succeeded in each scenario with matching size and SHA-256. Mean send/download times were 0.027/0.020 seconds under normal conditions and 0.584/0.051 seconds with 10 ms delay and 1% loss. The script regenerated `results.csv` and both PCAP files and removed the network emulation qdisc after the run.

Wireshark verification used `dns`, `tcp.stream eq 1 && frame.number<=76`, and `tcp.analysis.retransmission`. Packet numbers and the seven Fast Retransmission frames are listed in `network_report.md`. Full service output from the Docker verification run is in `service_logs.txt`.

The experiment script's invalid-argument check was also exercised with `0`: it exited with status 2 and left the existing `results.csv` unchanged.
