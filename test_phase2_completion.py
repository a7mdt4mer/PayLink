import hashlib
import hmac
from decimal import Decimal
from fastapi.testclient import TestClient
from mock_servers.electroco_mock import app as electroco_app
from app.billers import ElectroCoV2Adapter
from app.workers.payment_retries import INITIAL_RETRY_DELAY, RETRY_DELAYS


def test_electroco_v2_mock_verifies_inquiry_and_payment_signatures(monkeypatch):
    secret = "integration-test-secret"
    monkeypatch.setenv("ELECTROCO_SECRET", secret)
    adapter = ElectroCoV2Adapter()
    inquiry = adapter.build_inquiry_request("METER-42")
    expected = hmac.new(secret.encode(), b"meter_id=METER-42", hashlib.sha256).hexdigest()
    assert inquiry["signature"] == expected
    payment = adapter.build_payment_request("PAY-42", Decimal("12.34"))
    body = "payment_reference=PAY-42&amount_piasters=1234"
    assert payment["signature"] == hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    import mock_servers.electroco_mock as electroco_module
    import app.billers as billers_module
    monkeypatch.setattr(electroco_module, "SECRET", secret)
    client = TestClient(electroco_app)
    class LocalMockHttpClient:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def get(self, url, params=None): return client.get("/inquiry", params=params)
        def post(self, url, json=None): return client.post("/pay", json=json)
    monkeypatch.setattr(billers_module.httpx, "Client", LocalMockHttpClient)
    adapter.base_url = "http://electroco-test"
    assert adapter.inquiry("METER-42").amount == Decimal("350.00")
    assert adapter.pay("METER-42", Decimal("12.34"), "PAY-42").status == "success"
    bad = dict(inquiry, signature="0" * 64)
    assert client.get("/inquiry", params=bad).status_code == 401
    request = dict(payment, meter_id="METER-42", signature="0" * 64)
    assert client.post("/pay", json=request).status_code == 401


def test_retry_schedule_matches_one_five_fifteen_minutes():
    assert INITIAL_RETRY_DELAY.total_seconds() == 60
    assert [delay.total_seconds() for delay in RETRY_DELAYS] == [300, 900]


def test_reconciliation_report_is_downloadable(client):
    user = client.post("/api/v1/accounts/register", json={"name": "Report", "phone": "report-01"}).json()
    client.post(f"/api/v1/wallets/{user['wallet_id']}/topups", json={"amount": "1000"})
    paid = client.post("/api/v1/payments", headers={"Idempotency-Key": "report-paid"}, json={
        "user_id": user["user_id"], "service_code": "water", "bill_reference": "W1", "amount": "150"}).json()
    response = client.post("/api/v1/reconciliation/csv", content=f"payment_reference\n{paid['payment_id']}\n",
        headers={"content-type": "text/csv"})
    assert response.status_code == 200
    report_id = response.json()["report_id"]
    download = client.get(f"/api/v1/reconciliation/reports/{report_id}.csv")
    assert download.status_code == 200
    assert "Biller reports paid but PayLink marked failed" in download.text


def test_admin_and_support_tokens_are_role_scoped(monkeypatch):
    from app.auth import _require
    from fastapi import HTTPException
    monkeypatch.setenv("ADMIN_API_TOKEN", "admin-secret")
    monkeypatch.setenv("SUPPORT_API_TOKEN", "support-secret")
    assert _require("admin", "Bearer admin-secret") == "admin"
    assert _require("support", "Bearer support-secret") == "support"
    try:
        _require("admin", "Bearer support-secret")
        assert False, "support token must not access admin routes"
    except HTTPException as exc:
        assert exc.status_code == 403


