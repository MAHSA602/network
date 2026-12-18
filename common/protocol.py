"""Wire protocol helpers shared by the mail server, the client and the tests.

Frame format (see "Message contract" in the project statement):

    4-byte unsigned big-endian length | UTF-8 JSON payload (1 .. 1 MiB bytes)

Attachment bytes are the only thing sent *outside* this framing: they follow a
202 response / the JSON that announced them, raw, exactly ``size`` bytes each.
"""
import hashlib
import json
import os
import re
import socket
import struct
import uuid

MAX_PAYLOAD = 1_048_576          # 1 MiB
CHUNK = 64 * 1024
IO_TIMEOUT = 10.0                # seconds: partial frame / file bytes / replies
MAX_ATTACHMENT_BYTES = 256 * 1024 * 1024

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ProtocolError(Exception):
    """Base class for framing problems."""


class FrameError(ProtocolError):
    """Length prefix outside 1..MAX_PAYLOAD. The stream is unusable afterwards."""


class JsonError(ProtocolError):
    """Payload was received completely but is not a JSON object. Stream is fine."""


# --------------------------------------------------------------------------
# framing
# --------------------------------------------------------------------------
def recv_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("Connection closed")
        data.extend(chunk)
    return bytes(data)


def recv_message(sock, first_timeout=IO_TIMEOUT, rest_timeout=IO_TIMEOUT):
    """Read one framed JSON object.

    ``first_timeout`` bounds the wait for the first byte of the frame (idle
    time between messages); ``rest_timeout`` bounds the wait for the remaining
    bytes once a frame has started (a half-sent frame must not hang us).
    Raises TimeoutError / ConnectionError / FrameError / JsonError.
    """
    sock.settimeout(first_timeout)
    first = sock.recv(1)
    if not first:
        raise ConnectionError("Connection closed")
    sock.settimeout(rest_timeout)
    header = first + recv_exact(sock, 3)
    length = struct.unpack("!I", header)[0]
    if not 0 < length <= MAX_PAYLOAD:
        raise FrameError("Invalid frame length %d" % length)
    payload = recv_exact(sock, length)
    try:
        message = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise JsonError("Invalid JSON") from exc
    if not isinstance(message, dict):
        raise JsonError("Expected a JSON object")
    return message


def encode_message(message):
    if not isinstance(message, dict):
        raise ValueError("Expected a JSON object")
    payload = json.dumps(
        message, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    if not 0 < len(payload) <= MAX_PAYLOAD:
        raise ValueError("Invalid frame length")
    return struct.pack("!I", len(payload)) + payload


def send_message(sock, message, timeout=IO_TIMEOUT):
    sock.settimeout(timeout)
    sock.sendall(encode_message(message))


# --------------------------------------------------------------------------
# raw file bytes
# --------------------------------------------------------------------------
def send_file(sock, path, timeout=IO_TIMEOUT):
    """Stream a file in chunks. Each sendall() gets a fresh timeout, so a big
    file on a lossy link is not killed by a single global deadline."""
    sock.settimeout(timeout)
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            sock.sendall(chunk)


def recv_file(sock, size, temp_path, timeout=IO_TIMEOUT):
    """Receive exactly ``size`` bytes into ``temp_path``; return hex SHA-256.

    ``timeout`` applies to every recv(): 10 s without any data aborts.
    """
    digest = hashlib.sha256()
    remaining = size
    sock.settimeout(timeout)
    with open(temp_path, "wb") as fh:
        while remaining > 0:
            chunk = sock.recv(min(CHUNK, remaining))
            if not chunk:
                raise ConnectionError("Connection closed")
            fh.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def sha256_of_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


# --------------------------------------------------------------------------
# validation helpers
# --------------------------------------------------------------------------
def is_uuid(value):
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def split_address(address):
    """'bob@b.test' -> ('bob', 'b.test'); None if malformed."""
    if not isinstance(address, str) or address.count("@") != 1:
        return None
    local, domain = address.split("@")
    if not local or not domain or any(c.isspace() for c in address):
        return None
    domain = domain.lower()
    if domain.endswith("."):
        domain = domain[:-1]
    try:
        if len(domain.encode("ascii")) > 253:
            return None
    except UnicodeEncodeError:
        return None
    labels = domain.split(".")
    if any(not label or len(label) > 63 or
           not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
           for label in labels):
        return None
    return local, domain


def parse_attachments(value):
    """Validate the ``attachments`` field; return a normalised list or raise
    ValueError. Items keep exactly name/size/sha256."""
    if not isinstance(value, list):
        raise ValueError("attachments must be an array")
    result = []
    total = 0
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("attachment must be an object")
        name, size, digest = item.get("name"), item.get("size"), item.get("sha256")
        if not isinstance(name, str) or not name or name in (".", ".."):
            raise ValueError("invalid attachment name")
        if "/" in name or "\\" in name or "\x00" in name:
            raise ValueError("attachment name must not contain a path")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError("invalid attachment size")
        if not isinstance(digest, str) or not _SHA256_RE.match(digest):
            raise ValueError("invalid attachment sha256")
        total += size
        if size > MAX_ATTACHMENT_BYTES or total > MAX_ATTACHMENT_BYTES:
            raise ValueError("attachments too large")
        result.append({"name": name, "size": size, "sha256": digest})
    return result
