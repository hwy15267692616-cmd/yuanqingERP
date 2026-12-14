"""财务业务接口：应收/应付核销、收付款登记、财务概览。"""
from app.timeutil import now
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import Receivable, Payable, Payment, PaymentAllocation, Customer, Supplier
from app.schemas import ReceivableIn, PayableIn, SettleRequest

router = APIRouter(prefix="/api/v1/finance", tags=["财务业务"])


def _refresh_status(row):
    """按已核销金额刷新单据状态。"""
    amount = float(row.amount or 0)
    is_receivable = hasattr(row, "received")
    done = float((row.received if is_receivable else row.paid) or 0)
    if amount <= 1e-4:
        row.status = "已收清" if is_receivable else "已付清"
    elif done <= 0:
        row.status = "未收" if is_receivable else "未付"
    elif done + 1e-4 >= amount:
        row.status = "已收清" if is_receivable else "已付清"
    else:
        row.status = "部分收款" if is_receivable else "部分付款"


@router.get("/receivables")
def list_receivables(db: Session = Depends(get_db)):
    return db.query(Receivable).order_by(Receivable.id.desc()).all()


@router.post("/receivables", status_code=201)
def create_receivable(payload: ReceivableIn, db: Session = Depends(get_db)):
    import uuid
    amt = float(payload.amount or 0)
    if amt <= 0:
        raise HTTPException(status_code=400, detail="应收金额必须大于 0")
    cust_name = (payload.customer_name or "").strip() or None
    if not cust_name and payload.customer_id:
        c = db.query(Customer).filter(Customer.id == payload.customer_id).first()
        if c:
            cust_name = c.name
    no = f"AR-{now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4]}"
    due = payload.due_date
    if due is None:
        from datetime import timedelta
        from app.api.settings import get_number
        due = now() + timedelta(days=int(get_number(db, "payment_term_days", 30)))
    row = Receivable(
        receivable_no=no, customer_id=payload.customer_id, customer_name=cust_name,
        source_type=payload.source_type or "销售订单", source_no=payload.source_no,
        amount=amt, received=0.0, status="未收",
        due_date=due, note=payload.note,
    )
    db.add(row)
    from app.api.payments import settle_open_for_receivable
    settle_open_for_receivable(db, row)
    db.commit()
    db.refresh(row)
    return row


@router.post("/receivables/{item_id}/settle")
def settle_receivable(item_id: int, payload: SettleRequest, db: Session = Depends(get_db)):
    """收款核销：核销金额不能超应收余额，同时登记一笔收款流水。"""
    row = db.query(Receivable).filter(Receivable.id == item_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="应收记录不存在")
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="核销金额必须大于 0")
    remaining = float(row.amount or 0) - float(row.received or 0)
    if payload.amount > remaining + 1e-6:
        raise HTTPException(status_code=400, detail=f"核销金额超出应收余额（剩余 ¥{remaining:.2f}）")
    row.received = float(row.received or 0) + payload.amount
    _refresh_status(row)
    payment = Payment(
        kind="收款", party=row.customer_name, amount=payload.amount,
        method=payload.method or "转账", status="已登记",
        paid_at=now(), note=f"核销 {row.receivable_no}" + (f"；{payload.note}" if payload.note else ""),
    )
    db.add(payment)
    db.flush()
    db.add(PaymentAllocation(payment_id=payment.id, kind="收款",
                             source_type="应收", source_id=row.id, amount=payload.amount))
    db.commit()
    db.refresh(row)
    return {"message": f"已收款 ¥{payload.amount:.2f}", "record": row}


@router.get("/payables")
def list_payables(db: Session = Depends(get_db)):
    return db.query(Payable).order_by(Payable.id.desc()).all()


