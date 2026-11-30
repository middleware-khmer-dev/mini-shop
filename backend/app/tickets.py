"""Support tickets: a customer reports a problem, the shop's staff reads it in the admin and replies.

Pure helpers (input cleaning and JSON shapes). The SQL lives in store.py, the routes in main.py.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

STATUSES = ("open", "pending", "closed")  # pending = staff replied, waiting for the customer
NUMBER_BASE = 1000  # the first ticket is #1001
MAX_MESSAGE = 2000
MAX_SUBJECT = 80
MAX_NAME = 80
MAX_PHONE = 40


def number(ticket_id: int) -> int:
    return NUMBER_BASE + ticket_id


def _text(v: Any, limit: int) -> str:
    return re.sub(r"[ \t]+", " ", v).strip()[:limit] if isinstance(v, str) else ""


def clean_message(v: Any) -> str:
    """A message body: trimmed, line breaks kept, at most MAX_MESSAGE characters."""
    if not isinstance(v, str):
        return ""
    return "\n".join(line.rstrip() for line in v.replace("\r\n", "\n").replace("\r", "\n").strip().split("\n"))[:MAX_MESSAGE].strip()


def clean_new(data: Any) -> tuple[str | None, dict | None]:
    """A ticket sent by a customer: {name, phone, orderId?, subject?, message}."""
    if not isinstance(data, dict):
        return "bad_request", None
    message = clean_message(data.get("message"))
    if not message:
        return "message_required", None
    name = _text(data.get("name"), MAX_NAME)
    if not name:
        return "name_required", None
    order_id = data.get("orderId")
    if order_id in (None, ""):
        order_id = ""
    elif not isinstance(order_id, str) or not re.fullmatch(r"MS\d{6}", order_id):
        return "bad_order", None
    subject = _text(data.get("subject"), MAX_SUBJECT) or _text(message.split("\n")[0], 60)
    return None, {"name": name, "phone": _text(data.get("phone"), MAX_PHONE), "orderId": order_id, "subject": subject, "message": message}


def message_view(r: sqlite3.Row) -> dict:
    return {"id": r["id"], "author": r["author"], "name": r["name"], "createdAt": r["created_at"], "text": r["body"]}


def ticket_view(r: sqlite3.Row, messages: list[sqlite3.Row] | None = None) -> dict:
    """What the admin sees (the secret token is never sent)."""
    out = {
        "id": r["id"], "no": number(r["id"]), "createdAt": r["created_at"], "updatedAt": r["updated_at"],
        "name": r["name"], "phone": r["phone"], "orderId": r["order_id"], "subject": r["subject"], "status": r["status"],
    }
    if "n" in r.keys():
        out["messageCount"] = r["n"]
    if messages is not None:
        out["messages"] = [message_view(m) for m in messages]
    return out


def public_view(r: sqlite3.Row, messages: list[sqlite3.Row]) -> dict:
    """What the customer who owns the ticket sees."""
    return {
        "id": r["id"], "no": number(r["id"]), "subject": r["subject"], "status": r["status"], "createdAt": r["created_at"],
        "messages": [{"author": m["author"], "createdAt": m["created_at"], "text": m["body"]} for m in messages],
    }
