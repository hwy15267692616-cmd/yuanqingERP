"""客户看板：按客户汇总订单进度与应收钱款。

数据全部来自现有单据，不新增业务表：
- 客户档案 Customer
- 销售订单 SalesOrder / 明细 SalesOrderItem
- 生产工单 WorkOrder（通过 sales_order_id 关联）/ 报工 WorkLog
- 应收账款 Receivable（按 customer_id 或客户名匹配）/ 收付款 Payment
- 跟进记录 FollowUp（下次跟进日期与到期状态）
"""
from collections import defaultdict
from datetime import date

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    Customer, SalesOrder, SalesOrderItem, Product, WorkOrder, WorkLog,
    Receivable, Payment, FollowUp,
)

router = APIRouter(prefix="/api/v1/customer-board", tags=["客户看板"])


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _iso(dt):
    return dt.strftime("%Y-%m-%d") if dt else None


def _order_amount(db: Session, order: SalesOrder) -> float:
    """订单金额优先按明细算，明细为空时用订单表金额。"""
    items = db.query(SalesOrderItem).filter(SalesOrderItem.order_id == order.id).all()
    if items:
        return round(sum(_num(i.quantity) * _num(i.unit_price) for i in items), 2)
    return round(_num(order.amount), 2)


def _order_progress(db: Session, order: SalesOrder, work_orders: dict, logs: dict, products: dict):
    """返回某销售订单的代表进度、状态、产品描述。"""
    linked = work_orders.get(order.id, [])
    items = db.query(SalesOrderItem).filter(SalesOrderItem.order_id == order.id).all()

    product_text = ""
    if items:
        first = products.get(items[0].product_id)
        name = first.name if first else f"#{items[0].product_id}"
        first_qty = _num(items[0].quantity)
        unit = first.unit if first and getattr(first, "unit", None) else "件"
        product_text = f"{name} {first_qty:g}{unit}" + (f" 等{len(items)}项" if len(items) > 1 else "")

    st = (order.status or "")
    if st == "取消":
        return {"progress": 0, "tone": "cancel", "status": "已取消", "product_text": product_text or "—"}

    if linked:
        from app.api.work_order_stock import finished_good_qty
        total_qty = sum(_num(w.quantity) for w in linked)
        done_qty = sum(finished_good_qty(db, w.id) for w in linked)
        progress = min(100, int(round(done_qty / total_qty * 100))) if total_qty > 0 else 0
        statuses = {w.status for w in linked}
        if "完工" in statuses and len(statuses) == 1:
            tone, status = "done", "已完工"
        elif "生产中" in statuses:
            tone, status = "run", "生产中"
        elif "已下达" in statuses:
            tone, status = "wait", "已下达待生产"
        else:
            tone, status = "wait", "待排产"
    else:
        progress = 0
        if st in ("完成", "发货"):
            tone, status, progress = "done", "已完工", 100
        elif st == "已确认":
            tone, status = "wait", "已确认待排产"
        else:
            tone, status = "wait", st or "草稿"

    return {
        "progress": progress, "tone": tone, "status": status,
        "product_text": product_text or "—",
    }


def _candidate_rank(order_info: dict) -> int:
    """卡片代表订单：生产中 > 待办 > 完工 > 已取消。"""
    return {"run": 0, "wait": 1, "done": 2, "cancel": 3}.get(order_info["tone"], 4)


