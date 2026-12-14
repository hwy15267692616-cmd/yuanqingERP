"""采购业务接口：带明细的采购单、详情、确认入库联动库存与应付。"""
from app.timeutil import now
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    PurchaseOrder, PurchaseOrderItem, Product, Inventory, InventoryTxn, Payable, PaymentAllocation,
)
from app.schemas import PurchaseOrderWithItemsIn

router = APIRouter(prefix="/api/v1/purchase-orders", tags=["采购业务"])


def _stock(db: Session, product_id: int) -> float:
    inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
    return float(inv.quantity or 0) if inv else 0.0


def _add_stock(db: Session, product_id: int, delta: float):
    inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
    if not inv:
        inv = Inventory(product_id=product_id, quantity=0.0, safety_stock=0.0)
        db.add(inv)
        db.flush()
    inv.quantity = float(inv.quantity or 0) + delta
    return inv


def _log_txn(db: Session, product_id: int, kind: str, qty: float,
             ref_type: str, ref_no: str, note: str = ""):
    """记录一条库存流水，balance 为变动后结存。"""
    db.add(InventoryTxn(
        product_id=product_id, kind=kind, quantity=qty,
        balance=_stock(db, product_id), ref_type=ref_type, ref_no=ref_no,
        note=note, occurred_at=now(),
    ))


def _detail(db: Session, order: PurchaseOrder):
    items = []
    for row in db.query(PurchaseOrderItem).filter(PurchaseOrderItem.order_id == order.id).all():
        product = db.query(Product).filter(Product.id == row.product_id).first()
        items.append({
            "id": row.id,
            "product_id": row.product_id,
            "product_name": product.name if product else f"#{row.product_id}",
            "sku": product.sku if product else "",
            "quantity": row.quantity,
            "unit_price": row.unit_price,
            "subtotal": round(float(row.quantity or 0) * float(row.unit_price or 0), 2),
        })
    return {
        "id": order.id,
        "order_no": order.order_no,
        "supplier": order.supplier,
        "amount": order.amount,
        "status": order.status,
        "order_date": order.order_date.isoformat() if order.order_date else None,
        "note": order.note,
        "items": items,
    }


@router.post("/with-items", status_code=201)
def create_purchase_with_items(payload: PurchaseOrderWithItemsIn, db: Session = Depends(get_db)):
    """创建带明细的采购单，金额自动按明细计算。"""
    if not payload.items:
        raise HTTPException(status_code=400, detail="采购单至少需要一个商品明细")
    for i in payload.items:
        if float(i.quantity or 0) <= 0:
            raise HTTPException(status_code=400, detail="采购数量必须大于 0")
        if float(i.unit_price or 0) < 0:
            raise HTTPException(status_code=400, detail="采购单价不能为负数")
    st = (payload.status or "草稿").strip()
    if st not in ("草稿", "取消"):
        raise HTTPException(status_code=400, detail="新建采购单只能为草稿，请保存后点击收货入库")
    amount = sum(float(i.quantity or 0) * float(i.unit_price or 0) for i in payload.items)
    order = PurchaseOrder(
        order_no=payload.order_no, supplier=payload.supplier,
        amount=round(amount, 2), status=st, note=payload.note,
    )
    from sqlalchemy.exc import IntegrityError
    try:
        db.add(order)
        db.flush()
        for item in payload.items:
            if not db.query(Product).filter(Product.id == item.product_id).first():
                db.rollback()
                raise HTTPException(status_code=404, detail=f"商品 #{item.product_id} 不存在")
            db.add(PurchaseOrderItem(
                order_id=order.id, product_id=item.product_id,
                quantity=item.quantity or 0, unit_price=item.unit_price or 0,
            ))
        db.commit()
        db.refresh(order)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"采购单号「{payload.order_no}」已存在，请更换单号")
    return _detail(db, order)


@router.get("/{order_id}/detail")
def purchase_detail(order_id: int, db: Session = Depends(get_db)):
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="采购单不存在")
    return _detail(db, order)


@router.post("/{order_id}/receive")
def receive_purchase(order_id: int, db: Session = Depends(get_db)):
    """采购入库：按明细增加库存、记库存流水、生成应付账款。重复入库会被拦截。"""
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="采购单不存在")
    if order.status == "取消":
        raise HTTPException(status_code=400, detail="采购单已取消，不能入库")
    if order.status in ("已入库", "完成"):
        raise HTTPException(status_code=409, detail="该采购单已入库，不能重复收货")

    items = db.query(PurchaseOrderItem).filter(PurchaseOrderItem.order_id == order_id).all()
    for item in items:
        qty = float(item.quantity or 0)
        if qty <= 0:
            continue
        _add_stock(db, item.product_id, qty)
        _log_txn(db, item.product_id, "采购入库", qty, "采购单", order.order_no)

    # 生成应付账款
    existing = db.query(Payable).filter(
        Payable.source_no == order.order_no,
        Payable.source_type == "采购单",
    ).first()
    if not existing and float(order.amount or 0) > 0:
        from app.api.payments import settle_open_for_payable
        payable_no = f"AP-{order.order_no}-{order.id}"
        ap = Payable(
            payable_no=payable_no, supplier=order.supplier, source_type="采购单",
            source_no=order.order_no, amount=float(order.amount or 0), paid=0.0,
            status="未付", note=f"由采购单 {order.order_no} 入库生成",
        )
        db.add(ap)
        settle_open_for_payable(db, ap)

    order.status = "已入库"
    db.commit()
    db.refresh(order)
    return {"message": "采购已入库，库存已增加，应付账款已生成", "order": _detail(db, order)}


