"""Identity store: where this machine keeps its keys (SEC-003, SEC-004, ARCH-008).

What changed and why
--------------------
* The old file kept the Fernet key as readable JSON.  Now every secret lives in
  an encrypted "blob".  On Windows the blob is wrapped with DPAPI in
  *machine* scope: the file is useless if copied to another PC.  The identity
  folder is also locked to Administrators/SYSTEM with an ACL.
  (Honest limit: any process running as Administrator/SYSTEM on that PC can still
  use the key.  Protection at rest is not protection from a compromised host.)
* The operator password now does real work.  It protects an **Ed25519 admin
  private key**.  Dangerous remote commands must carry a signature made with
  that key.  Endpoints only hold the matching *public* key, so stealing an
  endpoint's identity lets an attacker read traffic but NOT issue shutdown,
  restart or kill commands.
* The file is versioned (`schema_version`).  A legacy plain-text file is
  migrated automatically; the old copy is kept as `lab_secret.json.legacy`
  until you delete it with `delete_legacy_backup()`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from . import sysutil
from .logs import get_logger

log = get_logger("Identity")
SCHEMA = 2
PBKDF2_ROUNDS = 600_000


class IdentityError(Exception):
    """Raised with a message that is safe to show to the operator."""


# --------------------------------------------------------------------------
# Protectors: how the secret blob is wrapped on disk
# --------------------------------------------------------------------------
class PlainProtector:
    name = "none"

    def protect(self, data: bytes) -> bytes:
        return data

    def unprotect(self, data: bytes) -> bytes:
        return data


class DpapiProtector:
    """Windows Data Protection API, machine scope (UNTESTED outside Windows)."""
    name = "dpapi-machine"

    def _call(self, data: bytes, protect: bool) -> bytes:
        import ctypes
        from ctypes import wintypes

        class Blob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        blob_in = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
        blob_out = Blob()
        flags = 0x1 | 0x4  # UI_FORBIDDEN | LOCAL_MACHINE
        crypt32 = ctypes.windll.crypt32
        fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
        ok = fn(ctypes.byref(blob_in), None, None, None, None, flags, ctypes.byref(blob_out))
        if not ok:
            raise IdentityError("Windows could not " + ("protect" if protect else "unprotect")
                                + " the identity data (wrong machine?).")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)

    def protect(self, data: bytes) -> bytes:
        return self._call(data, True)

    def unprotect(self, data: bytes) -> bytes:
        return self._call(data, False)


def default_protector():
    return DpapiProtector() if sysutil.IS_WINDOWS else PlainProtector()


_PROTECTORS = {"none": PlainProtector, "dpapi-machine": DpapiProtector}


# --------------------------------------------------------------------------
# Password hashing
# --------------------------------------------------------------------------
def hash_password(password: str, rounds: int = PBKDF2_ROUNDS) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if len(parts) == 4:  # new format
            _, rounds, salt_hex, hash_hex = parts
            rounds_i = int(rounds)
        elif len(parts) == 2:  # legacy "salt$hash" (100k rounds)
            salt_hex, hash_hex = parts
            rounds_i = 100_000
        else:
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), rounds_i)
        return hmac.compare_digest(digest.hex(), hash_hex)  # constant-time compare
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class Identity:
    school_name: str = "UNIOSUN"
    lab_name: str = "FOCIT Lab"
    bench: str = ""
    log_path: str | None = None
    password_hash: str = ""
    created_at: str = ""
    last_modified: str = ""
    admin_public_key: str = ""     # PEM, safe to distribute to endpoints
    # --- secrets (stored inside the protected blob) ---
    secret_key: str = ""           # shared Fernet key (encryption of all traffic)
    admin_private_key: str = ""    # PEM encrypted with the operator password

    SECRET_FIELDS = ("secret_key", "admin_private_key")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def fingerprint(public_pem: str) -> str:
    return hashlib.sha256(public_pem.strip().encode()).hexdigest()[:16]


class IdentityStore:
    def __init__(self, path: Path, protector=None):
        self.path = Path(path)
        self.protector = protector or default_protector()
        self._lock = threading.RLock()

    # -- persistence -----------------------------------------------------
    def exists(self) -> bool:
        return self.path.exists()

    @property
    def legacy_backup(self) -> Path:
        return self.path.with_name(self.path.name + ".legacy")

    def load(self) -> Identity:
        with self._lock:
            if not self.path.exists():
                return Identity()
            sysutil.unhide_file(self.path)
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise IdentityError(f"Identity file unreadable: {exc}") from exc
            finally:
                sysutil.hide_file(self.path)
            if raw.get("schema_version") != SCHEMA:
                return self._migrate_legacy(raw)
            ident = Identity(**{k: v for k, v in raw.get("meta", {}).items()
                                if k in Identity.__dataclass_fields__})
            blob = raw.get("secrets_blob")
            if blob:
                protector = _PROTECTORS.get(raw.get("protection", "none"), PlainProtector)()
                try:
                    secrets = json.loads(protector.unprotect(base64.b64decode(blob)))
                except (ValueError, IdentityError) as exc:
                    raise IdentityError("Could not unlock the identity secrets on this machine.") from exc
                for k in Identity.SECRET_FIELDS:
                    setattr(ident, k, secrets.get(k, ""))
            return ident

    def _migrate_legacy(self, raw: dict) -> Identity:
        log.warning("Migrating legacy identity file to protected format.")
        ident = Identity(**{k: raw[k] for k in ("school_name", "lab_name", "bench", "log_path",
                                                "password_hash", "created_at", "last_modified",
                                                "secret_key") if k in raw})
        ident.password_hash = ident.password_hash or ""
        if not self.legacy_backup.exists():
            try:
                self.legacy_backup.write_text(json.dumps(raw, indent=4), encoding="utf-8")
                sysutil.restrict_to_admins(self.legacy_backup)
            except OSError:
                pass
        self.save(ident)
        return ident

    def save(self, ident: Identity) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            sysutil.restrict_to_admins(self.path.parent)
            ident.last_modified = _now()
            ident.created_at = ident.created_at or ident.last_modified
            secrets = {k: getattr(ident, k) for k in Identity.SECRET_FIELDS}
            meta = {k: v for k, v in asdict(ident).items() if k not in Identity.SECRET_FIELDS}
            doc = {"schema_version": SCHEMA, "protection": self.protector.name, "meta": meta,
                   "secrets_blob": base64.b64encode(
                       self.protector.protect(json.dumps(secrets).encode())).decode()}
            sysutil.unhide_file(self.path)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(doc, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            sysutil.restrict_to_admins(self.path) if not sysutil.IS_WINDOWS else None
            sysutil.hide_file(self.path)

    def delete_legacy_backup(self) -> bool:
        try:
            self.legacy_backup.unlink()
            return True
        except FileNotFoundError:
            return False

    # -- state queries ---------------------------------------------------
    def is_first_run(self) -> bool:
        try:
            return not self.load().password_hash
        except IdentityError:
            return True

    def has_key(self) -> bool:
        try:
            return bool(self.load().secret_key)
        except IdentityError:
            return False

    def status(self) -> dict:
        try:
            i = self.load()
        except IdentityError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "has_key": bool(i.secret_key), "has_password": bool(i.password_hash),
                "has_admin_public_key": bool(i.admin_public_key),
                "has_admin_private_key": bool(i.admin_private_key),
                "admin_key_fingerprint": fingerprint(i.admin_public_key) if i.admin_public_key else "",
                "school_name": i.school_name, "lab_name": i.lab_name, "bench": i.bench,
                "protection": self.protector.name, "legacy_backup_exists": self.legacy_backup.exists()}

    # -- configuration ---------------------------------------------------
    def create(self, password: str, school: str, lab: str, bench: str = "", log_path: str | None = None) -> Identity:
        """First-time setup.  Keeps an existing key if there is one."""
        if not password:
            raise IdentityError("Password must not be empty.")
        try:
            ident = self.load()
        except IdentityError:
            ident = Identity()
        ident.school_name, ident.lab_name, ident.bench = school, lab, bench
        ident.log_path = log_path or None
        ident.password_hash = hash_password(password)
        self.save(ident)
        return ident

    def check_password(self, password: str) -> bool:
        return verify_password(password, self.load().password_hash)

    def update_meta(self, **fields) -> None:
        ident = self.load()
        for k, v in fields.items():
            if k in ("school_name", "lab_name", "bench", "log_path"):
                setattr(ident, k, v)
        self.save(ident)

    # -- shared Fernet key -------------------------------------------------
    def generate_key(self) -> str:
        ident = self.load()
        ident.secret_key = Fernet.generate_key().decode()
        self.save(ident)
        return ident.secret_key

    def fernet(self) -> Fernet | None:
        try:
            key = self.load().secret_key
            return Fernet(key.encode()) if key else None
        except (IdentityError, ValueError):
            return None

    def import_key(self, source: Path | str) -> None:
        """Accepts a bare Fernet key file OR a JSON key bundle produced by export_key_bundle."""
        path = Path(source)
        if path.is_dir():
            path = path / "secret.key"
        if not path.is_file():
            raise IdentityError("Could not find the secret.key file. Check the path.")
        text = path.read_text(encoding="utf-8").strip()
        key, pub = text, ""
        if text.startswith("{"):
            try:
                doc = json.loads(text)
                key, pub = doc["fernet_key"], doc.get("admin_public_key", "")
            except (json.JSONDecodeError, KeyError) as exc:
                raise IdentityError("The key bundle is damaged.") from exc
        try:
            Fernet(key.encode())
        except ValueError as exc:
            raise IdentityError("That file does not contain a valid key.") from exc
        if pub:
            try:
                serialization.load_pem_public_key(pub.encode())
            except ValueError as exc:
                raise IdentityError("The admin public key in the bundle is invalid.") from exc
        ident = self.load()
        ident.secret_key = key
        if pub:
            ident.admin_public_key = pub
        self.save(ident)

    def export_key_bundle(self, destination: Path | str) -> Path:
        ident = self.load()
        if not ident.secret_key:
            raise IdentityError("No secret key to export. Generate one first.")
        dest = Path(destination)
        target = dest / "secret.key" if dest.is_dir() or not dest.suffix else dest
        target.parent.mkdir(parents=True, exist_ok=True)
        bundle = {"version": 2, "fernet_key": ident.secret_key, "admin_public_key": ident.admin_public_key}
        target.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return target

    # -- admin signing keys (Ed25519) -----------------------------------------
    def create_admin_keys(self, password: str) -> str:
        """Generate the signing key pair; the private half is encrypted with `password`."""
        if not password:
            raise IdentityError("A password is required to protect the admin key.")
        priv = Ed25519PrivateKey.generate()
        ident = self.load()
        ident.admin_private_key = priv.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(password.encode())).decode()
        ident.admin_public_key = priv.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        self.save(ident)
        return ident.admin_public_key

    def sign(self, data: bytes, password: str) -> str:
        ident = self.load()
        if not ident.admin_private_key:
            raise IdentityError("This machine has no admin signing key. Create one first.")
        try:
            priv = serialization.load_pem_private_key(ident.admin_private_key.encode(), password.encode())
        except (ValueError, TypeError) as exc:
            raise IdentityError("Wrong administrator password.") from exc
        return base64.b64encode(priv.sign(data)).decode()  # type: ignore[union-attr]

    def admin_public_key(self) -> str:
        try:
            return self.load().admin_public_key
        except IdentityError:
            return ""


def verify_signature(public_pem: str, data: bytes, signature_b64: str) -> bool:
    try:
        pub = serialization.load_pem_public_key(public_pem.encode())
        if not isinstance(pub, Ed25519PublicKey):
            return False
        pub.verify(base64.b64decode(signature_b64), data)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False
