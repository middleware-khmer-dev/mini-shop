import sqlite3
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import domains
from app.config import Config
from app.main import create_app

from .conftest import ADMIN, SHOP

H = {"Origin": SHOP}


def new_ticket(client, **kw):
    body = {"name": "Sokha", "phone": "012 345 678", "message": "I paid by QR but the order is not confirmed"}
    body.update(kw)
    return client.post("/tickets", json=body, headers=H)


# ---- tickets: the customer side ---------------------------------------------------------------
def test_customer_opens_a_ticket_and_reads_it_back(client):
    r = new_ticket(client)
    assert r.status_code == 200
    t = r.json()
    assert t["no"] == 1001 and t["status"] == "open" and len(t["token"]) == 32
    assert r.headers["access-control-allow-origin"] == SHOP
    got = client.get(f"/tickets/{t['id']}", headers={"x-ticket-token": t["token"]})
    assert got.status_code == 200
    body = got.json()
    assert body["subject"] == "I paid by QR but the order is not confirmed"  # taken from the message when no subject is sent
    assert [m["author"] for m in body["messages"]] == ["customer"]
    assert "token" not in body and "phone" not in body  # nothing private comes back


def test_ticket_needs_the_token_and_the_shop_origin(client):
    t = new_ticket(client).json()
    for headers in ({}, {"x-ticket-token": "nope"}):
        assert client.get(f"/tickets/{t['id']}", headers=headers).status_code == 404
    assert client.get("/tickets/999", headers={"x-ticket-token": t["token"]}).status_code == 404  # same answer as a wrong token
    assert client.post("/tickets", json={"name": "a", "message": "b"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/tickets", json={"name": "a", "message": "b"}).status_code == 403


def test_ticket_input_is_checked(client, product):
    assert new_ticket(client, message="  ").json() == {"error": "message_required"}
    assert new_ticket(client, name="").json() == {"error": "name_required"}
    assert new_ticket(client, orderId="12345").json() == {"error": "bad_order"}
    assert new_ticket(client, orderId="MS123456").json() == {"error": "bad_order"}  # no such order
    assert client.post("/tickets", content=b"not json", headers=H).json() == {"error": "bad_request"}
    assert client.post("/tickets", content=b"x" * 9000, headers=H).status_code == 413
    long = new_ticket(client, message="x" * 5000, subject="s" * 500, name="n" * 500).json()
    row = client.get("/admin/api/tickets/" + str(long["id"]), headers=ADMIN).json()
    assert len(row["messages"][0]["text"]) == 2000 and len(row["subject"]) == 80 and len(row["name"]) == 80


def test_ticket_can_point_at_a_real_order(client, product):
    order = client.post("/orders", json={
        "items": [{"productId": product["id"], "qty": 1}], "shippingId": "standard", "payMethod": "khqr",
        "customer": {"name": "Sok", "phone": "012 345 678"}, "address": "Street 1", "location": {"lat": 11.56, "lng": 104.93}}, headers=H).json()
    t = new_ticket(client, orderId=order["id"]).json()
    assert client.get(f"/admin/api/tickets/{t['id']}", headers=ADMIN).json()["orderId"] == order["id"]


def test_ticket_rate_limit(tmp_path):
    c = TestClient(create_app(Config(admin_password="s3cret", data_dir=tmp_path, order_rate=2, khqr_id="")), base_url="http://test")
    assert [new_ticket(c).status_code for _ in range(3)] == [200, 200, 429]


def test_ticket_preflight(client):
    r = client.options("/tickets", headers={"Origin": SHOP})
    assert r.status_code == 204 and r.headers["access-control-allow-headers"] == "content-type, x-ticket-token"


# ---- tickets: the admin side ------------------------------------------------------------------
def test_admin_tickets_need_the_password(client):
    assert client.get("/admin/api/tickets").status_code == 401
    assert client.post("/admin/api/tickets/1/messages", json={"text": "hi"}).status_code == 401


def test_admin_lists_filters_and_replies(client):
    a = new_ticket(client, message="first").json()
    b = new_ticket(client, message="second").json()
    lst = client.get("/admin/api/tickets", headers=ADMIN).json()
    assert [t["no"] for t in lst] == [1002, 1001]  # newest activity first
    assert lst[0]["messageCount"] == 1 and "token" not in lst[0]

    r = client.post(f"/admin/api/tickets/{a['id']}/messages", headers=ADMIN, json={"text": "  We asked the store.  "})
    assert r.status_code == 200 and r.json()["status"] == "pending"  # answered: waiting for the customer
    assert [m["author"] for m in r.json()["messages"]] == ["customer", "staff"]
    assert r.json()["messages"][1]["text"] == "We asked the store."
    assert [t["no"] for t in client.get("/admin/api/tickets", headers=ADMIN).json()] == [1001, 1002]  # the one just touched moves up
    assert [t["no"] for t in client.get("/admin/api/tickets?status=open", headers=ADMIN).json()] == [1002]
    assert [t["no"] for t in client.get("/admin/api/tickets?status=pending", headers=ADMIN).json()] == [1001]

    # the customer sees the reply
    got = client.get(f"/tickets/{a['id']}", headers={"x-ticket-token": a["token"]}).json()
    assert [m["author"] for m in got["messages"]] == ["customer", "staff"] and got["status"] == "pending"

    assert client.patch(f"/admin/api/tickets/{b['id']}", headers=ADMIN, json={"status": "closed"}).json()["status"] == "closed"
    # a reply on a closed ticket does not reopen it
    assert client.post(f"/admin/api/tickets/{b['id']}/messages", headers=ADMIN, json={"text": "sorry"}).json()["status"] == "closed"
    assert client.patch(f"/admin/api/tickets/{b['id']}", headers=ADMIN, json={"status": "open"}).json()["status"] == "open"


def test_admin_ticket_errors(client):
    t = new_ticket(client).json()
    assert client.get("/admin/api/tickets/99", headers=ADMIN).status_code == 404
    assert client.patch("/admin/api/tickets/99", headers=ADMIN, json={"status": "closed"}).status_code == 404
    assert client.patch(f"/admin/api/tickets/{t['id']}", headers=ADMIN, json={"status": "nope"}).json() == {"error": "bad_status"}
    assert client.post(f"/admin/api/tickets/{t['id']}/messages", headers=ADMIN, json={"text": "  "}).json() == {"error": "message_required"}
    assert client.post("/admin/api/tickets/99/messages", headers=ADMIN, json={"text": "hi"}).status_code == 404


def test_ticket_telegram_message(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr("app.notify.send_async", lambda token, chat, text: sent.append((token, chat, text)))
    c = TestClient(create_app(Config(admin_password="x", data_dir=tmp_path, public_url="https://api.example.com", telegram_bot_token="T", telegram_chat_id="C", khqr_id="")), base_url="http://test")
    new_ticket(c, subject="Late delivery")
    assert len(sent) == 1 and sent[0][:2] == ("T", "C")
    assert "#1001" in sent[0][2] and "Late delivery" in sent[0][2] and "https://api.example.com/admin" in sent[0][2]


def test_tickets_survive_an_old_database(tmp_path):
    db = sqlite3.connect(tmp_path / "shop.db")
    db.executescript("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
    db.commit(); db.close()
    c = TestClient(create_app(Config(admin_password="s3cret", data_dir=tmp_path, khqr_id="")), base_url="http://test")
    assert new_ticket(c).status_code == 200


# ---- stores and domains -------------------------------------------------------------------------
@pytest.fixture
def net(monkeypatch):
    """No real network: DNS and the certificate come from this table."""
    table = {"ips": ["93.184.216.34"], "cert": {"expires": (date.today() + timedelta(days=200)).isoformat(), "issuer": "Let's Encrypt"}, "calls": []}

    def resolve(host):
        table["calls"].append(host)
        if table["ips"] is None:
            raise OSError("no such host")
        return table["ips"]

    def fetch_cert(host, ip, timeout=6.0):
        if isinstance(table["cert"], Exception):
            raise table["cert"]
        return table["cert"]

    monkeypatch.setattr(domains, "resolve", resolve)
    monkeypatch.setattr(domains, "fetch_cert", fetch_cert)
    return table


def test_stores_lists_the_shop(client, product):
    s = client.get("/admin/api/stores", headers=ADMIN).json()
    assert len(s) == 1 and s[0]["name"] == "Mini Shop" and s[0]["products"] == 1 and s[0]["orders"] == 0 and s[0]["link"] == SHOP
    assert client.get("/admin/api/stores").status_code == 401


def test_domains_start_from_the_settings(client):
    lst = client.get("/admin/api/domains", headers=ADMIN).json()
    assert [(d["host"], d["kind"], d["removable"]) for d in lst] == [("middleware-khmer-dev.github.io", "shop", False)]  # "http://test" is no real domain
    assert lst[0]["check"] is None and lst[0]["state"] == "unknown"
    cfg = Config(admin_password="s3cret", public_url="https://api.example.com", allowed_origins=[SHOP, "https://api.example.com", "http://localhost:8081"])
    both = TestClient(create_app(cfg), base_url="http://test").get("/admin/api/domains", headers=ADMIN).json()
    assert [(d["host"], d["kind"]) for d in both] == [("api.example.com", "api"), ("middleware-khmer-dev.github.io", "shop")]


def test_add_edit_remove_a_domain(client):
    r = client.post("/admin/api/domains", headers=ADMIN, json={"host": "https://WWW.MyStore.com/menu"})
    assert r.status_code == 200 and r.json()["host"] == "www.mystore.com" and r.json()["kind"] == "custom" and r.json()["removable"] is True
    assert client.post("/admin/api/domains", headers=ADMIN, json={"host": "www.mystore.com"}).status_code == 409
    for bad in ("", "localhost", "10.0.0.1", "a b.com", "http://", "x" * 300 + ".com", 5):
        assert client.post("/admin/api/domains", headers=ADMIN, json={"host": bad}).json() == {"error": "bad_domain"}

    soon = (date.today() + timedelta(days=10)).isoformat()
    r = client.put("/admin/api/domains/www.mystore.com", headers=ADMIN, json={"expires": soon}).json()
    assert r["expires"] == soon and r["daysLeft"] == 10 and r["state"] == "soon"
    # the date of a domain that comes from the settings can be saved too
    r = client.put("/admin/api/domains/middleware-khmer-dev.github.io", headers=ADMIN, json={"expires": "2099-01-01"}).json()
    assert r["kind"] == "shop" and r["state"] == "ok"
    assert client.put("/admin/api/domains/www.mystore.com", headers=ADMIN, json={"expires": "01/02/2030"}).json() == {"error": "bad_date"}
    assert client.put("/admin/api/domains/www.mystore.com", headers=ADMIN, json={"expires": "2031-02-30"}).json() == {"error": "bad_date"}
    assert client.put("/admin/api/domains/nope.example.com", headers=ADMIN, json={"expires": ""}).status_code == 404
    assert client.put("/admin/api/domains/www.mystore.com", headers=ADMIN, json={"expires": ""}).json()["expires"] == ""

    assert client.delete("/admin/api/domains/middleware-khmer-dev.github.io", headers=ADMIN).json() == {"error": "not_removable"}
    assert client.delete("/admin/api/domains/www.mystore.com", headers=ADMIN).json() == {"ok": True}
    assert client.delete("/admin/api/domains/www.mystore.com", headers=ADMIN).status_code == 404
    assert [d["host"] for d in client.get("/admin/api/domains", headers=ADMIN).json()] == ["middleware-khmer-dev.github.io"]


def test_domain_limit(client):
    for i in range(domains.MAX_DOMAINS):
        assert client.post("/admin/api/domains", headers=ADMIN, json={"host": f"s{i}.example.com"}).status_code == 200
    assert client.post("/admin/api/domains", headers=ADMIN, json={"host": "one-more.example.com"}).json() == {"error": "too_many_domains"}


def test_check_reads_dns_and_the_certificate(client, net):
    d = client.post("/admin/api/domains/middleware-khmer-dev.github.io/check", headers=ADMIN).json()
    assert d["check"]["dns"] == {"ok": True, "ips": ["93.184.216.34"], "error": ""}
    assert d["check"]["ssl"]["ok"] is True and d["check"]["ssl"]["issuer"] == "Let's Encrypt" and d["check"]["ssl"]["state"] == "ok"
    assert 199 <= d["check"]["ssl"]["daysLeft"] <= 200
    # the result is kept
    again = client.get("/admin/api/domains", headers=ADMIN).json()[0]
    assert again["check"]["ssl"]["issuer"] == "Let's Encrypt"


def test_check_flags_problems(client, net):
    import ssl

    h = "/admin/api/domains/middleware-khmer-dev.github.io/check"
    net["cert"] = {"expires": (date.today() + timedelta(days=5)).isoformat(), "issuer": "x"}
    assert client.post(h, headers=ADMIN).json()["check"]["ssl"]["state"] == "soon"
    net["cert"] = {"expires": (date.today() - timedelta(days=2)).isoformat(), "issuer": "x"}
    assert client.post(h, headers=ADMIN).json()["check"]["ssl"]["state"] == "expired"
    net["cert"] = ssl.SSLCertVerificationError("bad")
    s = client.post(h, headers=ADMIN).json()["check"]["ssl"]
    assert s["ok"] is False and s["error"] == "certificate_not_valid" and s["state"] == "bad"
    net["cert"] = ConnectionRefusedError()
    assert client.post(h, headers=ADMIN).json()["check"]["ssl"]["error"] == "could_not_connect"
    net["ips"] = None
    r = client.post(h, headers=ADMIN).json()["check"]
    assert r["dns"] == {"ok": False, "ips": [], "error": "not_found"} and r["ssl"] is None


def test_check_never_contacts_private_addresses(client, net):
    net["ips"] = ["127.0.0.1", "10.1.2.3"]
    net["cert"] = AssertionError("must not connect")
    r = client.post("/admin/api/domains/middleware-khmer-dev.github.io/check", headers=ADMIN).json()["check"]
    assert r["dns"]["ok"] is False and r["dns"]["error"] == "private_address" and r["ssl"] is None
    net["ips"] = ["10.1.2.3", "93.184.216.34"]
    net["cert"] = {"expires": "2099-01-01", "issuer": "x"}
    assert client.post("/admin/api/domains/middleware-khmer-dev.github.io/check", headers=ADMIN).json()["check"]["ssl"]["ok"] is True  # a public one is enough


def test_check_only_for_listed_domains(client, net):
    assert client.post("/admin/api/domains/internal.example.com/check", headers=ADMIN).status_code == 404
    assert net["calls"] == []  # nothing was looked up
    assert client.post("/admin/api/domains/middleware-khmer-dev.github.io/check").status_code == 401


def test_clean_host():
    assert domains.clean_host("Shop.Example.COM.") == "shop.example.com"
    assert domains.clean_host("https://a.b.co:8443/x?y") == "a.b.co"
    assert domains.clean_host("xn--80ak6aa92e.com") == "xn--80ak6aa92e.com"
    for bad in ("shop", "1.2.3.4", "a..b.com", "-a.com", "a.com/", "a_b.com", None, 3):
        assert domains.clean_host(bad) is None
