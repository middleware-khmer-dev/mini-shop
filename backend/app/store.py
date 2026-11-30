"""Storage: SQLite for products, settings and orders; plain files for pictures and temporary invoices.

This replaces the Cloudflare KV (products, settings), D1 (orders), R2 (pictures) and the invoice KV.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY,            -- e.g. MS268420, shown to the customer
  token TEXT NOT NULL,            -- secret the customer's device keeps, needed to look the order up
  created_at TEXT NOT NULL,       -- ISO time
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | confirmed | shipped | delivered | cancelled
  customer_name TEXT NOT NULL,
  phone TEXT NOT NULL,
  address TEXT NOT NULL,
  lat REAL,
  lng REAL,
  note TEXT NOT NULL DEFAULT '',
  ship_id TEXT NOT NULL,
  pay_method TEXT NOT NULL,
  subtotal REAL NOT NULL,
  shipping REAL NOT NULL,
  total REAL NOT NULL,
  items TEXT NOT NULL,            -- JSON: [{productId, name, price, qty, variant}]
  paid REAL NOT NULL DEFAULT 0,   -- money received so far (set by the admin or by the Bakong check); total - paid is still due
  qr_md5 TEXT NOT NULL DEFAULT '',  -- MD5 of the dynamic KHQR of this order (Bakong looks the payment up with it)
  qr_due REAL NOT NULL DEFAULT 0,   -- the amount that QR asks for
  qr_expires INTEGER NOT NULL DEFAULT 0  -- when that QR expires (ms since 1970)
);
CREATE INDEX IF NOT EXISTS orders_created ON orders (created_at DESC);
CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,  -- shown as #1000 + id
  token TEXT NOT NULL,            -- secret the customer's device keeps, needed to read the replies
  created_at TEXT NOT NULL,       -- ISO time
  updated_at TEXT NOT NULL,       -- ISO time of the last message or status change
  name TEXT NOT NULL,
  phone TEXT NOT NULL DEFAULT '',
  order_id TEXT NOT NULL DEFAULT '',  -- the order the customer is writing about (MS123456), or ''
  subject TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open'  -- open | pending (waiting for the customer) | closed
);
CREATE INDEX IF NOT EXISTS tickets_updated ON tickets (updated_at DESC);
CREATE TABLE IF NOT EXISTS ticket_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER NOT NULL,
  author TEXT NOT NULL,           -- customer | staff
  name TEXT NOT NULL,
  created_at TEXT NOT NULL,
  body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_messages_ticket ON ticket_messages (ticket_id, id);
"""

IMAGE_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
EXT_IMAGE = {v: k for k, v in IMAGE_EXT.items()}
INVOICE_TTL_SECONDS = 3600

_IMG_ID = re.compile(r"^[a-f0-9]{32}$")


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.images_dir = self.data_dir / "images"
        self.invoices_dir = self.data_dir / "invoices"
        for d in (self.data_dir, self.images_dir, self.invoices_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()  # one writer at a time, so two admins cannot overwrite each other
        self.db = sqlite3.connect(self.data_dir / "shop.db", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        # a database made by an older version: add the columns it lacks
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(orders)")}
        for column, ddl in (("qr_md5", "TEXT NOT NULL DEFAULT ''"), ("qr_due", "REAL NOT NULL DEFAULT 0"), ("qr_expires", "INTEGER NOT NULL DEFAULT 0")):
            if column not in have:
                self.db.execute(f"ALTER TABLE orders ADD COLUMN {column} {ddl}")

    # ---- key/value (products, settings) -------------------------------------------------------
    def get_json(self, key: str, default: Any) -> Any:
        with self.lock:
            row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    def put_json(self, key: str, value: Any) -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, separators=(",", ":"))),
            )

    def load_products(self) -> list[dict]:
        data = self.get_json("products", [])
        return data if isinstance(data, list) else []

    def save_products(self, products: list[dict]) -> None:
        self.put_json("products", products)

    # ---- orders -------------------------------------------------------------------------------
    def query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def execute(self, sql: str, args: tuple = ()) -> None:
        with self.lock:
            self.db.execute(sql, args)

    # ---- support tickets ----------------------------------------------------------------------
    def create_ticket(self, *, token: str, now: str, name: str, phone: str, order_id: str, subject: str, message: str) -> int:
        """A new ticket with its first message (written by the customer), in one transaction."""
        with self.lock:
            self.db.execute("BEGIN")
            try:
                cur = self.db.execute(
                    "INSERT INTO tickets (token, created_at, updated_at, name, phone, order_id, subject, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'open')",
                    (token, now, now, name, phone, order_id, subject),
                )
                ticket_id = int(cur.lastrowid or 0)
                self.db.execute(
                    "INSERT INTO ticket_messages (ticket_id, author, name, created_at, body) VALUES (?, 'customer', ?, ?, ?)",
                    (ticket_id, name, now, message),
                )
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        return ticket_id

    def add_ticket_message(self, ticket_id: int, *, author: str, name: str, now: str, body: str, status: str | None = None) -> None:
        """Another message on a ticket; `status` (if given) is the ticket's new status."""
        with self.lock:
            self.db.execute("BEGIN")
            try:
                self.db.execute("INSERT INTO ticket_messages (ticket_id, author, name, created_at, body) VALUES (?, ?, ?, ?, ?)", (ticket_id, author, name, now, body))
                if status:
                    self.db.execute("UPDATE tickets SET updated_at = ?, status = ? WHERE id = ?", (now, status, ticket_id))
                else:
                    self.db.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (now, ticket_id))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    # ---- pictures -----------------------------------------------------------------------------
    def put_image(self, content_type: str, data: bytes) -> str:
        image_id = secrets.token_hex(16)
        (self.images_dir / f"{image_id}.{IMAGE_EXT[content_type]}").write_bytes(data)
        return image_id

    def get_image(self, image_id: str) -> tuple[bytes, str] | None:
        if not _IMG_ID.match(image_id):
            return None
        for ext, ctype in EXT_IMAGE.items():
            path = self.images_dir / f"{image_id}.{ext}"
            if path.is_file():
                return path.read_bytes(), ctype
        return None

    def delete_image(self, image_id: str) -> None:
        if not _IMG_ID.match(image_id):
            return
        for ext in EXT_IMAGE:
            (self.images_dir / f"{image_id}.{ext}").unlink(missing_ok=True)

    # ---- temporary invoices (deleted one hour after upload) -------------------------------------
    def _purge_invoices(self) -> None:
        cutoff = time.time() - INVOICE_TTL_SECONDS
        for p in self.invoices_dir.iterdir():
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass

    def put_invoice(self, name: str, data: bytes) -> None:
        self._purge_invoices()
        (self.invoices_dir / name).write_bytes(data)

    def get_invoice(self, name: str) -> bytes | None:
        self._purge_invoices()
        path = self.invoices_dir / name
        return path.read_bytes() if path.is_file() else None
