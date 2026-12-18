"""Persistent storage: accounts, mailboxes, delivered-id fingerprints, attachments.

Everything lives under DATA_DIR:
    state.json                 accounts + mailboxes + delivered fingerprints
    attachments/<msg_id>/<n>   attachment bytes of stored mails
    tmp/                       in-flight uploads (cleaned at startup)

State is written atomically (tmp file + fsync + rename) while holding one lock,
so a crash or restart never leaves a half-written file.
"""
import hashlib
import hmac
import json
import os
import secrets
import shutil
import threading

PBKDF2_ITERATIONS = 100_000


def hash_password(password, salt=None, iterations=PBKDF2_ITERATIONS):
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return {"salt": salt.hex(), "hash": digest.hex(), "iterations": iterations}


def check_password(record, password):
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(record["salt"]), record["iterations"])
    return hmac.compare_digest(digest.hex(), record["hash"])


def fingerprint(mail):
    return {
        "from": mail["from"], "to": mail["to"],
        "subject": mail["subject"], "body": mail["body"],
        "attachments": [[a["name"], a["size"], a["sha256"]] for a in mail["attachments"]],
    }


class Store:
    def __init__(self, data_dir):
        self.dir = data_dir
        self.att_dir = os.path.join(data_dir, "attachments")
        self.tmp_dir = os.path.join(data_dir, "tmp")
        self._path = os.path.join(data_dir, "state.json")
        self._lock = threading.RLock()
        os.makedirs(self.att_dir, exist_ok=True)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)      # leftovers of a crash
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.state = {"accounts": {}, "mailboxes": {}, "delivered": {}}
        if os.path.exists(self._path):
            with open(self._path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            for key in self.state:
                self.state[key] = loaded.get(key, {})

    def _save(self):
        tmp = self._path + ".new"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)

    def new_temp_path(self):
        return os.path.join(self.tmp_dir, secrets.token_hex(8) + ".part")

    # -- accounts ---------------------------------------------------------
    def create_account(self, user, password):
        """True if created, False if the name is taken."""
        with self._lock:
            if user in self.state["accounts"]:
                return False
            self.state["accounts"][user] = hash_password(password)
            self.state["mailboxes"].setdefault(user, {})
            try:
                self._save()
            except OSError:
                del self.state["accounts"][user]
                raise
            return True

    def verify_login(self, user, password):
        with self._lock:
            record = self.state["accounts"].get(user)
        if record is None:
            hash_password(password)           # keep timing similar for unknown users
            return False
        return check_password(record, password)

    def user_exists(self, user):
        with self._lock:
            return user in self.state["accounts"]

    # -- mails --------------------------------------------------------------
    def _att_path(self, msg_id, index):
        return os.path.join(self.att_dir, msg_id, str(index))

    def store_mail(self, mail, temp_files):
        """Deliver ``mail`` to its recipient.

        Returns 'stored', 'duplicate' (same id + same content: success, no second
        copy) or 'conflict' (same id, different content). On 'stored' the temp
        files are moved into the attachment store; otherwise they are left for
        the caller to delete.
        """
        msg_id, user = mail["msg_id"], mail["_user"]
        record = {k: v for k, v in mail.items() if k != "_user"}
        record["read"] = False
        fp = fingerprint(record)
        with self._lock:
            known = self.state["delivered"].get(msg_id)
            if known is not None:
                return "duplicate" if known == fp else "conflict"
            moved = []
            try:
                if temp_files:
                    os.makedirs(os.path.join(self.att_dir, msg_id), exist_ok=True)
                    for index, temp in enumerate(temp_files):
                        target = self._att_path(msg_id, index)
                        os.replace(temp, target)
                        moved.append(target)
                self.state["mailboxes"].setdefault(user, {})[msg_id] = record
                self.state["delivered"][msg_id] = fp
                self._save()
            except OSError:
                self.state["mailboxes"].get(user, {}).pop(msg_id, None)
                self.state["delivered"].pop(msg_id, None)
                for path in moved:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                shutil.rmtree(os.path.join(self.att_dir, msg_id), ignore_errors=True)
                raise
            return "stored"

    def list_mails(self, user):
        with self._lock:
            return [{"msg_id": m["msg_id"], "from": m["from"], "to": m["to"],
                     "subject": m["subject"], "read": bool(m["read"])}
                    for m in self.state["mailboxes"].get(user, {}).values()]

    def fetch_mail(self, user, msg_id):
        """Return a copy of the mail (marked read and persisted) or None."""
        with self._lock:
            mail = self.state["mailboxes"].get(user, {}).get(msg_id)
            if mail is None:
                return None
            if not mail["read"]:
                mail["read"] = True
                try:
                    self._save()
                except OSError:
                    mail["read"] = False
                    raise
            return json.loads(json.dumps(mail))

    def attachment_paths(self, msg_id, count):
        return [self._att_path(msg_id, i) for i in range(count)]

    def delete_mail(self, user, msg_id):
        with self._lock:
            box = self.state["mailboxes"].get(user, {})
            mail = box.pop(msg_id, None)
            if mail is None:
                return False
            try:
                self._save()
            except OSError:
                box[msg_id] = mail
                raise
            shutil.rmtree(os.path.join(self.att_dir, msg_id), ignore_errors=True)
            return True
