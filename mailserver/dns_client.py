"""Minimal DNS stub resolver (A / MX over UDP, RFC 1035) with a TTL cache."""
import logging
import os
import random
import re
import socket
import struct
import threading
import time

log = logging.getLogger("mailserver.dns")

TYPE_A, TYPE_MX = 1, 15
QUERY_TIMEOUT = 1.0     # seconds per attempt
EXTRA_TRIES = 3         # 1 attempt + 3 retries


class DnsError(Exception):
    """``temporary`` -> SMTP-ish 451, otherwise permanent -> 550."""

    def __init__(self, message, temporary):
        super().__init__(message)
        self.temporary = temporary


def _encode_name(name):
    if not isinstance(name, str) or not name:
        raise ValueError("bad DNS name")
    if name.endswith("."):
        name = name[:-1]
    out = bytearray()
    for label in name.lower().split("."):
        try:
            raw = label.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("DNS name must be ASCII") from exc
        if (not 0 < len(raw) <= 63 or
                not re.fullmatch(rb"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", raw)):
            raise ValueError("bad label")
        out.append(len(raw))
        out.extend(raw)
    if len(out) + 1 > 255:
        raise ValueError("DNS name too long")
    out.append(0)
    return bytes(out)


def _read_name(data, offset):
    """Read a possibly-compressed name. Returns (name, offset_after_name)."""
    labels, jumped, end, hops = [], False, offset, 0
    while True:
        if offset >= len(data):
            raise ValueError("truncated name")
        length = data[offset]
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                raise ValueError("truncated pointer")
            pointer = ((length & 0x3F) << 8) | data[offset + 1]
            if not jumped:
                end = offset + 2
            jumped = True
            offset = pointer
            hops += 1
            if hops > 20:
                raise ValueError("pointer loop")
            continue
        offset += 1
        if length == 0:
            if not jumped:
                end = offset
            return ".".join(labels).lower(), end
        labels.append(data[offset:offset + length].decode("ascii"))
        offset += length


def build_query(qid, name, qtype):
    header = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)    # RD set, 1 question
    return header + _encode_name(name) + struct.pack("!HH", qtype, 1)


def parse_response(data, qid):
    """Return (rcode, [(ttl, value)]) where value is an IP string for A and a
    (preference, host) tuple for MX. Raises ValueError for garbage."""
    if len(data) < 12:
        raise ValueError("short packet")
    rid, flags, qd, an, _, _ = struct.unpack("!HHHHHH", data[:12])
    if rid != qid or not flags & 0x8000:
        raise ValueError("not our response")
    rcode = flags & 0xF
    offset = 12
    for _ in range(qd):
        _, offset = _read_name(data, offset)
        offset += 4
    answers = []
    for _ in range(an):
        _, offset = _read_name(data, offset)
        if offset + 10 > len(data):
            raise ValueError("truncated record")
        rtype, _, ttl, rdlen = struct.unpack("!HHIH", data[offset:offset + 10])
        offset += 10
        rdata_start = offset
        if offset + rdlen > len(data):
            raise ValueError("truncated rdata")
        if rtype == TYPE_A and rdlen == 4:
            answers.append((ttl, socket.inet_ntoa(data[offset:offset + 4]), TYPE_A))
        elif rtype == TYPE_MX and rdlen >= 3:
            pref = struct.unpack("!H", data[offset:offset + 2])[0]
            host, _ = _read_name(data, offset + 2)
            answers.append((ttl, (pref, host), TYPE_MX))
        offset = rdata_start + rdlen
    return rcode, answers


class Resolver:
    def __init__(self, server, port=53, timeout=QUERY_TIMEOUT, extra_tries=EXTRA_TRIES):
        self.server, self.port = server, port
        self.timeout, self.extra_tries = timeout, extra_tries
        self._cache = {}
        self._lock = threading.Lock()
        self.network_queries = 0           # for tests / the report

    # -- one lookup with cache + retries -----------------------------------
    def query(self, name, qtype):
        key = (name.lower().rstrip("."), qtype)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                log.info("DNS cache hit %s %s", key[0], "MX" if qtype == TYPE_MX else "A")
                return [value for _, value in hit[1]]
            if hit:
                del self._cache[key]

        rcode, answers = self._ask_network(key[0], qtype)
        if rcode == 3:
            raise DnsError("Domain %s does not exist (NXDOMAIN)" % key[0], temporary=False)
        if rcode != 0:
            raise DnsError("Name server returned error code %d for %s" % (rcode, key[0]),
                           temporary=True)
        answers = [(ttl, val) for ttl, val, t in answers if t == qtype]
        if not answers:
            raise DnsError("No %s record for %s" % ("MX" if qtype == TYPE_MX else "A", key[0]),
                           temporary=False)
        ttl = min(ttl for ttl, _ in answers)
        if ttl > 0:
            with self._lock:
                self._cache[key] = (time.monotonic() + ttl, answers)
        return [value for _, value in answers]

    def _ask_network(self, name, qtype):
        qid = random.randrange(0x10000)
        packet = build_query(qid, name, qtype)
        attempts = 1 + self.extra_tries
        for attempt in range(1, attempts + 1):
            self.network_queries += 1
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.sendto(packet, (self.server, self.port))
                deadline = time.monotonic() + self.timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise socket.timeout()
                    sock.settimeout(remaining)
                    data, addr = sock.recvfrom(4096)
                    if addr[0] != socket.gethostbyname(self.server):
                        continue
                    try:
                        return parse_response(data, qid)
                    except ValueError:
                        continue                # stray / malformed -> keep waiting
            except (socket.timeout, OSError) as exc:
                log.warning("DNS query %s attempt %d/%d failed: %s", name, attempt, attempts,
                            exc or "timeout")
            finally:
                sock.close()
        raise DnsError("Name server did not answer after %d attempts" % attempts, temporary=True)

    # -- domain -> mail server IP -------------------------------------------
    def resolve_mail_host(self, domain):
        mx = self.query(domain, TYPE_MX)
        pref, host = sorted(mx)[0]
        ips = self.query(host, TYPE_A)
        log.info("resolved %s -> MX %s -> %s", domain, host, ips[0])
        return ips[0]