@router.post("/payables", status_code=201)
def create_payable(payload: PayableIn, db: Session = Depends(get_db)):
    import uuid
    amt = float(payload.amount or 0)
    if amt <= 0:
        raise HTTPException(status_code=400, detail="应付金额必须大于 0")
    sup_name = (payload.supplier or "").strip() or None
    if not sup_name and payload.supplier_id:
        s = db.query(Supplier).filter(Supplier.id == payload.supplier_id).first()
        if s:
            sup_name = s.name
    no = f"AP-{now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4]}"
    row = Payable(
        payable_no=no, supplier_id=payload.supplier_id, supplier=sup_name,
        source_type=payload.source_type or "采购单", source_no=payload.source_no,
        amount=amt, paid=0.0, status="未付",
        due_date=payload.due_date, note=payload.note,
    )
    db.add(row)
    from app.api.payments import settle_open_for_payable
    settle_open_for_payable(db, row)
    db.commit()
    db.refresh(row)
    return row


@router.post("/payables/{item_id}/settle")
def settle_payable(item_id: int, payload: SettleRequest, db: Session = Depends(get_db)):
    """付款核销：核销金额不能超应付余额，同时登记一笔付款流水。"""
    row = db.query(Payable).filter(Payable.id == item_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="应付记录不存在")
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="核销金额必须大于 0")
    remaining = float(row.amount or 0) - float(row.paid or 0)
    if payload.amount > remaining + 1e-6:
        raise HTTPException(status_code=400, detail=f"核销金额超出应付余额（剩余 ¥{remaining:.2f}）")
    row.paid = float(row.paid or 0) + payload.amount
    _refresh_status(row)
    payment = Payment(
        kind="付款", party=row.supplier, amount=payload.amount,
        method=payload.method or "转账", status="已登记",
        paid_at=now(), note=f"核销 {row.payable_no}" + (f"；{payload.note}" if payload.note else ""),
    )
    db.add(payment)
    db.flush()
    db.add(PaymentAllocation(payment_id=payment.id, kind="付款",
                             source_type="应付", source_id=row.id, amount=payload.amount))
    db.commit()
    db.refresh(row)
    return {"message": f"已付款 ¥{payload.amount:.2f}", "record": row}


@router.get("/summary")
def finance_summary(db: Session = Depends(get_db)):
    """财务概览：应收、应付、已收、已付、未收、未付、收付款流水合计。"""
    from sqlalchemy import func
    ar_amount = db.query(func.coalesce(func.sum(Receivable.amount), 0.0)).scalar()
    ar_received = db.query(func.coalesce(func.sum(Receivable.received), 0.0)).scalar()
    ap_amount = db.query(func.coalesce(func.sum(Payable.amount), 0.0)).scalar()
    ap_paid = db.query(func.coalesce(func.sum(Payable.paid), 0.0)).scalar()
    income = db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(Payment.kind == "收款").scalar()
    expense = db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(Payment.kind == "付款").scalar()
    return {
        "receivable_total": round(float(ar_amount), 2),
        "received_total": round(float(ar_received), 2),
        "receivable_open": round(float(ar_amount) - float(ar_received), 2),
        "payable_total": round(float(ap_amount), 2),
        "paid_total": round(float(ap_paid), 2),
        "payable_open": round(float(ap_amount) - float(ap_paid), 2),
        "cash_in": round(float(income), 2),
        "cash_out": round(float(expense), 2),
        "net_cash": round(float(income) - float(expense), 2),
    }


@router.put("/receivables/{item_id}/due-date")
def set_receivable_due_date(item_id: int, payload: dict, db: Session = Depends(get_db)):
    """单独调整某张应收的到期日：不同客户账期不一样，不必改全局配置。"""
    row = db.query(Receivable).filter(Receivable.id == item_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="应收记录不存在")
    raw = str(payload.get("due_date") or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="请填写到期日")
    try:
        d = datetime.fromisoformat(raw[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    row.due_date = d
    db.commit()
    return {"message": f"到期日已设为 {d.date().isoformat()}", "due_date": d.date().isoformat()}
