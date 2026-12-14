"""发货记录与催款清单。

发货：销售订单 → 发货单（物流单号/数量/日期），发货后回写销售订单状态为"发货"。
催款：应收账款按客户汇总，未收余额按账龄分档（未到期/1-30/31-60/61-90/90+），
      支持按账龄排出该催谁，并可一键核销收款（复用财务核销逻辑）。
"""
from app.timeutil import now
import uuid
from collections import defaultdict
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    Delivery, SalesOrder, SalesOrderItem, Customer, Product,
    Receivable, Payment, PaymentAllocation,
)
from app.schemas import DeliveryIn, SettleRequest

router = APIRouter(prefix="/api/v1", tags=["发货与催款"])


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _iso(dt):
    return dt.strftime("%Y-%m-%d") if dt else None


# ---------------- 发货记录 ----------------

@router.get("/deliveries")
def list_deliveries(db: Session = Depends(get_db)):
    rows = db.query(Delivery).order_by(Delivery.delivery_date.desc(), Delivery.id.desc()).all()
    orders = {o.id: o for o in db.query(SalesOrder).all()}
    customers = {c.id: c.name for c in db.query(Customer).all()}
    out = []
    for d in rows:
        o = orders.get(d.sales_order_id)
        out.append({
            "id": d.id,
            "delivery_no": d.delivery_no,
            "sales_order_id": d.sales_order_id,
            "order_no": o.order_no if o else None,
            "customer_id": d.customer_id or (o.customer_id if o else None),
            "customer_name": customers.get(d.customer_id or (o.customer_id if o else None), ""),
            "delivery_date": _iso(d.delivery_date),
            "quantity": round(_num(d.quantity), 2),
            "tracking_no": d.tracking_no or "",
            "carrier": d.carrier or "",
            "status": d.status or "已发货",
            "note": d.note or "",
        })
    return out


@router.post("/deliveries", status_code=201)
def create_delivery(payload: DeliveryIn, db: Session = Depends(get_db)):
    order = db.query(SalesOrder).filter(SalesOrder.id == payload.sales_order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="销售订单不存在")
    if order.status == "取消":
        raise HTTPException(status_code=400, detail="订单已取消，不能登记发货")
    if (order.status or "草稿") == "草稿":
        raise HTTPException(status_code=400, detail="该销售订单尚未确认，请先在「销售订单」确认并扣减库存后再登记发货")
    qty = float(payload.quantity or 0)
    if qty <= 0:
        raise HTTPException(status_code=400, detail="发货数量必须大于 0")
    # 累计发货数量不能超过订单明细总量，避免 80 双的订单发出 9999 双
    ordered_qty = sum(_num(i.quantity) for i in db.query(SalesOrderItem).filter(
        SalesOrderItem.order_id == order.id).all())
    if ordered_qty > 0 and qty > 0:
        shipped = sum(_num(d.quantity) for d in db.query(Delivery).filter(
            Delivery.sales_order_id == order.id).all())
        if shipped + qty > ordered_qty + 1e-6:
            raise HTTPException(status_code=400,
                                detail=f"累计发货数量超过订单数量：订单 {ordered_qty:g}，已发 {shipped:g}，本次 {qty:g}")
    no = "DN-" + now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]
    row = Delivery(
        delivery_no=no,
        sales_order_id=order.id,
        customer_id=payload.customer_id or order.customer_id,
        delivery_date=payload.delivery_date or now(),
        quantity=qty,
        tracking_no=payload.tracking_no,
        carrier=payload.carrier,
        status=payload.status or "已发货",
        note=payload.note,
    )
    db.add(row)
    # 发货后回写销售订单状态（已确认 → 发货），不覆盖已完成/取消
    if order.status == "已确认":
        order.status = "发货"
    db.commit()
    db.refresh(row)
    return {"message": "发货记录已保存", "id": row.id, "delivery_no": row.delivery_no}


