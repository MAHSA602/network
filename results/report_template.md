# MiniMail – network report

Team: ____________________  Date: 2026-12-17

## 1. Setup

Topology: `a.test` (10.0.0.2), `b.test` (10.0.0.3), reference `c.test` (10.0.0.4), name server (10.0.0.10). Capture point: `tcpdump -i eth0` inside `mail-a`. Each case transferred a 1 MiB attachment five times from `a.test` to `b.test`. The impaired case used `tc netem delay 10ms loss 1%` on the egress of `mail-a` and `mail-b`; the qdisc was removed after capture.

## 2. Evidence in the pcap

Open `normal.pcap` and `loss1pct.pcap` in Wireshark. Packet numbers below are from the supplied captures:

| item | file | packet no. | Wireshark filter |
|---|---|---|---|
| TCP connection a→b (SYN, SYN-ACK, ACK) | `normal.pcap` | #65–#67 (mail-a → mail-b) | `tcp.port==2525 && tcp.flags.syn==1` |
| DNS query (MX b.test) + response | `normal.pcap` | #14 (MX query), #15 (response); #16 (A query), #17 (response) | `dns` |
| DNS query (A mail.b.test) | `normal.pcap` | #16 query, #17 response | `dns.qry.name=="mail.b.test"` |
| RELAY JSON, attachment transfer, and final reply | `normal.pcap` | TCP stream 1; RELAY request #72, 202 #74, attachment starts #75 | `tcp.stream eq 1` |
| TCP retransmission under loss | `loss1pct.pcap` | #532, #790, #1025, #1042, #1234, #1252, #1271 | `tcp.analysis.retransmission` |

## 3. Transfer time, 1 MiB

| scenario | runs | mean send time (s) | mean download time (s) | hash OK |
|---|---:|---:|---:|---|
| normal | 5 | 0.287 | 0.058 | 5/5 |
| 10 ms delay + 1% loss | 5 | 0.556 | 0.458 | 5/5 |

## 4. Discussion

With delay and packet loss enabled, mean send time increased from 0.287 s to 0.556 s, while mean download time increased from 0.058 s to 0.458 s. Lost TCP segments require retransmission, and the added delay increases the time spent waiting for acknowledgements and recovery. Wireshark labels all seven filtered frames as TCP Fast Retransmission: #532 (2.256 s), #790 (3.005 s), #1025 (3.406 s), #1042 (3.447 s), #1234 (3.893 s), #1252 (3.934 s), and #1271 (3.978 s). This indicates fast recovery after duplicate acknowledgements, rather than timeout-based retransmissions. Their capture-time gaps are 0.749 s, 0.401 s, 0.042 s, 0.445 s, 0.042 s, and 0.044 s; these are intervals between distinct retransmission events and do not represent the sender's timeout duration.

All ten measured transfers completed successfully. The receiver verified each attachment against its announced size and SHA-256 digest; TCP retransmission recovered lost packets, so the received file remained intact. The separate reference interop test also passed in both directions for text and attachments.

The longer-outage behavior is covered by the automated suite: an unavailable destination produces a temporary `451` response and an incomplete transfer does not appear in the destination inbox.



