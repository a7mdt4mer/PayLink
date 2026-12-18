import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient
from app.db import Base, get_db
from app.main import app

@pytest.fixture()
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread":False}, poolclass=StaticPool)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)
    from app.models import Biller, Service
    seed_db=TestingSession()
    for code,name,service_code in [("ELECTROCO","ElectroCo","electricity"),("AQUACO","AquaCo","water"),("TOPUPNET","TopUpNet","mobile")]:
        biller=Biller(code=code,name=name,active=True); seed_db.add(biller); seed_db.flush()
        seed_db.add(Service(biller_id=biller.id,code=service_code,name=service_code.title(),active=True))
    seed_db.commit(); seed_db.close()
    def override_db():
        db=TestingSession()
        try: yield db
        finally: db.close()
    app.dependency_overrides[get_db]=override_db
    from app.auth import require_admin, require_support
    app.dependency_overrides[require_admin] = lambda: "admin"
    app.dependency_overrides[require_support] = lambda: "support"
    # Keep API tests deterministic and offline; dedicated tests exercise the HTTP mock contracts.
    from app.billers import BillerFactory, BillerAdapter, BillerResult
    from decimal import Decimal
    class ElectroTestAdapter(BillerAdapter):
        def inquiry(self, reference): return BillerResult("success", Decimal("350.00"), reference)
        def pay(self, reference, amount, payment_ref):
            if reference == "TIMEOUT": raise TimeoutError("simulated 12-second biller response")
            return BillerResult("success", amount, payment_ref)
        def payment_status(self, payment_ref): return "unknown"
    class AquaTestAdapter(BillerAdapter):
        def inquiry(self, reference): return BillerResult("success", Decimal("120.00"), reference)
        def pay(self, reference, amount, payment_ref):
            return BillerResult("failed" if amount > Decimal("120") or reference == "999" else "success", amount, payment_ref, "AQUACO_OVERPAY")
    class TopupTestAdapter(BillerAdapter):
        def inquiry(self, reference): return BillerResult("success", Decimal("50.00"), reference)
        def pay(self, reference, amount, payment_ref): return BillerResult("accepted", amount, payment_ref)
    original = BillerFactory.adapters.copy()
    BillerFactory.adapters.update({"ELECTROCO": ElectroTestAdapter, "AQUACO": AquaTestAdapter, "TOPUPNET": TopupTestAdapter})
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    BillerFactory.adapters = original
    Base.metadata.drop_all(bind=engine)
