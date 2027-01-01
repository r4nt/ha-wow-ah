"""Encrypted local secret vault stored strictly inside /data/vault (mode 0700/0600)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

_NAMESPACE_RE = re.compile(r"\A[a-z0-9][a-z0-9_\-]{0,63}\Z")


class VaultError(RuntimeError):
    """Raised on invalid vault key, namespace, or tampered ciphertext."""


class SecretVault:
    """Authenticated-encryption JSON vault backed by atomic 0600 files in /data/vault."""

    def __init__(self, vault_dir: Path) -> None:
        self._dir = vault_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        self._key_path = self._dir / ".master.key"
        self._fernet = Fernet(self._load_or_create_key())

    def _load_or_create_key(self) -> bytes:
        if self._key_path.is_file():
            os.chmod(self._key_path, 0o600)
            return self._key_path.read_bytes().strip()

        key = Fernet.generate_key()
        tmp_path = self._key_path.with_suffix(f".key.tmp.{secrets.token_hex(6)}")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(key)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            try:
                os.link(tmp_path, self._key_path)
            except FileExistsError:
                os.chmod(self._key_path, 0o600)
                return self._key_path.read_bytes().strip()
            os.chmod(self._key_path, 0o600)
            return key
        finally:
            tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _atomic_write(path: Path, payload: bytes) -> None:
        tmp_path = path.with_suffix(path.suffix + f".tmp.{secrets.token_hex(6)}")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
            os.chmod(path, 0o600)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    def _ns_path(self, namespace: str) -> Path:
        if not _NAMESPACE_RE.fullmatch(namespace):
            raise VaultError(f"Invalid vault namespace: {namespace!r}")
        return self._dir / f"{namespace}.enc"

    def set_json(self, namespace: str, data: dict[str, Any]) -> None:
        raw = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
        token = self._fernet.encrypt(raw)
        self._atomic_write(self._ns_path(namespace), token)

    def get_json(self, namespace: str) -> dict[str, Any] | None:
        path = self._ns_path(namespace)
        if not path.is_file():
            return None
        try:
            raw = self._fernet.decrypt(path.read_bytes())
        except InvalidToken as exc:
            raise VaultError(f"Failed to decrypt vault namespace {namespace!r}") from exc
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise VaultError(f"Vault namespace {namespace!r} does not contain a JSON object")
        return parsed

    def get_stat_key(self, namespace: str) -> tuple[int, int, int] | None:
        path = self._ns_path(namespace)
        if not path.is_file():
            return None
        st = path.stat()
        return (st.st_mtime_ns, st.st_ino, st.st_size)

    def scoped(self, *namespaces: str) -> SecretVault:
        allowed = frozenset(namespaces)
        for ns in allowed:
            self._ns_path(ns)
        return _ScopedSecretVault(self, allowed)


class _ScopedSecretVault(SecretVault):
    """Fail-closed per-component vault wrapper enforcing namespace isolation."""

    def __init__(self, inner: SecretVault, allowed: frozenset[str]) -> None:
        self._inner = inner
        self._allowed = allowed

    def _check(self, namespace: str) -> str:
        if namespace not in self._allowed:
            raise VaultError(f"Vault namespace {namespace!r} is outside component scope")
        return namespace

    def set_json(self, namespace: str, data: dict[str, Any]) -> None:
        self._inner.set_json(self._check(namespace), data)

    def get_json(self, namespace: str) -> dict[str, Any] | None:
        return self._inner.get_json(self._check(namespace))

    def get_stat_key(self, namespace: str) -> tuple[int, int, int] | None:
        return self._inner.get_stat_key(self._check(namespace))

    def scoped(self, *namespaces: str) -> SecretVault:
        allowed = frozenset(self._check(ns) for ns in namespaces)
        return _ScopedSecretVault(self._inner, allowed)


class AgentTokenManager:
    """Generates, rotates, and verifies a scoped Bearer token with in-memory hash caching."""

    NAMESPACE = "agent_token"
    TOKEN_PREFIX = "haw_"  # noqa: S105

    def __init__(self, vault: SecretVault) -> None:
        self._vault = vault
        self._cached_stat: tuple[int, int, int] | None = None
        self._cached_record: dict[str, Any] | None = None

    def _load_record(self) -> dict[str, Any] | None:
        stat_key = self._vault.get_stat_key(self.NAMESPACE)
        if stat_key is None:
            self._cached_stat = None
            self._cached_record = None
            return None
        if self._cached_record is not None and self._cached_stat == stat_key:
            return self._cached_record
        rec = self._vault.get_json(self.NAMESPACE)
        self._cached_record = rec
        self._cached_stat = stat_key
        return rec

    def is_configured(self) -> bool:
        record = self._load_record()
        return bool(record and record.get("hash") and record.get("salt"))

    def rotate_token(self) -> str:
        plaintext = f"{self.TOKEN_PREFIX}{secrets.token_urlsafe(36)}"
        salt = secrets.token_hex(16)
        digest = self._hash(plaintext, salt)
        record = {"salt": salt, "hash": digest, "prefix": plaintext[: len(self.TOKEN_PREFIX) + 6]}
        self._vault.set_json(self.NAMESPACE, record)
        self._cached_record = record
        self._cached_stat = self._vault.get_stat_key(self.NAMESPACE)
        return plaintext

    def revoke_token(self) -> None:
        record: dict[str, Any] = {"salt": "", "hash": "", "prefix": ""}
        self._vault.set_json(self.NAMESPACE, record)
        self._cached_record = record
        self._cached_stat = self._vault.get_stat_key(self.NAMESPACE)

    def get_token_prefix(self) -> str | None:
        record = self._load_record()
        if not record or not record.get("hash"):
            return None
        prefix = record.get("prefix")
        return str(prefix) if prefix else None

    def verify(self, candidate: str) -> bool:
        if not candidate:
            return False
        record = self._load_record()
        if not record or not record.get("salt") or not record.get("hash"):
            return False
        expected = str(record["hash"])
        actual = self._hash(candidate, str(record["salt"]))
        return hmac.compare_digest(actual, expected)

    @staticmethod
    def _hash(token: str, salt: str) -> str:
        return hashlib.sha256(f"{salt}:{token}".encode()).hexdigest()


class CompanionTokenManager(AgentTokenManager):
    """Write-only scoped upload token exclusively for POST /api/v1/companion/import."""

    NAMESPACE = "companion_upload_token"
    TOKEN_PREFIX = "haw_sync_"  # noqa: S105


class BlizzardCredentialStore:
    """Stores Battle.net OAuth2 client_id and client_secret in /data/vault."""

    NAMESPACE = "blizzard_oauth"

    def __init__(self, vault: SecretVault) -> None:
        self._vault = vault

    def get_credentials(self) -> tuple[str, str] | None:
        env_id = os.environ.get("HA_WOW_AH_BLIZZARD_CLIENT_ID", "").strip()
        env_secret = os.environ.get("HA_WOW_AH_BLIZZARD_CLIENT_SECRET", "").strip()
        if env_id and env_secret:
            return env_id, env_secret
        rec = self._vault.get_json(self.NAMESPACE)
        if not rec:
            return None
        cid = str(rec.get("client_id") or "").strip()
        csec = str(rec.get("client_secret") or "").strip()
        if not cid or not csec:
            return None
        return cid, csec

    def save_credentials(self, client_id: str, client_secret: str) -> None:
        cid = client_id.strip()
        csec = client_secret.strip()
        if not cid or not csec:
            raise ValueError("Both Battle.net Client ID and Client Secret are required")
        self._vault.set_json(self.NAMESPACE, {"client_id": cid, "client_secret": csec})

    def is_configured(self) -> bool:
        return self.get_credentials() is not None

    def masked_client_id(self) -> str | None:
        creds = self.get_credentials()
        if not creds:
            return None
        cid = creds[0]
        if len(cid) <= 8:
            return "*" * len(cid)
        return f"{cid[:4]}…{cid[-4:]}"
