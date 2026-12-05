"""Encrypted full-configuration backup and restore.

Backs up every configuration table (settings incl. API keys, users, Kasa/Shelly
devices, workflows, schedules). Event history and the weather cache are
deliberately excluded.

File format (all integers big-endian):
    header  = magic(8) | version(1) | log2_n(1) | r(1) | p(1) | salt(16) | nonce(12)
    body    = AES-256-GCM(key=scrypt(password, salt), nonce, gzip(json payload), aad=header)

Everything here is synchronous (stdlib sqlite3) so it can be shared by the web
router (via asyncio.to_thread) and the command-line tool.
"""
import gzip
import json
import os
import sqlite3
import struct
from datetime import datetime, timezone

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"HSNBAK01"
FILE_VERSION = 1
PAYLOAD_FORMAT = "ham-shack-navigator-backup"
PAYLOAD_VERSION = 1
FILE_EXTENSION = ".hsnbak"

_HEADER = struct.Struct(">8sBBBB16s12s")
_SCRYPT_LOG2_N = 17   # 128 MiB, ~1 s on a Raspberry Pi 4
_SCRYPT_R = 8
_SCRYPT_P = 1
_MAX_LOG2_N = 20      # refuse files demanding absurd KDF cost

MIN_PASSWORD_LEN = 8
MAX_FILE_BYTES = 10 * 1024 * 1024

# Parent tables first; restore deletes in reverse order and inserts in this order.
BACKUP_TABLES = [
    "users",
    "settings",
    "kasa_devices",
    "kasa_ports",
    "shelly_devices",
    "shelly_channels",
    "workflows",
    "workflow_steps",
    "scheduled_workflows",
    "shutdown_steps",
]


class BackupError(Exception):
    """User-facing error (bad password, corrupt file, invalid contents)."""


def db_path() -> str:
    url = os.getenv("DATABASE_URL", "sqlite+aiosqlite:////data/shack_weather.db")
    prefix = url.split("///", 1)
    if len(prefix) != 2 or not url.startswith("sqlite"):
        raise RuntimeError(f"Unsupported DATABASE_URL for backup: {url}")
    return prefix[1]


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


# ── Encryption ──────────────────────────────────────────────────────────────

