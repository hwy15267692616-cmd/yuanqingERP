"""收付款流水：手工登记时自动冲减应收/应付，删除流水时精确回滚。

以前在「收付款流水」直接记一笔收款，现金收入涨了、催款清单却还挂着账。
现在按往来单位自动匹配未结清的应收（付款匹配应付），从最早到期的一张开始冲减，
并用 PaymentAllocation 记下核销明细，删掉这笔流水时把已收/已付还原。
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    Payment, PaymentAllocation, Receivable, Payable, Customer, Supplier,
)
from app.schemas import PaymentIn
from app.api.finance import _refresh_status
from app.timeutil import now

router = APIRouter(prefix="/api/v1/payments", tags=["收付款"])


def _open_receivables(db: Session, party: str):
    name = (party or "").strip()
    if not name:
        return []
    ids = [c.id for c in db.query(Customer).filter(Customer.name == name).all()]
    rows = list(db.query(Receivable).filter(Receivable.customer_name == name).all())
    if ids:
        rows += db.query(Receivable).filter(Receivable.customer_id.in_(ids)).all()
    seen, out = set(), []
    for r in rows:
        if r.id in seen:
            continue
        seen.add(r.id)
        if float(r.amount or 0) - float(r.received or 0) > 0.01:
            out.append(r)
    out.sort(key=lambda r: (r.due_date or datetime.max, r.id))
    return out


def _open_payables(db: Session, party: str):
    name = (party or "").strip()
    if not name:
        return []
    ids = [s.id for s in db.query(Supplier).filter(Supplier.name == name).all()]
    rows = list(db.query(Payable).filter(Payable.supplier == name).all())
    if ids:
        rows += db.query(Payable).filter(Payable.supplier_id.in_(ids)).all()
    seen, out = set(), []
    for r in rows:
        if r.id in seen:
            continue
        seen.add(r.id)
        if float(r.amount or 0) - float(r.paid or 0) > 0.01:
            out.append(r)
    out.sort(key=lambda r: (r.due_date or datetime.max, r.id))
    return out


def _auto_settle(db: Session, payment: Payment, amount: float) -> float:
    """按最早到期的未结清单据依次冲减，返回实际核销金额。"""
    kind = (payment.kind or "").strip()
    if kind == "收款":
        rows, source_type = _open_receivables(db, payment.party), "应收"
    elif kind == "付款":
        rows, source_type = _open_payables(db, payment.party), "应付"
    else:
        return 0.0

    left = float(amount)
    allocations = []
    for r in rows:
        if left <= 1e-6:
            break
        if source_type == "应收":
            open_amt = float(r.amount or 0) - float(r.received or 0)
            use = min(open_amt, left)
            r.received = float(r.received or 0) + use
        else:
            open_amt = float(r.amount or 0) - float(r.paid or 0)
            use = min(open_amt, left)
            r.paid = float(r.paid or 0) + use
        _refresh_status(r)
        allocations.append(PaymentAllocation(
            payment_id=payment.id, kind=kind, source_type=source_type,
            source_id=r.id, amount=use,
        ))
        left -= use
    for a in allocations:
        db.add(a)
    return round(float(amount) - left, 2)


def _rollback(db: Session, payment_id: int) -> int:
    """删除流水前，把这笔钱从应收/应付里还原。"""
    rows = db.query(PaymentAllocation).filter(
        PaymentAllocation.payment_id == payment_id).all()
    for a in rows:
        if a.source_type == "应收":
            r = db.query(Receivable).filter(Receivable.id == a.source_id).first()
            if r:
                r.received = max(0.0, float(r.received or 0) - float(a.amount or 0))
                _refresh_status(r)
        else:
            r = db.query(Payable).filter(Payable.id == a.source_id).first()
            if r:
                r.paid = max(0.0, float(r.paid or 0) - float(a.amount or 0))
                _refresh_status(r)
        db.delete(a)
    return len(rows)


def _unallocated_payments(db: Session, kind: str, party_names: list[str]) -> list[Payment]:
    """查找同一往来单位尚未核销完的预收/预付或超额收付款流水（按时间先后）。"""
    from sqlalchemy import func
    names = {n.strip() for n in party_names if n and n.strip()}
    if not names:
        return []
    candidates = db.query(Payment).filter(Payment.kind == kind).order_by(Payment.paid_at, Payment.id).all()
    out = []
    for p in candidates:
        if (p.party or "").strip() not in names:
            continue
        used = float(db.query(func.coalesce(func.sum(PaymentAllocation.amount), 0.0)).filter(
            PaymentAllocation.payment_id == p.id
        ).scalar())
        rem = round(float(p.amount or 0) - used, 4)
        if rem > 1e-4:
            out.append((p, rem))
    return out


def settle_open_for_receivable(db: Session, row: Receivable) -> float:
    """新生成应收账款时，自动用该客户之前未核销完的预收定金/多收款冲抵。"""
    db.flush()
    names = []
    if row.customer_name:
        names.append(row.customer_name)
    if row.customer_id:
        c = db.query(Customer).filter(Customer.id == row.customer_id).first()
        if c and c.name:
            names.append(c.name)
    need = float(row.amount or 0) - float(row.received or 0)
    if need <= 1e-4:
        return 0.0
    used_total = 0.0
    for pay, avail in _unallocated_payments(db, "收款", names):
        if need <= 1e-4:
            break
        use = round(min(avail, need), 2)
        if use <= 0:
            continue
        row.received = float(row.received or 0) + use
        _refresh_status(row)
        db.add(PaymentAllocation(
            payment_id=pay.id, kind="收款", source_type="应收",
            source_id=row.id, amount=use,
        ))
        need -= use
        used_total += use
    return round(used_total, 2)


def settle_open_for_payable(db: Session, row: Payable) -> float:
    """新生成应付账款时，自动用该供应商之前未核销完的预付款/多付款冲抵。"""
    db.flush()
    names = []
    if row.supplier:
        names.append(row.supplier)
    if row.supplier_id:
        s = db.query(Supplier).filter(Supplier.id == row.supplier_id).first()
        if s and s.name:
            names.append(s.name)
    need = float(row.amount or 0) - float(row.paid or 0)
    if need <= 1e-4:
        return 0.0
    used_total = 0.0
    for pay, avail in _unallocated_payments(db, "付款", names):
        if need <= 1e-4:
            break
        use = round(min(avail, need), 2)
        if use <= 0:
            continue
        row.paid = float(row.paid or 0) + use
        _refresh_status(row)
        db.add(PaymentAllocation(
            payment_id=pay.id, kind="付款", source_type="应付",
            source_id=row.id, amount=use,
        ))
        need -= use
        used_total += use
    return round(used_total, 2)


@router.get("")
def list_payments(skip: int = 0, limit: int = 10000, db: Session = Depends(get_db)):
    return db.query(Payment).order_by(Payment.id.desc()).offset(max(0, skip)).limit(min(max(limit, 1), 10000)).all()


@router.post("", status_code=201)
def create_payment(payload: PaymentIn, db: Session = Depends(get_db)):
    amount = float(payload.amount or 0)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="金额必须大于 0")
    kind = (payload.kind or "").strip()
    if kind not in ("收款", "付款"):
        raise HTTPException(status_code=400, detail="收付款类型必须是「收款」或「付款」")
    data = payload.model_dump(exclude_unset=True)
    data["kind"] = kind
    if "party" in data and data["party"] is not None:
        data["party"] = str(data["party"]).strip()
    payment = Payment(**data)
    if not getattr(payment, "paid_at", None):
        payment.paid_at = now()
    db.add(payment)
    db.flush()
    settled = _auto_settle(db, payment, amount)
    db.commit()
    db.refresh(payment)
    msg = f"已登记{payment.kind} ¥{amount:,.2f}"
    if settled > 0:
        msg += f"，自动冲减{'应收' if payment.kind == '收款' else '应付'} ¥{settled:,.2f}"
    else:
        msg += "，未匹配到该单位的未结清单据，已单独登记"
    return {
        "id": payment.id, "kind": payment.kind, "party": payment.party,
        "amount": payment.amount, "method": payment.method,
        "status": payment.status,
        "paid_at": payment.paid_at.isoformat() if payment.paid_at else None,
        "note": payment.note, "message": msg, "settled_amount": settled,
    }


@router.put("/{item_id}")
def update_payment(item_id: int, payload: PaymentIn, db: Session = Depends(get_db)):
    obj = db.query(Payment).filter(Payment.id == item_id).first()
    if not obj:
        raise HTTPException(status_code=404, detail="记录不存在")
    updates = payload.model_dump(exclude_unset=True)
    labels = {"kind": "类型", "amount": "金额", "party": "往来单位"}
    for key, label in labels.items():
        if key in updates and str(updates[key]) != str(getattr(obj, key, None)):
            raise HTTPException(status_code=400,
                                detail=f"已自动核销的流水不能改「{label}」，请删除后重新登记")
    for key, value in updates.items():
        setattr(obj, key, value)
    db.commit()
    db.refresh(obj)
    return obj


@router.delete("/{item_id}", status_code=204)
def delete_payment(item_id: int, db: Session = Depends(get_db)):
    obj = db.query(Payment).filter(Payment.id == item_id).first()
    if not obj:
        raise HTTPException(status_code=404, detail="记录不存在")
    _rollback(db, item_id)
    db.delete(obj)
    db.commit()
    return None