def test_notification_worker_retries_automatically_then_marks_undelivered(monkeypatch):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db import Base
    from app.models import User, Wallet, Biller, Service, Payment, Notification, OutboxEvent
    import app.workers.notifications as worker
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with Session.begin() as db:
        user = User(name="Notify", phone="notify-01"); db.add(user); db.flush()
        wallet = Wallet(user_id=user.id); db.add(wallet); db.flush()
        biller = Biller(code="ELECTROCO", name="ElectroCo"); db.add(biller); db.flush()
        service = Service(biller_id=biller.id, code="electricity", name="Electricity"); db.add(service); db.flush()
        payment = Payment(user_id=user.id, service_id=service.id, idempotency_key="notify-pay",
            bill_reference="M1", bill_amount=Decimal("5"), fee=Decimal("2.50"), total=Decimal("7.50"), state="Completed")
        db.add(payment); db.flush()
        db.add(Notification(payment_id=payment.id, message="payment done", status="pending"))
        db.add(OutboxEvent(event_type="payment.notification", payload='{"payment_id": 1}', processed=False))
    monkeypatch.setattr(worker, "SessionLocal", Session)
    monkeypatch.setattr(worker, "deliver", lambda notification: False)
    for _ in range(4): worker.run_once()
    with Session() as db:
        notification = db.scalar(select(Notification))
        event = db.scalar(select(OutboxEvent))
        assert notification.attempts == 4
        assert notification.status == "undelivered"
        assert event.processed is True
    Base.metadata.drop_all(engine)


def test_unknown_payment_worker_uses_status_progression(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db import Base
    from app.models import User, Wallet, Biller, Service, Payment, LedgerEntry
    import app.workers.payment_retries as worker
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with Session.begin() as db:
        user = User(name="Retry", phone="retry-01"); db.add(user); db.flush()
        wallet = Wallet(user_id=user.id); db.add(wallet); db.flush()
        biller = Biller(code="ELECTROCO", name="ElectroCo"); db.add(biller); db.flush()
        service = Service(biller_id=biller.id, code="electricity", name="Electricity"); db.add(service); db.flush()
        payment = Payment(user_id=user.id, service_id=service.id, idempotency_key="retry-pay",
            bill_reference="M1", bill_amount=Decimal("5"), fee=Decimal("2.50"), total=Decimal("7.50"),
            state="Unknown", retry_count=0, next_retry_at=datetime.now(timezone.utc)-timedelta(seconds=1))
        db.add(payment); db.flush()
        db.add(LedgerEntry(wallet_id=wallet.id, payment_id=payment.id, entry_type="hold", amount=Decimal("7.50"), reference="hold"))
        payment_id = payment.id
    class StatusAdapter:
        values = iter(["unknown", "unknown", "success"])
        def payment_status(self, reference): return next(self.values)
    adapter = StatusAdapter()
    monkeypatch.setattr(worker, "SessionLocal", Session)
    monkeypatch.setattr(worker.BillerFactory, "create", lambda code: adapter)
    worker.run_once()
    with Session.begin() as db:
        payment = db.get(Payment, payment_id)
        assert payment.retry_count == 1 and payment.next_retry_at is not None
        payment.next_retry_at = datetime.now(timezone.utc)-timedelta(seconds=1)
    worker.run_once()
    with Session.begin() as db:
        payment = db.get(Payment, payment_id)
        assert payment.retry_count == 2 and payment.next_retry_at is not None
        payment.next_retry_at = datetime.now(timezone.utc)-timedelta(seconds=1)
    worker.run_once()
    with Session() as db:
        payment = db.get(Payment, payment_id)
        assert payment.state == "Completed"
        assert payment.next_retry_at is None
    Base.metadata.drop_all(engine)


def test_sensitive_operational_routes_have_role_dependencies():
    from app.main import app
    from app.auth import require_admin, require_support

    expected = {
        ("GET", "/api/v1/payments"): require_support,
        ("GET", "/api/v1/notifications"): require_support,
        ("POST", "/api/v1/notifications/{notification_id}/attempt"): require_admin,
        ("POST", "/api/v1/reconciliation"): require_support,
        ("POST", "/api/v1/reconciliation/csv"): require_support,
        ("GET", "/api/v1/reconciliation/reports"): require_support,
        ("GET", "/api/v1/reconciliation/reports/{report_id}.csv"): require_support,
    }
    found = set()
    for route in app.routes:
        key = (next(iter(route.methods & {"GET", "POST"}), None), route.path)
        if key in expected:
            dependency_calls = {dependency.call for dependency in route.dependant.dependencies}
            assert expected[key] in dependency_calls, f"Missing role guard on {key}"
            found.add(key)
    assert found == set(expected), f"Expected protected routes not found: {set(expected) - found}"
