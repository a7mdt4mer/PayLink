from decimal import Decimal
from app.domain import fee_for, ALLOWED

def register_and_fund(client, amount="1000"):
    user=client.post("/api/v1/accounts/register",json={"name":"Sara","phone":"01000000001"}).json()
    client.post(f"/api/v1/wallets/{user['user_id']}/topups",json={"amount":amount})
    return user["user_id"]

def test_health_and_three_billers(client):
    assert client.get("/health").json()["status"]=="ok"
    assert {x["code"] for x in client.get("/api/v1/billers").json()} == {"ELECTROCO","AQUACO","TOPUPNET"}

def test_fee_strategies_use_decimal():
    assert fee_for("electricity",Decimal("50"))==Decimal("2.50")
    assert fee_for("mobile",Decimal("20"))==Decimal("1.00")
    assert fee_for("internet",Decimal("200"))==Decimal("2.00")
    assert fee_for("internet",Decimal("201"))==Decimal("4.00")

def test_successful_payment_holds_then_captures(client):
    uid=register_and_fund(client)
    result=client.post("/api/v1/payments",headers={"Idempotency-Key":"success-1"},
       json={"user_id":uid,"service_code":"electricity","bill_reference":"METER-1","amount":"100"}).json()
    assert result["state"]=="Completed"
    wallet=client.get(f"/api/v1/wallets/{uid}").json()
    assert wallet["available"]=="897.50" and wallet["held"]=="0.00"

def test_idempotency_returns_same_payment(client):
    uid=register_and_fund(client)
    payload={"user_id":uid,"service_code":"electricity","bill_reference":"M1","amount":"100"}
    first=client.post("/api/v1/payments",headers={"Idempotency-Key":"same-key"},json=payload).json()
    second=client.post("/api/v1/payments",headers={"Idempotency-Key":"same-key"},json=payload).json()
    assert first["payment_id"]==second["payment_id"]
    assert second["idempotent_replay"] is True

def test_timeout_keeps_funds_held_until_callback(client):
    uid=register_and_fund(client)
    payment=client.post("/api/v1/payments",headers={"Idempotency-Key":"timeout-1"},
       json={"user_id":uid,"service_code":"electricity","bill_reference":"TIMEOUT","amount":"100"}).json()
    assert payment["state"]=="Unknown"
    wallet=client.get(f"/api/v1/wallets/{uid}").json()
    assert wallet["held"]=="102.50"
    assert client.post(f"/api/v1/payments/{payment['payment_id']}/callback",json={"status":"failed","reason":"not paid"}).json()["state"]=="Refunded"
    assert client.get(f"/api/v1/wallets/{uid}").json()["held"]=="0.00"

def test_duplicate_success_callback_is_ignored(client):
    uid=register_and_fund(client)
    payment=client.post("/api/v1/payments",headers={"Idempotency-Key":"topup-1"},
       json={"user_id":uid,"service_code":"mobile","bill_reference":"0101","amount":"50"}).json()
    assert payment["state"]=="Unknown"
    first=client.post(f"/api/v1/payments/{payment['payment_id']}/callback",json={"status":"success"}).json()
    second=client.post(f"/api/v1/payments/{payment['payment_id']}/callback",json={"status":"success"}).json()
    assert first["state"]=="Completed" and second["ignored"] is True

def test_insufficient_funds_rejected(client):
    user=client.post("/api/v1/accounts/register",json={"name":"Ali","phone":"01000000002"}).json()
    payment=client.post("/api/v1/payments",headers={"Idempotency-Key":"poor-1"},
       json={"user_id":user["user_id"],"service_code":"electricity","bill_reference":"M1","amount":"100"}).json()
    assert payment["state"]=="Rejected"

def test_aqua_refusal_releases_hold(client):
    uid=register_and_fund(client)
    result=client.post("/api/v1/payments",headers={"Idempotency-Key":"aqua-1"},
       json={"user_id":uid,"service_code":"water","bill_reference":"W1","amount":"150"}).json()
    assert result["state"]=="Refunded"
    assert client.get(f"/api/v1/wallets/{uid}").json()["held"]=="0.00"

def test_allowed_lifecycle_has_no_transition_from_completed():
    assert ALLOWED["Completed"]==set()
    assert "Refunded" not in ALLOWED["Unknown"]


def test_second_payment_cannot_overdraw_wallet(client):
    uid=register_and_fund(client, "110")
    payload={"user_id":uid,"service_code":"electricity","bill_reference":"M1","amount":"100"}
    first=client.post("/api/v1/payments",headers={"Idempotency-Key":"race-a"},json=payload).json()
    second=client.post("/api/v1/payments",headers={"Idempotency-Key":"race-b"},json=payload).json()
    assert first["state"]=="Completed"
    assert second["state"]=="Rejected"
    assert float(client.get(f"/api/v1/wallets/{uid}").json()["available"]) >= 0

