"""已确认写侧履约与账本入账，覆盖价格复核和未知结果。"""
from sqlalchemy import update

from app.adapters.outbound.persistence.database import SessionFactory
from app.adapters.outbound.persistence.models import (
    AuditRecord,
    LedgerRecord,
    OperationRecord,
    OrderRecord,
    QuoteRecord,
    ServiceCaseRecord,
)
from app.application.cases.service import create_requote, record_case_event, utcnow
from app.application.ports.services import AirlineGateway
from app.application.pricing import PricingError, calculate
from app.domain.pricing.price_review import review_confirmed_quote, refund_decrease_requires_confirmation


async def _claim(session, operation_id: str, states: tuple[str, ...]):
    """在读取订单前取得写锁，防止并发提交或迟到的回执覆盖终态。"""
    return await session.scalar(update(OperationRecord).where(
        OperationRecord.operation_id == operation_id, OperationRecord.status.in_(states)
    ).values(updated_at=utcnow()).returning(OperationRecord))


async def _replay(session, operation_id: str) -> dict:
    operation = await session.get(OperationRecord, operation_id)
    if operation is None:
        raise LookupError(f"办理记录不存在：{operation_id}")
    return {"operation_id": operation_id, "status": operation.status, "idempotent": True}


async def fulfill_operation(operation_id: str, airline: AirlineGateway) -> dict:
    """提交航司前复核价格并持久化唯一结果；超时标记结果未知，避免盲目重试造成重复出票。"""
    requote: tuple[str, dict] | None = None
    async with SessionFactory() as session:
        operation = await _claim(session, operation_id, ("PENDING",))
        if operation is None:
            return await _replay(session, operation_id)
        quote = await session.get(QuoteRecord, operation.quote_id, with_for_update=True)
        order = await session.get(OrderRecord, operation.order_id, with_for_update=True)
        if quote is None or order is None:
            operation.status = "FAILED"
            operation.response = {"reason": "报价或订单记录不存在"}
            operation.updated_at = utcnow()
            await session.commit()
            return {"operation_id": operation_id, "status": operation.status}
        if quote.status == "CANCELLED":
            # 取消与确认并发时，以报价最终状态为准；不能让已取消报价继续出票。
            operation.status = "FAILED"
            operation.response = {"reason": "报价已取消", "code": "QUOTE_CANCELLED"}
            operation.updated_at = utcnow()
            case = await session.get(ServiceCaseRecord, quote.case_id, with_for_update=True)
            if case:
                case.status, case.updated_at = "CANCELLED", utcnow()
            await session.commit()
            await record_case_event(quote.case_id, "fulfillment.cancelled", operation.response)
            return {"operation_id": operation_id, "status": "FAILED", "reason": "报价已取消"}
        if not quote.confirmed_at or not quote.confirmation_id:
            operation.status = "FAILED"
            operation.response = {"reason": "报价尚未获得旅客确认"}
            operation.updated_at = utcnow()
            await session.commit()
            return {"operation_id": operation_id, "status": "FAILED"}
        target = (quote.details[0].get("pricing", {}).get("target") or {}) if quote.details else {}
        try:
            current = await calculate(session, quote.order_id, quote.action, target.get("date"), target.get("flight_no"))
            if not current["allowed"]:
                raise PricingError("NO_LONGER_ALLOWED", current["reason"])
        except PricingError as exc:
            operation.status = "FAILED"
            operation.response = {"reason": str(exc), "code": exc.code}
            operation.updated_at = utcnow()
            case = await session.get(ServiceCaseRecord, quote.case_id)
            if case:
                case.status, case.updated_at = "HUMAN_REVIEW", utcnow()
            await session.commit()
            await record_case_event(quote.case_id, "fulfillment.rejected", operation.response)
            return {"operation_id": operation_id, "status": "FAILED", "reason": str(exc)}

        if quote.action == "REFUND":
            changed = refund_decrease_requires_confirmation(quote.amount, current["refund_amount"])
            variance = 0
            customer_amount = current["refund_amount"]
        else:
            review = review_confirmed_quote(quote.amount, current["total"])
            changed = review.status.value != "PROCEED_AT_CONFIRMED"
            variance = review.platform_variance
            customer_amount = quote.amount
        if changed:
            operation.status = "REQUOTE_REQUIRED"
            operation.response = {"reason": "价格复核超出已确认方案", "current_pricing": current}
            operation.updated_at = utcnow()
            await session.commit()
            requote = (quote.quote_id, current)
        else:
            # 先持久化 SUBMITTED 和幂等键再调用外部网关，崩溃后可按同一键核对。
            operation.status = "SUBMITTED"
            operation.request = {**operation.request, "final_pricing": current,
                                 "customer_amount": customer_amount, "platform_variance": variance}
            operation.updated_at = utcnow()
            await session.commit()

    if requote:
        result = await create_requote(*requote)
        async with SessionFactory() as session:
            op = await session.get(OperationRecord, operation_id)
            if op:
                op.response = {**op.response, "replacement_quote_id": result["quote_id"]}
                await session.commit()
        return {"operation_id": operation_id, **result}

    try:
        supplier_result = await airline.submit({"idempotency_key": operation.idempotency_key,
                                                "order_id": operation.order_id, "action": operation.action,
                                                "amount": current.get("total", current.get("refund_amount")),
                                                "pricing": current})
    except TimeoutError as exc:
        # 超时不等于航司未出票，只能进入待核对状态，禁止按明确失败自动重试。
        supplier_result = {"status": "TIMEOUT", "code": "SUPPLIER_TIMEOUT",
                           "message": str(exc) or "航司响应超时，办理结果待核对", "retryable": True}
    except Exception as exc:
        # 调用已开始，适配器抛错时也无法证明航司没有受理。
        supplier_result = {"status": "UNKNOWN", "code": "SUPPLIER_ERROR",
                           "message": f"航司调用异常（{type(exc).__name__}），请核对回执", "retryable": True}
    return await settle_operation(operation_id, supplier_result)