@router.put("/deliveries/{item_id}")
def update_delivery(item_id: int, payload: DeliveryIn, db: Session = Depends(get_db)):
    row = db.query(Delivery).filter(Delivery.id == item_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="发货记录不存在")
    old_order_id = row.sales_order_id
    updates = payload.model_dump(exclude_unset=True)
    target_order_id = updates.get("sales_order_id", row.sales_order_id)
    target_order = db.query(SalesOrder).filter(SalesOrder.id == target_order_id).first()
    if not target_order:
        raise HTTPException(status_code=404, detail="销售订单不存在")
    if target_order.status == "取消":
        raise HTTPException(status_code=400, detail="目标订单已取消，不能关联发货")
    if (target_order.status or "草稿") == "草稿":
        raise HTTPException(status_code=400, detail="目标销售订单尚未确认，请先确认订单后再关联发货")

    new_qty = float(updates.get("quantity", row.quantity) or 0)
    if new_qty <= 0:
        raise HTTPException(status_code=400, detail="发货数量必须大于 0")
    ordered_qty = sum(_num(i.quantity) for i in db.query(SalesOrderItem).filter(
        SalesOrderItem.order_id == target_order.id).all())
    if ordered_qty > 0:
        shipped_others = sum(_num(d.quantity) for d in db.query(Delivery).filter(
            Delivery.sales_order_id == target_order.id, Delivery.id != row.id).all())
        if shipped_others + new_qty > ordered_qty + 1e-6:
            raise HTTPException(status_code=400,
                                detail=f"累计发货数量超过订单数量：订单 {ordered_qty:g}，已发 {shipped_others:g}，本次 {new_qty:g}")

    for key, value in updates.items():
        setattr(row, key, value)
    # 发货单改挂到别的订单时，两张订单的状态都要跟着变
    if row.sales_order_id != old_order_id:
        db.flush()
        old_order = db.query(SalesOrder).filter(SalesOrder.id == old_order_id).first()
        if old_order and old_order.status == "发货" and db.query(Delivery).filter(
                Delivery.sales_order_id == old_order_id).count() == 0:
            confirmed = db.query(Receivable).filter(Receivable.source_no == old_order.order_no).first() is not None
            old_order.status = "已确认" if confirmed else "草稿"
        if target_order.status == "已确认":
            target_order.status = "发货"
    db.commit()
    db.refresh(row)
    return {"message": "发货记录已更新", "id": row.id}


@router.delete("/deliveries/{item_id}", status_code=204)
def delete_delivery(item_id: int, db: Session = Depends(get_db)):
    row = db.query(Delivery).filter(Delivery.id == item_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="发货记录不存在")
    order_id = row.sales_order_id
    db.delete(row)
    db.flush()
    # 若该订单已无任何发货单，且状态停留在"发货"，回退到"已确认"
    remaining = db.query(Delivery).filter(Delivery.sales_order_id == order_id).count()
    if remaining == 0:
        order = db.query(SalesOrder).filter(SalesOrder.id == order_id).first()
        if order and order.status == "发货":
            # 只有真正确认过（生成过应收）才回退到「已确认」；草稿单直接发的货，删掉后回到「草稿」
            confirmed = db.query(Receivable).filter(Receivable.source_no == order.order_no).first() is not None
            order.status = "已确认" if confirmed else "草稿"
    db.commit()
    return None


# ---------------- 催款清单（应收账龄）----------------

def _age_bucket(days: int | None) -> str:
    if days is None:
        return "未设到期日"
    if days <= 0:
        return "未到期"
    if days <= 30:
        return "1-30天"
    if days <= 60:
        return "31-60天"
    if days <= 90:
        return "61-90天"
    return "90天以上"


