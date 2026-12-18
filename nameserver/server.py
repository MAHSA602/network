"""Tiny authoritative name server (A + MX) speaking RFC 1035 binary DNS over UDP.

Configuration (environment variables):
    ZONE_FILE   path of zones.txt              (default /app/zones.txt)
    BIND_HOST   address to bind                (default 0.0.0.0)
    DNS_PORT    UDP port                       (default 53)
"""
import ipaddress
import logging
import os
import re
import socket
import struct
import sys
import threading

log = logging.getLogger("nameserver")

TYPE_A, TYPE_MX, CLASS_IN = 1, 15, 1
RCODE_OK, RCODE_FORMERR, RCODE_NXDOMAIN, RCODE_NOTIMP = 0, 1, 3, 4
TYPE_NAMES = {TYPE_A: "A", TYPE_MX: "MX"}


# --------------------------------------------------------------------------
# zone file
# --------------------------------------------------------------------------
def norm(name):
    return name.strip().rstrip(".").lower()


def _valid_dns_name(name):
    if not isinstance(name, str) or not name:
        return False
    name = name.lower()
    if name.endswith("."):
        name = name[:-1]
    try:
        if len(name.encode("ascii")) > 253:
            return False
    except UnicodeEncodeError:
        return False
    return all(0 < len(label) <= 63 and
               re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
               for label in name.split("."))


def load_zone(path):
    """Parse zones.txt -> {(name, 'A'|'MX'): [{'ttl': int, 'value': [..]}]}."""
    records = {}
    with open(path, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) < 4:
                log.warning("zone line %d ignored (too short): %r", lineno, raw.strip())
                continue
            name, kind, ttl, *value = parts
            kind = kind.upper()
            try:
                if not _valid_dns_name(name):
                    raise ValueError("invalid DNS name")
                ttl = int(ttl)
                if ttl < 0:
                    raise ValueError("negative ttl")
                if kind == "A":
                    if len(value) != 1:
                        raise ValueError("A record needs one address")
                    ipaddress.IPv4Address(value[0])
                elif kind == "MX":
                    if len(value) != 2:
                        raise ValueError("MX record needs 'preference host'")
                    pref = int(value[0])
                    if not 0 <= pref <= 65535:
                        raise ValueError("bad preference")
                    if not _valid_dns_name(value[1]):
                        raise ValueError("invalid MX host")
                    value = [str(pref), norm(value[1])]
                else:
                    raise ValueError("unsupported record type %s" % kind)
            except ValueError as exc:
                log.warning("zone line %d ignored (%s): %r", lineno, exc, raw.strip())
                continue
            records.setdefault((norm(name), kind), []).append({"ttl": ttl, "value": value})
    return records


# --------------------------------------------------------------------------
# DNS wire format
# --------------------------------------------------------------------------
def encode_name(name):
    out = bytearray()
    for label in norm(name).split("."):
        if not label:
            continue
        raw = label.encode("ascii")
        if len(raw) > 63:
            raise ValueError("label too long")
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def parse_question(data, offset=12):
    """Parse the first question (queries never use compression)."""
    labels = []
    while True:
        if offset >= len(data):
            raise ValueError("truncated name")
        length = data[offset]
        offset += 1
        if length == 0:
            break
        if length & 0xC0:
            raise ValueError("compression in question")
        if offset + length > len(data):
            raise ValueError("truncated label")
        labels.append(data[offset:offset + length].decode("ascii").lower())
        offset += length
    if offset + 4 > len(data):
        raise ValueError("truncated question")
    qtype, qclass = struct.unpack("!HH", data[offset:offset + 4])
    return ".".join(labels), qtype, qclass, offset + 4


def rdata_for(kind, value):
    if kind == "A":
        return ipaddress.IPv4Address(value[0]).packed
    return struct.pack("!H", int(value[0])) + encode_name(value[1])


class NameServer:
    def __init__(self, zone_path, host="0.0.0.0", port=53):
        self.zone_path = zone_path
        self.host, self.port = host, port
        self._records = {}
        self._mtime = None
        self.query_count = 0          # handy for tests: counts valid queries
        self.sock = None
        self._stop = threading.Event()
        self._thread = None
        self._reload(force=True)

    # -- zone handling ----------------------------------------------------
    def _reload(self, force=False):
        try:
            mtime = os.stat(self.zone_path).st_mtime
        except OSError as exc:
            if force:
                raise
            log.error("cannot stat zone file: %s", exc)
            return
        if force or mtime != self._mtime:
            self._records = load_zone(self.zone_path)
            self._mtime = mtime
            log.info("zone loaded: %d record sets from %s", len(self._records), self.zone_path)

    # -- query handling ---------------------------------------------------
    def build_response(self, data):
        """Return the response datagram for ``data`` (None = drop silently)."""
        if len(data) < 12:
            return None
        qid, flags, qdcount, _, _, _ = struct.unpack("!HHHHHH", data[:12])
        if flags & 0x8000:                      # it's a response, not a query
            return None
        opcode = (flags >> 11) & 0xF
        rd = flags & 0x0100
        base = 0x8000 | (opcode << 11) | 0x0400 | rd   # QR + AA

        def header_only(rcode):
            return struct.pack("!HHHHHH", qid, base | rcode, 0, 0, 0, 0)

        if opcode != 0:
            return header_only(RCODE_NOTIMP)
        if qdcount != 1:
            return header_only(RCODE_FORMERR)
        try:
            qname, qtype, qclass, end = parse_question(data)
        except (ValueError, UnicodeDecodeError):
            return header_only(RCODE_FORMERR)

        question = data[12:end]
        self.query_count += 1
        self._reload()
        kind = TYPE_NAMES.get(qtype)
        name = norm(qname)
        exists = any(key[0] == name for key in self._records)
        answers = self._records.get((name, kind), []) if kind and qclass == CLASS_IN else []

        if not exists:
            rcode = RCODE_NXDOMAIN
        else:
            rcode = RCODE_OK
        out = bytearray(struct.pack("!HHHHHH", qid, base | rcode, 1, len(answers), 0, 0))
        out.extend(question)
        for rec in answers:
            rdata = rdata_for(kind, rec["value"])
            out.extend(encode_name(name))
            out.extend(struct.pack("!HHIH", qtype, CLASS_IN, rec["ttl"], len(rdata)))
            out.extend(rdata)
        log.info("query %s %s -> %s, %d answer(s)", qname, kind or qtype,
                 "NXDOMAIN" if rcode == RCODE_NXDOMAIN else "NOERROR", len(answers))
        return bytes(out)

    # -- lifecycle --------------------------------------------------------
    def bind(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.host, self.port))
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        log.info("name server listening on %s:%d/udp", self.host, self.port)

    def serve_forever(self):
        if self.sock is None:
            self.bind()
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                reply = self.build_response(data)
            except Exception:                          # never die on a bad packet
                log.exception("error while handling datagram from %s", addr)
                continue
            if reply:
                try:
                    self.sock.sendto(reply, addr)
                except OSError as exc:
                    log.warning("send to %s failed: %s", addr, exc)

    def start_in_thread(self):
        self.bind()
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self.sock:
            self.sock.close()


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = NameServer(os.environ.get("ZONE_FILE", "/app/zones.txt"),
                        os.environ.get("BIND_HOST", "0.0.0.0"),
                        int(os.environ.get("DNS_PORT", "53")))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