def _derive_key(password: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    kdf = Scrypt(salt=salt, length=32, n=2 ** log2_n, r=r, p=p)
    return kdf.derive(password.encode("utf-8"))


def encrypt(payload: dict, password: str) -> bytes:
    if len(password) < MIN_PASSWORD_LEN:
        raise BackupError(f"Password must be at least {MIN_PASSWORD_LEN} characters")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    header = _HEADER.pack(MAGIC, FILE_VERSION, _SCRYPT_LOG2_N, _SCRYPT_R, _SCRYPT_P, salt, nonce)
    key = _derive_key(password, salt, _SCRYPT_LOG2_N, _SCRYPT_R, _SCRYPT_P)
    plaintext = gzip.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return header + AESGCM(key).encrypt(nonce, plaintext, header)


def decrypt(blob: bytes, password: str) -> dict:
    if len(blob) > MAX_FILE_BYTES:
        raise BackupError("File is too large to be a Ham Shack Navigator backup")
    if len(blob) < _HEADER.size + 16 or not blob.startswith(MAGIC):
        raise BackupError("Not a Ham Shack Navigator backup file")
    magic, version, log2_n, r, p, salt, nonce = _HEADER.unpack_from(blob)
    if version != FILE_VERSION:
        raise BackupError(f"Unsupported backup file version {version}")
    if not (10 <= log2_n <= _MAX_LOG2_N) or not (1 <= r <= 32) or not (1 <= p <= 16):
        raise BackupError("Backup file header is invalid")
    header = blob[:_HEADER.size]
    key = _derive_key(password, salt, log2_n, r, p)
    try:
        plaintext = AESGCM(key).decrypt(nonce, blob[_HEADER.size:], header)
    except InvalidTag:
        raise BackupError("Incorrect password, or the backup file is corrupted")
    try:
        payload = json.loads(gzip.decompress(plaintext))
    except Exception:
        raise BackupError("Backup contents could not be read")
    _validate_payload(payload)
    return payload


def _validate_payload(payload) -> None:
    if not isinstance(payload, dict) or payload.get("format") != PAYLOAD_FORMAT:
        raise BackupError("Backup contents are not in the expected format")
    if payload.get("format_version", 0) > PAYLOAD_VERSION:
        raise BackupError("Backup was made by a newer version of Ham Shack Navigator")
    tables = payload.get("tables")
    if not isinstance(tables, dict):
        raise BackupError("Backup contains no table data")
    for name, rows in tables.items():
        if name not in BACKUP_TABLES:
            raise BackupError(f"Backup contains unexpected table '{name}'")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise BackupError(f"Backup data for '{name}' is malformed")
    if "settings" not in tables or "users" not in tables:
        raise BackupError("Backup is missing settings or user data")
    admins = [u for u in tables["users"] if u.get("role") == "admin" and u.get("is_active", 1)]
    if not admins:
        raise BackupError("Backup contains no active admin user; restoring it would lock you out")


# ── Snapshot / restore ──────────────────────────────────────────────────────

def build_payload() -> dict:
    conn = _connect()
    try:
        existing = _existing_tables(conn)
        conn.execute("BEGIN")  # consistent snapshot across tables
        tables = {}
        for table in BACKUP_TABLES:
            if table not in existing:
                continue
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            tables[table] = [dict(r) for r in rows]
        conn.execute("COMMIT")
    finally:
        conn.close()
    return {
        "format": PAYLOAD_FORMAT,
        "format_version": PAYLOAD_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tables": tables,
    }


def create_backup(password: str) -> bytes:
    return encrypt(build_payload(), password)


def summarize(payload: dict) -> dict:
    tables = payload["tables"]
    return {
        "created_at": payload.get("created_at"),
        "counts": {t: len(tables.get(t, [])) for t in BACKUP_TABLES if t in tables},
        "settings_keys": sorted(r.get("key", "") for r in tables.get("settings", [])),
        "users": [{"email": u.get("email"), "role": u.get("role")} for u in tables.get("users", [])],
    }


def restore_payload(payload: dict) -> dict:
    """Replace all configuration tables with the backup's contents (atomic)."""
    tables = payload["tables"]
    conn = _connect()
    try:
        existing = _existing_tables(conn)
        conn.execute("PRAGMA foreign_keys=OFF")  # must be set outside a transaction
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in reversed(BACKUP_TABLES):
                if table in existing and table in tables:
                    conn.execute(f'DELETE FROM "{table}"')
            restored = {}
            for table in BACKUP_TABLES:
                if table not in existing or table not in tables:
                    continue
                valid_cols = set(_table_columns(conn, table))
                count = 0
                for row in tables[table]:
                    # Only columns that exist in the current schema (also guards
                    # against injection via column names in a crafted file).
                    cols = [c for c in row if c in valid_cols]
                    if not cols:
                        continue
                    col_sql = ", ".join(f'"{c}"' for c in cols)
                    placeholders = ", ".join("?" for _ in cols)
                    conn.execute(
                        f'INSERT INTO "{table}" ({col_sql}) VALUES ({placeholders})',
                        [row[c] for c in cols],
                    )
                    count += 1
                restored[table] = count
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise BackupError(
                    f"Backup has {len(violations)} broken references between tables; nothing was changed"
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    except sqlite3.IntegrityError as e:
        raise BackupError(f"Backup data conflicts with the database schema: {e}")
    finally:
        conn.close()
    return restored


def restore_backup(blob: bytes, password: str) -> dict:
    return restore_payload(decrypt(blob, password))