def test_notification_retries_then_undelivered(client, monkeypatch):
    uid=register_and_fund(client)
    payment=client.post("/api/v1/payments",headers={"Idempotency-Key":"sms-1"},
       json={"user_id":uid,"service_code":"electricity","bill_reference":"M1","amount":"50"}).json()
    notification=client.get("/api/v1/notifications").json()[0]
    monkeypatch.setenv("PAYLINK_SMS_FAIL","true")
    states=[]
    for _ in range(4):
        states.append(client.post(f"/api/v1/notifications/{notification['id']}/attempt").json()["status"])
    assert states==["retrying","retrying","retrying","undelivered"]

def test_reconciliation_flags_failed_payment_reported_paid(client):
    uid=register_and_fund(client)
    payment=client.post("/api/v1/payments",headers={"Idempotency-Key":"recon-1"},
       json={"user_id":uid,"service_code":"water","bill_reference":"W1","amount":"150"}).json()
    assert payment["state"]=="Refunded"
    result=client.post("/api/v1/reconciliation",json={"paid_references":[str(payment["payment_id"])]}).json()
    assert result["differences"][0]["payment_id"]==payment["payment_id"]

def test_electroco_v2_uses_piasters_and_signature():
    from app.billers import ElectroCoV2Adapter
    adapter=ElectroCoV2Adapter()
    request=adapter.build_payment_request("PAY-1",Decimal("12.34"))
    assert request["amount_piasters"]==1234
    assert request["payment_reference"]=="PAY-1"
    assert len(request["signature"])==64


def test_new_biller_can_be_registered_through_adapter_factory():
    from app.billers import BillerAdapter, BillerResult, BillerFactory
    class NewMockAdapter(BillerAdapter):
        def inquiry(self, reference): return BillerResult("success",Decimal("25"),reference)
        def pay(self, reference, amount, payment_ref): return BillerResult("success",amount,payment_ref)
    BillerFactory.register("NEWBILLER",NewMockAdapter)
    assert BillerFactory.create("NEWBILLER").inquiry("R-1").amount==Decimal("25")


def test_agent_receives_40_percent_commission(client):
    customer = register_and_fund(client)
    agent = client.post("/api/v1/agents/register", json={"name":"Agent","phone":"01000000077"}).json()
    result = client.post("/api/v1/payments", headers={"Idempotency-Key":"agent-pay-1"}, json={
        "user_id":customer,"agent_id":agent["agent_id"],"service_code":"mobile",
        "bill_reference":"01000000000","amount":"100"}).json()
    assert result["state"] == "Unknown"
    client.post(f"/api/v1/payments/{result['payment_id']}/callback", json={"status":"success"})
    wallet = client.get(f"/api/v1/wallets/{agent['agent_id']}").json()
    assert wallet["available"] == "0.60"

def test_active_promotion_makes_fee_zero(client):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    response = client.post("/api/v1/admin/promotions", json={
        "service_code":"electricity", "starts_at":now.isoformat(),
        "ends_at":(now + timedelta(days=1)).isoformat()})
    assert response.status_code == 200
    inquiry = client.post("/api/v1/inquiries", json={"user_id":1,"service_code":"electricity",
        "bill_reference":"METER-1","amount":"100"}).json()
    assert inquiry["fee"] == "0.00"

def test_daily_cumulative_limit_is_enforced(client):
    uid = register_and_fund(client, "6000")
    first = client.post("/api/v1/payments", headers={"Idempotency-Key":"daily-1"}, json={
        "user_id":uid,"service_code":"electricity","bill_reference":"M1","amount":"4900"})
    assert first.json()["state"] == "Completed"
    second = client.post("/api/v1/payments", headers={"Idempotency-Key":"daily-2"}, json={
        "user_id":uid,"service_code":"electricity","bill_reference":"M2","amount":"100"})
    assert second.status_code == 422

def test_velocity_rule_blocks_after_five_payments(client):
    uid = register_and_fund(client, "1000")
    for i in range(5):
        response = client.post("/api/v1/payments", headers={"Idempotency-Key":f"velocity-{i}"}, json={
            "user_id":uid,"service_code":"electricity","bill_reference":f"M{i}","amount":"5"})
        assert response.status_code == 201
    blocked = client.post("/api/v1/payments", headers={"Idempotency-Key":"velocity-6"}, json={
        "user_id":uid,"service_code":"electricity","bill_reference":"M6","amount":"5"})
    assert blocked.status_code == 429

def test_csv_reconciliation_endpoint(client):
    uid = register_and_fund(client)
    payment = client.post("/api/v1/payments", headers={"Idempotency-Key":"csv-recon"}, json={
        "user_id":uid,"service_code":"water","bill_reference":"W1","amount":"150"}).json()
    response = client.post("/api/v1/reconciliation/csv", params={}, content=f"payment_reference\n{payment['payment_id']}\n", headers={"content-type":"text/csv"})
    assert response.status_code == 200
    assert response.json()["differences"][0]["payment_id"] == payment["payment_id"]


def test_admin_fee_change_affects_inquiry_without_code_change(client):
    response = client.put("/api/v1/admin/fees", json={"service_code":"electricity","fee_type":"fixed","value":"3.75"})
    assert response.status_code == 200
    inquiry = client.post("/api/v1/inquiries", json={"user_id":1,"service_code":"electricity",
        "bill_reference":"METER-1","amount":"100"}).json()
    assert inquiry["fee"] == "3.75"
