"""MiniMail client library (used by the CLI, the tests and the benchmark)."""
import os
import socket
import time
import uuid

from common.protocol import (IO_TIMEOUT, ProtocolError, recv_file, recv_message, safe_remove,
                             send_file, send_message, sha256_of_file)

SEND_REPLY_TIMEOUT = 45.0     # origin server may spend up to ~10 s per relay step


class ClientError(Exception):
    """Transport-level failure: the connection is closed, log in again."""


class MiniMailClient:
    def __init__(self, host, port=2525, download_dir="downloads"):
        self.host, self.port, self.download_dir = host, int(port), download_dir
        self.sock = None
        self.user = None
        self._retry_ids = {}          # mail signature -> msg_id kept after a 451 / lost connection

    # -- connection ---------------------------------------------------------
    def connect(self):
        self.close()
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=IO_TIMEOUT)
        except OSError as exc:
            raise ClientError("cannot connect to %s:%s: %s" % (self.host, self.port, exc)) from exc

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock, self.user = None, None

    def _fail(self, exc):
        self.close()
        if isinstance(exc, TimeoutError):
            raise ClientError("timed out waiting for the server; connection closed, log in again")
        raise ClientError("connection problem: %s" % (exc or type(exc).__name__))

    def request(self, message, timeout=IO_TIMEOUT):
        if self.sock is None:
            self.connect()
        try:
            send_message(self.sock, message)
            return recv_message(self.sock, first_timeout=timeout)
        except (OSError, ProtocolError) as exc:
            self._fail(exc)

    # -- account --------------------------------------------------------------
    def register(self, user, password):
        return self.request({"type": "REGISTER", "user": user, "password": password})

    def login(self, user, password):
        resp = self.request({"type": "LOGIN", "user": user, "password": password})
        if resp.get("code") == 200:
            self.user = user
        return resp

    def quit(self):
        try:
            if self.sock is not None:
                return self.request({"type": "QUIT"})
        except ClientError:
            pass
        finally:
            self.close()

    # -- mail -----------------------------------------------------------------
    def list(self):
        return self.request({"type": "LIST"})

    def delete(self, msg_id):
        return self.request({"type": "DELETE", "msg_id": msg_id})

    def send(self, to, subject="", body="", attachments=(), msg_id=None, declared=None):
        """Send a mail. ``attachments`` are file paths. Returns the final reply.

        After a 451 or a lost connection the same mail sent again re-uses its
        msg_id so the destination cannot create a duplicate.
        ``declared`` (testing only) overrides the announced attachment info.
        """
        paths = list(attachments)
        signature = (to, subject, body, tuple(paths))
        msg_id = msg_id or self._retry_ids.get(signature) or str(uuid.uuid4())
        info = declared or [{"name": os.path.basename(p), "size": os.path.getsize(p),
                             "sha256": sha256_of_file(p)} for p in paths]
        msg = {"type": "SEND", "msg_id": msg_id, "to": to, "subject": subject, "body": body,
               "attachments": info}
        if self.sock is None:
            self.connect()
        try:
            send_message(self.sock, msg)
            resp = recv_message(self.sock, first_timeout=SEND_REPLY_TIMEOUT)
            if resp.get("code") == 202:
                for path in paths:
                    send_file(self.sock, path)
                resp = recv_message(self.sock, first_timeout=SEND_REPLY_TIMEOUT)
        except (OSError, ProtocolError) as exc:
            self._retry_ids[signature] = msg_id
            self._fail(exc)
        if resp.get("code") == 451:
            self._retry_ids[signature] = msg_id
        else:
            self._retry_ids.pop(signature, None)
        resp.setdefault("msg_id", msg_id)
        return resp

    def fetch(self, msg_id):
        """Returns (response, saved_paths, errors). Attachments are saved to
        download_dir/<msg_id>/ only if size and SHA-256 are correct."""
        if self.sock is None:
            self.connect()
        try:
            send_message(self.sock, {"type": "FETCH", "msg_id": msg_id})
            resp = recv_message(self.sock)
            if resp.get("code") != 200:
                return resp, [], []
            folder = os.path.join(self.download_dir, msg_id)
            saved, errors, temps = [], [], []
            try:
                os.makedirs(folder, exist_ok=True)
                for index, att in enumerate(resp["mail"]["attachments"]):
                    temp = os.path.join(folder, ".part%d" % index)
                    temps.append(temp)
                    digest = recv_file(self.sock, att["size"], temp)
                    if digest != att["sha256"]:
                        errors.append("SHA-256 mismatch for %s" % att["name"])
                        safe_remove(temp)
                        continue
                    final = os.path.join(folder, "%d_%s" % (index, os.path.basename(att["name"])))
                    os.replace(temp, final)
                    saved.append(final)
            finally:
                for temp in temps:
                    safe_remove(temp)
            return resp, saved, errors
        except (OSError, ProtocolError) as exc:
            self._fail(exc)
