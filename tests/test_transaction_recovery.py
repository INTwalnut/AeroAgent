"""退改交易跨案件、回执和重启回归。"""
import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.adapters.inbound.http import operations
from app.adapters.inbound.http.auth import Principal
from app.adapters.outbound.airline.http import HttpAirlineGateway
from app.adapters.outbound.persistence import database as db
from app.adapters.outbound.persistence.models import (
    LedgerRecord, OperationRecord, OrderRecord, QuoteRecord, ServiceCaseRecord,
)
from app.adapters.outbound.persistence.seed import seed_demo_data
from app.api.main import app
from app.application import fulfillment
from app.application.cases import service
from app.application.pricing import calculate
from app.worker import Streams, _dispatch_outbox

USER = Principal("u_zhang", frozenset({"user"}))


async def _setup():
    await db.initialize_schema()
    async with db.SessionFactory() as session:
        await seed_demo_data(session)


async def _offer(key, order=1, action="REFUND"):
    order_id = f"ORD20260926{order:03d}"
    async with db.SessionFactory() as session:
        price = await calculate(session, order_id, action, "2026-09-29")
        now = service.utcnow()
        session.add(ServiceCaseRecord(case_id=key, user_id=USER.user_id, order_id=order_id,
            status="WAITING_CONFIRMATION", session_id=key, current_quote_id=key,
            created_at=now, updated_at=now))
        await session.flush()
        session.add(QuoteRecord(quote_id=key, case_id=key, order_id=order_id, action=action,
            amount=price.get("total", price.get("refund_amount")), details=[{"pricing": price}],
            policy_version="1", benefit_version="1", expires_at=now + timedelta(minutes=10), created_at=now))
        await session.commit()


async def _confirm(key):
    return await service.create_confirmed_operation(key, USER.user_id, f"confirm-{key}", f"payment-{key}")


def test_one_order_two_cases_confirm_concurrently(monkeypatch):
    async def run():
        await _setup()
        await _offer("first")
        await _offer("second")
        barrier = asyncio.Barrier(2)

        async def simultaneous(*args):
            result = await calculate(*args)
            await barrier.wait()
            return result

        monkeypatch.setattr(service, "calculate", simultaneous)
        results = await asyncio.gather(_confirm("first"), _confirm("second"), return_exceptions=True)
        assert sum(isinstance(r, ValueError) for r in results) == 1, results
        ok = next(r for r in results if isinstance(r, dict))
        monkeypatch.setattr(service, "calculate", calculate)
        async with db.SessionFactory() as session:
            op = await session.get(OperationRecord, ok["operation_id"])
            op.status = "RESULT_UNKNOWN"
            await session.commit()
        await _offer("third")
        with pytest.raises(ValueError):
            await _confirm("third")
        async with db.SessionFactory() as session:
            assert await session.scalar(select(func.count()).select_from(OperationRecord)) == 1
        await db.engine.dispose()
    asyncio.run(run())


def test_late_acceptance_cannot_refund_an_already_refunded_order():
    async def run():
        await _setup()
        await _offer("late")
        op = (await _confirm("late"))["operation_id"]

        class TimeoutGateway:
            async def submit(self, command):
                raise TimeoutError

        await fulfillment.fulfill_operation(op, TimeoutGateway())
        async with db.SessionFactory() as session:
            (await session.get(OrderRecord, "ORD20260926001")).status = "REFUNDED"
            await session.commit()
        result = await fulfillment.settle_operation(op, {"status": "ACCEPTED"})
        assert result["code"] == "ORDER_ALREADY_PROCESSED"
        async with db.SessionFactory() as session:
            assert await session.scalar(select(func.count()).select_from(LedgerRecord)) == 0
            assert (await session.get(ServiceCaseRecord, "late")).status == "HUMAN_REVIEW"
        await db.engine.dispose()
    asyncio.run(run())


def test_confirmation_collision_returns_conflict():
    async def run():
        await _setup()
        await _offer("first")
        await _offer("second", 2)
        await _confirm("first")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://local.test") as client:
            result = await client.post("/api/v1/quotes/second/confirm",
                headers={"Authorization": "Bearer demo:u_zhang"},
                json={"confirmation_id": "confirm-first", "idempotency_key": "payment-second"})
            assert result.status_code == 409
        assert (await _confirm("second"))["status"] == "ACCEPTED"
        await db.engine.dispose()
    asyncio.run(run())


def test_reconciliation_is_read_only_until_valid_ticket(monkeypatch):
    async def run():
        await _setup()
        await _offer("change", 2, "CHANGE")
        op = (await _confirm("change"))["operation_id"]
        calls = []
        replies = iter([(503, {}), (200, {"status": "PENDING"}), (200, {"status": "ACCEPTED"}),
                        (200, {"status": "ACCEPTED", "ticket_no": "781-1234567890"})])

        def handler(request):
            calls.append(request.method)
            if request.method == "POST":
                raise httpx.ReadTimeout("timeout")
            status, body = next(replies)
            return httpx.Response(status, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = HttpAirlineGateway(base_url="https://mock.test", client=client)
            monkeypatch.setattr(operations, "_gateway", lambda: gateway)
            assert (await fulfillment.fulfill_operation(op, gateway))["status"] == "RESULT_UNKNOWN"
            for _ in range(3):
                result = await operations.reconcile_operation(op, USER)
                assert result["status"] == "RESULT_UNKNOWN" and not result["reconciled"]
                async with db.SessionFactory() as session:
                    assert await session.scalar(select(func.count()).select_from(LedgerRecord)) == 0
            assert (await operations.reconcile_operation(op, USER))["ticket_no"] == "781-1234567890"
            assert calls == ["POST", "GET", "GET", "GET", "GET"]
        await db.engine.dispose()
    asyncio.run(run())


def test_interrupted_outbox_recovers_pending_but_never_resubmits_submitted():
    async def before():
        await _setup()
        await _offer("pending")
        await _offer("submitted", 2)
        pending = (await _confirm("pending"))["operation_id"]
        sent = (await _confirm("submitted"))["operation_id"]
        streams = Streams()
        await _dispatch_outbox(streams)
        assert await streams.read_tasks(block_ms=0)
        async with db.SessionFactory() as session:
            (await session.get(OperationRecord, sent)).status = "SUBMITTED"
            await session.commit()
        await db.engine.dispose()
        return pending, sent

    async def after(pending, sent):
        from app.worker import _recover_fulfillment
        await _recover_fulfillment()
        streams = Streams()
        await _dispatch_outbox(streams)
        messages = await streams.read_tasks(block_ms=0)
        assert len(messages[0][1]) == 1 and pending in messages[0][1][0][1]["payload"]
        async with db.SessionFactory() as session:
            assert (await session.get(OperationRecord, sent)).status == "RESULT_UNKNOWN"
            assert (await session.get(ServiceCaseRecord, "submitted")).status == "RESULT_UNKNOWN"
        await db.engine.dispose()

    asyncio.run(after(*asyncio.run(before())))
