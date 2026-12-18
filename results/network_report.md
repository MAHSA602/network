# MiniMail Network Performance Report

**Date:** 2026-12-18  
**Environment:** Docker Compose; `mail-a` (`a.test`, 10.0.0.2), `mail-b` (`b.test`, 10.0.0.3), name server (10.0.0.10), reference (`c.test`, 10.0.0.4).  
**Capture point:** `tcpdump` on `mail-a` interface `eth0`.

## Method and transfer results

The benchmark transferred the same 1 MiB (1,048,576-byte) attachment from `a.test` to `b.test` five times in each scenario. The impaired case applied `tc netem delay 10ms loss 1%` to the egress of both project mail servers. The script removed the qdisc after capture; both interfaces reported `qdisc noqueue` afterward.

The receiver checked the exact byte count and SHA-256 on every download. The benchmark payload SHA-256 was `b36fb1a9ef376bfe3fef1fdf4b8739bb8a0455a13e9d0c79055257e9f64f2d27`.

The normal capture contains 515 frames (0.445 s); `loss1pct.pcap` contains 1,840 frames (3.501 s). Their SHA-256 digests are `d8074b66961fd22a0f060f8c3084787d3030c68767d45ddb203038450816886a` and `27bb485daee158587b1f1a28203643081463fd3d275c98aa5b981667a69300eb`, respectively.

| Scenario | Runs | Mean send time | Mean download time | Successful, hash-verified transfers |
|---|---:|---:|---:|---:|
| Normal | 5 | 0.027 s | 0.020 s | 5/5 |
| 10 ms delay + 1% loss | 5 | 0.584 s | 0.051 s | 5/5 |

The impaired case took about 21.6 times as long to send and 2.6 times as long to download, while every transfer completed with the expected size and hash. These are measurements from this Docker run and host; they are not general network performance guarantees.

## Packet evidence

Packet numbers below are from the committed captures and were checked with Wireshark display filters.

| Evidence | Capture and packets | Filter |
|---|---|---|
| DNS MX lookup for `b.test` and A lookup for `mail.b.test` | `normal.pcap`: #14–#17 (query/response pairs) | `dns` |
| TCP handshake from `mail-a` to `mail-b` | `normal.pcap`: #74 SYN, #75 SYN-ACK, #76 ACK | `tcp.stream eq 1 && frame.number<=76` |
| First cross-domain attachment delivery | `normal.pcap`, stream 1: #81 RELAY, #82 202 acceptance, #101 attachment bytes, #122 final 250 | `tcp.stream eq 1` |
| Retransmissions under impairment | `loss1pct.pcap`: #337, #496, #506, #777, #1104, #1395, #1496 (Wireshark Fast Retransmission); #103, #871, #874 (Wireshark Spurious Retransmission) | `tcp.analysis.retransmission` |

The seven Fast Retransmission frames are on `mail-a` to `mail-b` streams. Wireshark marks the other three frames as Spurious Retransmission; they are retained in the evidence list rather than counted as confirmed packet loss on that relay connection.

## Compatibility and failure checks

The Docker interoperability check passed in both directions. Text and a 200,000-byte attachment were sent to the reference server and back; each FETCH returned the expected subject, attachment count, byte size, and SHA-256. The outage check returned 451 while `mail-b` was stopped, then delivered the same `msg_id` with 200 after `mail-b` restarted. The full system suite passed all 16 tests, including malformed attachments, truncated uploads, DNS failures, and interrupted relay connections.

See `results/results.csv`, `results/normal.pcap`, `results/loss1pct.pcap`, and `results/verification.md` for the measurement rows, packet captures, and test commands.