@router.put("/{order_id}/with-items")
def update_purchase_with_items(order_id: int, payload: PurchaseOrderWithItemsIn, db: Session = Depends(get_db)):
    """修改草稿状态的采购单及其商品明细。"""
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="采购单不存在")
    if (order.status or "草稿") != "草稿":
        raise HTTPException(status_code=400, detail="只有「草稿」状态的采购单可以修改；如需改动请先点「反审核（撤回草稿）」")
    if not payload.items:
        raise HTTPException(status_code=400, detail="采购单至少需要一个商品明细")
    for i in payload.items:
        if float(i.quantity or 0) <= 0:
            raise HTTPException(status_code=400, detail="采购数量必须大于 0")
        if float(i.unit_price or 0) < 0:
            raise HTTPException(status_code=400, detail="采购单价不能为负数")

    from sqlalchemy.exc import IntegrityError
    try:
        order.order_no = payload.order_no
        order.supplier = payload.supplier
        order.note = payload.note
        order.amount = round(sum(float(i.quantity or 0) * float(i.unit_price or 0) for i in payload.items), 2)
        db.query(PurchaseOrderItem).filter(PurchaseOrderItem.order_id == order.id).delete()
        db.flush()
        for item in payload.items:
            if not db.query(Product).filter(Product.id == item.product_id).first():
                db.rollback()
                raise HTTPException(status_code=404, detail=f"商品 #{item.product_id} 不存在")
            db.add(PurchaseOrderItem(
                order_id=order.id, product_id=item.product_id,
                quantity=item.quantity or 0, unit_price=item.unit_price or 0,
            ))
        db.commit()
        db.refresh(order)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"采购单号「{payload.order_no}」已存在，请更换单号")
    return _detail(db, order)


@router.post("/{order_id}/unreceive")
def unreceive_purchase(order_id: int, db: Session = Depends(get_db)):
    """采购反审核（撤回草稿）：未付款且库存够扣回时，退回入库库存、删除应付账款，恢复草稿状态。"""
    order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="采购单不存在")
    if (order.status or "草稿") == "草稿":
        raise HTTPException(status_code=400, detail="该采购单已经是草稿状态，可以直接修改")
    if order.status != "已入库":
        raise HTTPException(status_code=400, detail=f"当前状态「{order.status}」不支持反审核撤回")

    aps = db.query(Payable).filter(
        Payable.source_no == order.order_no,
        Payable.source_type == "采购单",
    ).all()
    for ap in aps:
        alloc_cnt = db.query(PaymentAllocation).filter(
            PaymentAllocation.source_type == "应付", PaymentAllocation.source_id == ap.id
        ).count()
        if float(ap.paid or 0) > 1e-4 or alloc_cnt > 0:
            raise HTTPException(
                status_code=400,
                detail=f"无法撤回：该采购单已付款核销 ¥{float(ap.paid or 0):,.2f}，不能强行撤回破坏账目（如需撤回请先在「收付款流水」删除对应付款记录）。",
            )

    from collections import defaultdict
    need_revert = defaultdict(float)
    txns = db.query(InventoryTxn).filter(
        InventoryTxn.ref_type == "采购单",
        InventoryTxn.ref_no == order.order_no,
        InventoryTxn.kind.in_(["采购入库", "采购反审核"]),
    ).all()
    for t in txns:
        need_revert[t.product_id] += float(t.quantity or 0)

    short = []
    for product_id, added_qty in need_revert.items():
        if added_qty > 1e-6:
            avail = _stock(db, product_id)
            if avail + 1e-6 < added_qty:
                prod = db.query(Product).filter(Product.id == product_id).first()
                short.append(f"{prod.name if prod else product_id} 需扣回 {added_qty:g} 但当前库存仅剩 {avail:g}（已被领用）")
    if short:
        raise HTTPException(status_code=400, detail="无法撤回：" + "；".join(short))

    for product_id, added_qty in need_revert.items():
        if added_qty > 1e-6:
            deduct = round(added_qty, 4)
            _add_stock(db, product_id, -deduct)
            _log_txn(db, product_id, "采购反审核", -deduct, "采购单", order.order_no,
                     note=f"采购单 {order.order_no} 反审核撤回草稿，扣回入库量")

    for ap in aps:
        db.delete(ap)
    order.status = "草稿"
    db.commit()
    db.refresh(order)
    return {"message": "已撤回为草稿：入库的库存已扣回，关联未付账款已移除，现在可修改或删除该采购单", "order": _detail(db, order)}