@router.get("")
def customer_board(db: Session = Depends(get_db)):
    """客户看板聚合数据：每个客户一张卡，含订单进度与钱款。"""
    customers = db.query(Customer).order_by(Customer.id).all()
    orders = db.query(SalesOrder).order_by(SalesOrder.created_at.desc()).all()
    work_orders = db.query(WorkOrder).all()
    logs = db.query(WorkLog).all()
    receivables = db.query(Receivable).all()
    payments = db.query(Payment).filter(Payment.kind == "收款").all()
    followups = db.query(FollowUp).filter(FollowUp.status == "待跟进", FollowUp.next_date.isnot(None)).all()
    products = {p.id: p for p in db.query(Product).all()}
    today = date.today()

    wo_by_order = defaultdict(list)
    for w in work_orders:
        if w.sales_order_id:
            wo_by_order[w.sales_order_id].append(w)
    logs_by_wo = defaultdict(list)
    for l in logs:
        logs_by_wo[l.work_order_id].append(l)
    orders_by_customer = defaultdict(list)
    for o in orders:
        orders_by_customer[o.customer_id].append(o)
    ar_by_customer = defaultdict(list)
    for r in receivables:
        if r.customer_id:
            ar_by_customer[r.customer_id].append(r)
    # 同一销售单号可能存在多张应收，必须聚合成列表再累加，不能只留最后一张
    ar_by_source = defaultdict(list)
    for r in receivables:
        if r.source_no:
            ar_by_source[r.source_no].append(r)
    payments_by_party = defaultdict(list)
    for p in payments:
        payments_by_party[(p.party or "").strip()].append(p)
    next_followup_by_customer = {}
    for f in sorted(followups, key=lambda x: x.next_date):
        if f.customer_id not in next_followup_by_customer:
            fd = f.next_date.date() if hasattr(f.next_date, "date") else f.next_date
            next_followup_by_customer[f.customer_id] = {
                "date": _iso(f.next_date),
                "days": (fd - today).days,
                "content": f.content or "",
            }

    cards = []
    for c in customers:
        customer_orders = orders_by_customer.get(c.id, [])
        order_rows = []
        for o in customer_orders:
            prog = _order_progress(db, o, wo_by_order, logs_by_wo, products)
            recv_rows = ar_by_source.get(o.order_no, [])
            if recv_rows:
                amount = round(sum(_num(r.amount) for r in recv_rows), 2)
                received = round(sum(_num(r.received) for r in recv_rows), 2)
                unpaid = round(max(0.0, amount - received), 2)
            elif (o.status or "") == "取消":
                amount = _order_amount(db, o)
                received = 0.0
                unpaid = 0.0
            else:
                amount = _order_amount(db, o)
                received = 0.0
                unpaid = round(amount, 2)
            order_rows.append({
                "id": o.id,
                "no": o.order_no,
                "product_text": prog["product_text"],
                "qty": round(sum(_num(i.quantity) for i in db.query(SalesOrderItem).filter(
                    SalesOrderItem.order_id == o.id).all()), 2),
                "status": prog["status"],
                "tone": prog["tone"],
                "progress": prog["progress"],
                "amount": round(amount, 2),
                "received": round(received, 2),
                "unpaid": unpaid,
                "date": _iso(o.order_date),
            })

        # 客户级钱款：优先按客户 ID 汇总，若仅存客户名的旧数据也纳入
        ar_rows = list(ar_by_customer.get(c.id, []))
        matched_nos = {r.receivable_no for r in ar_rows}
        ar_rows += [r for r in receivables
                    if not r.customer_id and (r.customer_name or "").strip() == c.name
                    and r.receivable_no not in matched_nos]
        ar = round(sum(_num(r.amount) for r in ar_rows), 2)
        received_total = round(sum(_num(r.received) for r in ar_rows), 2)

        pay_rows = payments_by_party.get((c.name or "").strip(), [])
        pays = [{
            "date": _iso(p.paid_at),
            "method": p.method or "—",
            "amount": round(_num(p.amount), 2),
        } for p in sorted(pay_rows, key=lambda x: x.paid_at or x.created_at, reverse=True)]

        representative = None
        if order_rows:
            ranked = sorted(order_rows, key=lambda r: (_candidate_rank(r), r["date"] or ""), reverse=False)
            representative = ranked[0]

        cards.append({
            "id": c.id,
            "name": c.name,
            "initial": (c.name or "?")[:1],
            "level": c.level or "",
            "contact": " · ".join(x for x in [c.contact, c.phone] if x) or "—",
            "status": c.status or "活跃",
            "order_count": len(order_rows),
            "running_count": sum(1 for r in order_rows if r["tone"] in ("run", "wait")),
            "representative": representative,
            "orders": order_rows,
            "receivable": ar,
            "received": received_total,
            "unpaid": round(max(0.0, ar - received_total), 2),
            "payments": pays,
            "next_followup": next_followup_by_customer.get(c.id),
        })

    return {
        "summary": {
            "customers": len(cards),
            "running_orders": sum(c["running_count"] for c in cards),
            "unpaid": round(sum(c["unpaid"] for c in cards), 2),
        },
        "customers": cards,
    }