@router.get("/collections")
def collection_list(db: Session = Depends(get_db)):
    """应收账龄清单：按客户分组，未收余额按账龄分档。"""
    today = date.today()
    receivables = db.query(Receivable).all()
    customers = {c.id: c.name for c in db.query(Customer).all()}

    rows = []
    for r in receivables:
        amount, received = _num(r.amount), _num(r.received)
        unpaid = round(max(0.0, amount - received), 2)
        if unpaid <= 0.01:
            continue
        due = r.due_date
        d = due.date() if isinstance(due, datetime) else due
        days = (today - d).days if d else None
        name = (r.customer_name or customers.get(r.customer_id) or "").strip()
        rows.append({
            "id": r.id,
            "receivable_no": r.receivable_no,
            "customer_id": r.customer_id,
            "customer_name": name or "未指定客户",
            "source_no": r.source_no or "",
            "amount": round(amount, 2),
            "received": round(received, 2),
            "unpaid": unpaid,
            "due_date": _iso(due),
            "age_days": days,
            "age_bucket": _age_bucket(days),
            "status": r.status or "未收",
        })

    rows.sort(key=lambda x: (x["age_days"] is None, -(x["age_days"] or 0), -x["unpaid"]))

    buckets = ["未到期", "1-30天", "31-60天", "61-90天", "90天以上", "未设到期日"]
    summary = {b: round(sum(r["unpaid"] for r in rows if r["age_bucket"] == b), 2) for b in buckets}
    summary["total"] = round(sum(r["unpaid"] for r in rows), 2)
    summary["overdue"] = round(sum(r["unpaid"] for r in rows if (r["age_days"] or 0) > 0), 2)

    # 按客户汇总，便于"先催谁"
    by_customer = defaultdict(lambda: {"unpaid": 0.0, "overdue": 0.0, "count": 0, "max_age": 0, "source_nos": []})
    for r in rows:
        agg = by_customer[r["customer_name"]]
        agg["unpaid"] = round(agg["unpaid"] + r["unpaid"], 2)
        agg["overdue"] = round(agg["overdue"] + (r["unpaid"] if (r["age_days"] or 0) > 0 else 0), 2)
        agg["count"] += 1
        agg["max_age"] = max(agg["max_age"], r["age_days"] or 0)
        if r["source_no"]:
            agg["source_nos"].append(r["source_no"])
    customers_out = [
        {
            "name": name,
            "customer_id": next((r["customer_id"] for r in rows if r["customer_name"] == name), None),
            "unpaid": round(a["unpaid"], 2),
            "overdue": round(a["overdue"], 2),
            "count": a["count"],
            "max_age": a["max_age"],
            "source_nos": a["source_nos"][:10],
        }
        for name, a in by_customer.items()
    ]
    customers_out.sort(key=lambda x: (-x["overdue"], -x["unpaid"]))

    return {"summary": summary, "customers": customers_out, "rows": rows}


@router.post("/collections/{item_id}/settle")
def settle_collection(item_id: int, payload: SettleRequest, db: Session = Depends(get_db)):
    """催款清单里直接登记收款：核销应收 + 记收款流水。"""
    row = db.query(Receivable).filter(Receivable.id == item_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="应收记录不存在")
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="收款金额必须大于 0")
    remaining = _num(row.amount) - _num(row.received)
    if payload.amount > remaining + 1e-6:
        raise HTTPException(status_code=400, detail=f"收款金额超出应收余额（剩余 ¥{remaining:.2f}）")
    row.received = _num(row.received) + payload.amount
    done, amount = _num(row.received), _num(row.amount)
    row.status = "已收清" if done + 0.01 >= amount else ("部分收款" if done > 0 else "未收")
    payment = Payment(
        kind="收款",
        party=row.customer_name,
        amount=payload.amount,
        method=payload.method or "转账",
        status="已登记",
        paid_at=now(),
        note=f"催款核销 {row.receivable_no}" + (f"；{payload.note}" if payload.note else ""),
    )
    db.add(payment)
    db.flush()
    db.add(PaymentAllocation(payment_id=payment.id, kind="收款",
                             source_type="应收", source_id=row.id, amount=payload.amount))
    db.commit()
    db.refresh(row)
    return {"message": f"已收款 ¥{payload.amount:.2f}", "unpaid": round(max(0.0, amount - done), 2)}