async def settle_operation(operation_id: str, supplier_result: dict) -> dict:
    """把航司最终结果落到订单、账本、报价与案件；提交与对账共用同一收口。"""
    async with SessionFactory() as session:
        operation = await _claim(session, operation_id, ("SUBMITTED", "RESULT_UNKNOWN"))
        if operation is None:
            return await _replay(session, operation_id)
        ticket = supplier_result.get("ticket_no")
        if (supplier_result.get("status") == "ACCEPTED" and operation.action == "CHANGE"
                and (not isinstance(ticket, str) or not ticket.strip())):
            supplier_result = {"status": "UNKNOWN", "code": "MISSING_TICKET_NO",
                               "message": "航司尚未返回新票号", "retryable": True}
        if supplier_result.get("status") != "ACCEPTED":
            quote = await session.get(QuoteRecord, operation.quote_id, with_for_update=True)
            now = utcnow()
            rejected = supplier_result.get("status") == "REJECTED"
            operation.status = "FAILED" if rejected else "RESULT_UNKNOWN"
            operation.response = {"operation_id": operation_id, **supplier_result}
            operation.updated_at = now
            case = await session.get(ServiceCaseRecord, quote.case_id, with_for_update=True)
            if case:
                case.status = "HUMAN_REVIEW" if rejected else "RESULT_UNKNOWN"
                case.updated_at = now
                case.result = {**case.result, "operation": {"operation_id": operation_id, **supplier_result}}
            await session.commit()
            event_type = "fulfillment.rejected" if rejected else "fulfillment.result_unknown"
            await record_case_event(quote.case_id, event_type, {"operation_id": operation_id, **supplier_result})
            return {"operation_id": operation_id, **supplier_result, "status": operation.status}

        quote = await session.get(QuoteRecord, operation.quote_id, with_for_update=True)
        order = await session.get(OrderRecord, operation.order_id, with_for_update=True)
        now = utcnow()
        if order.status != "ISSUED":
            # 兼容历史重复操作：保留回执交人工核对，不再改写订单或记账。
            operation.status = "FAILED"
            operation.response = {"code": "ORDER_ALREADY_PROCESSED", "receipt": supplier_result}
            case = await session.get(ServiceCaseRecord, quote.case_id, with_for_update=True)
            case.status, case.updated_at = "HUMAN_REVIEW", now
            await session.commit()
            await record_case_event(quote.case_id, "fulfillment.conflict", {"operation_id": operation_id})
            return {"operation_id": operation_id, "status": "FAILED", "code": "ORDER_ALREADY_PROCESSED"}
        current = operation.request["final_pricing"]
        customer_amount = operation.request["customer_amount"]
        variance = operation.request["platform_variance"]
        if quote.action == "CHANGE":
            target = current["target"]
            ticket_no = ticket.strip()
            order.flight_no, order.date = target["flight_no"], target["date"]
            order.fare, order.status, order.ticket_no = max(order.fare, target["fare"]), "CHANGED", ticket_no
            airline_amount = -current["total"]
            customer_posting = customer_amount
            platform_posting = variance
            result = {"operation_id": operation_id, "status": "CHANGED", "ticket_no": ticket_no, "target": target,
                      "customer_amount": customer_amount, "platform_variance": variance}
        else:
            order.status = "REFUNDED"
            ticket_no = order.ticket_no
            airline_amount = customer_amount
            customer_posting = -customer_amount
            platform_posting = 0
            result = {"operation_id": operation_id, "status": "REFUNDED", "ticket_no": ticket_no,
                      "customer_amount": customer_amount, "platform_variance": 0}
        if customer_posting:
            session.add(LedgerRecord(entry_id=f"led_{operation_id}_customer", operation_id=operation_id,
                                     account="CUSTOMER", amount=customer_posting, currency="CNY",
                                     reason="乘客改签支付" if quote.action == "CHANGE" else "退票退款",
                                     created_at=now))
        if airline_amount:
            session.add(LedgerRecord(entry_id=f"led_{operation_id}_airline", operation_id=operation_id,
                                     account="AIRLINE", amount=airline_amount, currency="CNY",
                                     reason="航司办理金额", created_at=now))
        if platform_posting:
            session.add(LedgerRecord(entry_id=f"led_{operation_id}_platform", operation_id=operation_id,
                                     account="PLATFORM", amount=platform_posting, currency="CNY",
                                     reason="确认后 1% 价格保护差额", created_at=now))
        # 订单、账本、操作、报价与审计共享最终事务，任一步失败都不留下部分成功状态。
        operation.status, operation.response, operation.updated_at = "SUCCEEDED", {**result, **supplier_result}, now
        quote.status, quote.current_amount_at_review, quote.platform_variance = "EXECUTED", current.get("total", current.get("refund_amount")), variance
        case = await session.get(ServiceCaseRecord, quote.case_id, with_for_update=True)
        if case:
            case.status, case.updated_at = "COMPLETED", now
            case.result = {**case.result, "operation": result}
        session.add(AuditRecord(audit_id=f"audit_{operation_id}", actor_id=case.user_id if case else operation.order_id,
                                action="fulfillment.complete", resource_id=operation_id,
                                payload={"quote_id": quote.quote_id, "status": operation.status}, created_at=now))
        await session.commit()
    await record_case_event(quote.case_id, "fulfillment.completed", {"operation_id": operation_id, **result})
    return {"operation_id": operation_id, **result}
