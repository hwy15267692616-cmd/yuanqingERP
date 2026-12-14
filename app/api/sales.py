"""销售订单业务接口：带明细的订单创建、订单详情、确认扣库存。"""
from app.timeutil import now
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    SalesOrder, SalesOrderItem, Product, Customer, Inventory, InventoryTxn,
    Receivable, Delivery, PaymentAllocation, SalesReturn,
)
from app.schemas import SalesOrderWithItemsIn, OrderConfirmRequest, SalesReturnIn

router = APIRouter(prefix="/api/v1/sales-orders", tags=["销售业务"])


def _order_detail(db: Session, order: SalesOrder):
    items = []
    for row in db.query(SalesOrderItem).filter(SalesOrderItem.order_id == order.id).all():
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
    customer = db.query(Customer).filter(Customer.id == order.customer_id).first()
    returns = []
    for ret in db.query(SalesReturn).filter(SalesReturn.sales_order_id == order.id).order_by(SalesReturn.id.desc()).all():
        prod = db.query(Product).filter(Product.id == ret.product_id).first()
        returns.append({
            "id": ret.id,
            "return_no": ret.return_no,
            "product_id": ret.product_id,
            "product_name": prod.name if prod else f"#{ret.product_id}",
            "quantity": round(float(ret.quantity or 0), 4),
            "unit_price": round(float(ret.unit_price or 0), 2),
            "amount": round(float(ret.amount or 0), 2),
            "reason": ret.reason or "",
            "returned_at": ret.returned_at.strftime("%Y-%m-%d %H:%M") if ret.returned_at else "",
        })
    return {
        "id": order.id,
        "order_no": order.order_no,
        "customer_id": order.customer_id,
        "customer_name": customer.name if customer else f"#{order.customer_id}",
        "amount": order.amount,
        "status": order.status,
        "order_date": order.order_date.isoformat() if order.order_date else None,
        "note": order.note,
        "items": items,
        "returns": returns,
    }


@router.post("/with-items", status_code=201)
def create_order_with_items(payload: SalesOrderWithItemsIn, db: Session = Depends(get_db)):
    """创建带明细的销售订单，金额自动按明细计算。"""
    if not payload.items:
        raise HTTPException(status_code=400, detail="订单至少需要一个商品明细")
    for i in payload.items:
        if float(i.quantity or 0) <= 0:
            raise HTTPException(status_code=400, detail="商品数量必须大于 0")
        if float(i.unit_price or 0) < 0:
            raise HTTPException(status_code=400, detail="单价不能为负数")
    if not db.query(Customer).filter(Customer.id == payload.customer_id).first():
        raise HTTPException(status_code=404, detail="客户不存在")

    st = (payload.status or "草稿").strip()
    if st not in ("草稿", "取消"):
        raise HTTPException(status_code=400, detail="新建销售订单只能为草稿，请保存后点击确认")
    amount = sum(float(i.quantity or 0) * float(i.unit_price or 0) for i in payload.items)
    order = SalesOrder(
        order_no=payload.order_no, customer_id=payload.customer_id,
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
            db.add(SalesOrderItem(
                order_id=order.id, product_id=item.product_id,
                quantity=item.quantity or 0, unit_price=item.unit_price or 0,
            ))
        db.commit()
        db.refresh(order)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"销售订单号「{payload.order_no}」已存在，请更换单号")
    return _order_detail(db, order)


@router.get("/{order_id}/detail")
def order_detail(order_id: int, db: Session = Depends(get_db)):
    order = db.query(SalesOrder).filter(SalesOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    return _order_detail(db, order)


@router.post("/{order_id}/confirm")
def confirm_order(order_id: int, payload: OrderConfirmRequest, db: Session = Depends(get_db)):
    """确认订单：按明细扣减库存。库存不足则整单拒绝，不产生部分扣减。"""
    order = db.query(SalesOrder).filter(SalesOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.status == "取消":
        raise HTTPException(status_code=400, detail="订单已取消，不能确认")
    if order.status in ("已确认", "发货", "完成"):
        raise HTTPException(status_code=409, detail="该订单已确认，不能重复扣库存")

    items = db.query(SalesOrderItem).filter(SalesOrderItem.order_id == order_id).all()
    if payload.deduct_inventory and items:
        # 同一商品可能拆成多行明细，必须按商品聚合需求量后统一校验、统一扣减，
        # 否则逐行校验每行都"库存够"、逐行扣减却会把库存扣成负数。
        from collections import defaultdict
        need_by_product = defaultdict(float)
        for item in items:
            qty = float(item.quantity or 0)
            if qty <= 0:
                raise HTTPException(status_code=400, detail="订单明细里有非正数数量，无法确认，请先修正明细")
            need_by_product[item.product_id] += qty

        short = []
        for product_id, need in need_by_product.items():
            inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
            available = float(inv.quantity or 0) if inv else 0.0
            if available < need:
                product = db.query(Product).filter(Product.id == product_id).first()
                short.append(f"{product.name if product else product_id} 需 {need:g} 仅 {available:g}")
        if short:
            raise HTTPException(status_code=400, detail="库存不足：" + "；".join(short))

        for product_id, need in need_by_product.items():
            inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
            inv.quantity = float(inv.quantity or 0) - need
            db.add(InventoryTxn(
                product_id=product_id, kind="销售出库", quantity=-need,
                balance=float(inv.quantity), ref_type="销售单", ref_no=order.order_no,
                occurred_at=now(),
            ))

    # 生成应收账款（按订单金额，避免重复）
    existing = db.query(Receivable).filter(
        Receivable.source_no == order.order_no,
        Receivable.source_type == "销售订单",
    ).first()
    if not existing and float(order.amount or 0) > 0:
        customer = db.query(Customer).filter(Customer.id == order.customer_id).first()
        from datetime import timedelta
        from app.api.settings import get_number
        from app.api.payments import settle_open_for_receivable
        # 到期日按系统配置的账期自动算，催款清单才能按账龄分档
        days = int(get_number(db, "payment_term_days", 30))
        due = now() + timedelta(days=days)
        ar = Receivable(
            receivable_no=f"AR-{order.order_no}-{order.id}",
            customer_id=order.customer_id,
            customer_name=customer.name if customer else None,
            source_type="销售订单", source_no=order.order_no,
            amount=float(order.amount or 0), received=0.0, status="未收",
            due_date=due,
        )
        db.add(ar)
        settle_open_for_receivable(db, ar)

    order.status = "已确认"
    db.commit()
    db.refresh(order)
    return {"message": "订单已确认，库存已按明细扣减，应收账款已生成" if payload.deduct_inventory else "订单已确认（未扣库存）", "order": _order_detail(db, order)}


@router.put("/{order_id}/with-items")
def update_order_with_items(order_id: int, payload: SalesOrderWithItemsIn, db: Session = Depends(get_db)):
    """修改草稿状态的销售订单及其商品明细。"""
    order = db.query(SalesOrder).filter(SalesOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if (order.status or "草稿") != "草稿":
        raise HTTPException(status_code=400, detail="只有「草稿」状态的订单可以修改；如需改动请先点「反审核（撤回草稿）」")
    if not payload.items:
        raise HTTPException(status_code=400, detail="订单至少需要一个商品明细")
    for i in payload.items:
        if float(i.quantity or 0) <= 0:
            raise HTTPException(status_code=400, detail="商品数量必须大于 0")
        if float(i.unit_price or 0) < 0:
            raise HTTPException(status_code=400, detail="单价不能为负数")
    if not db.query(Customer).filter(Customer.id == payload.customer_id).first():
        raise HTTPException(status_code=404, detail="客户不存在")

    from sqlalchemy.exc import IntegrityError
    try:
        order.order_no = payload.order_no
        order.customer_id = payload.customer_id
        order.note = payload.note
        order.amount = round(sum(float(i.quantity or 0) * float(i.unit_price or 0) for i in payload.items), 2)
        db.query(SalesOrderItem).filter(SalesOrderItem.order_id == order.id).delete()
        db.flush()
        for item in payload.items:
            if not db.query(Product).filter(Product.id == item.product_id).first():
                db.rollback()
                raise HTTPException(status_code=404, detail=f"商品 #{item.product_id} 不存在")
            db.add(SalesOrderItem(
                order_id=order.id, product_id=item.product_id,
                quantity=item.quantity or 0, unit_price=item.unit_price or 0,
            ))
        db.commit()
        db.refresh(order)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"销售订单号「{payload.order_no}」已存在，请更换单号")
    return _order_detail(db, order)


@router.post("/{order_id}/unconfirm")
def unconfirm_order(order_id: int, db: Session = Depends(get_db)):
    """反审核（撤回草稿）：未发货且未收款时，自动退回扣减的库存、删除应收账款，恢复草稿可修改状态。"""
    order = db.query(SalesOrder).filter(SalesOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if (order.status or "草稿") == "草稿":
        raise HTTPException(status_code=400, detail="该订单已经是草稿状态，可以直接修改")
    if order.status == "取消":
        raise HTTPException(status_code=400, detail="已取消的订单不能反审核")

    # 1) 检查是否已经发货
    deliv_count = db.query(Delivery).filter(Delivery.sales_order_id == order.id).count()
    if order.status == "发货" or deliv_count > 0:
        raise HTTPException(
            status_code=400,
            detail=f"无法撤回：该订单已有 {deliv_count or 1} 条发货记录。若客户退货请用「销售退货」；若系误登发货请先到「发货记录」删除发货单后再撤回。",
        )
    if db.query(SalesReturn).filter(SalesReturn.sales_order_id == order.id).count() > 0:
        raise HTTPException(status_code=400, detail="无法撤回：该订单已发生销售退货记录，不能撤回草稿")

    # 2) 检查关联应收是否已经收过钱或被预收款核销
    ars = db.query(Receivable).filter(
        Receivable.source_no == order.order_no,
        Receivable.source_type == "销售订单",
    ).all()
    for ar in ars:
        alloc_cnt = db.query(PaymentAllocation).filter(
            PaymentAllocation.source_type == "应收", PaymentAllocation.source_id == ar.id
        ).count()
        if float(ar.received or 0) > 1e-4 or alloc_cnt > 0:
            raise HTTPException(
                status_code=400,
                detail=f"无法撤回：该订单已收款核销 ¥{float(ar.received or 0):,.2f}，不能强行撤回破坏账目（如需撤回请先在「收付款流水」删除对应收款记录）。",
            )

    # 3) 按本单实际扣过的库存精确退回原样
    from collections import defaultdict
    net_by_prod = defaultdict(float)
    txns = db.query(InventoryTxn).filter(
        InventoryTxn.ref_type == "销售单",
        InventoryTxn.ref_no == order.order_no,
        InventoryTxn.kind.in_(["销售出库", "反审核退回"]),
    ).all()
    for t in txns:
        net_by_prod[t.product_id] += float(t.quantity or 0)

    for product_id, net_qty in net_by_prod.items():
        if net_qty < -1e-6:
            restore_qty = round(-net_qty, 4)
            inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
            if not inv:
                inv = Inventory(product_id=product_id, quantity=0.0, safety_stock=0.0)
                db.add(inv)
                db.flush()
            inv.quantity = round(float(inv.quantity or 0) + restore_qty, 4)
            db.add(InventoryTxn(
                product_id=product_id, kind="反审核退回", quantity=restore_qty,
                balance=float(inv.quantity), ref_type="销售单", ref_no=order.order_no,
                note=f"销售订单 {order.order_no} 反审核撤回草稿，退回库存", occurred_at=now(),
            ))

    for ar in ars:
        db.delete(ar)
    order.status = "草稿"
    db.commit()
    db.refresh(order)
    return {"message": "已撤回为草稿：扣减的库存已原数退回，关联未收账款已移除，现在可修改或删除该订单", "order": _order_detail(db, order)}


@router.post("/{order_id}/return", status_code=201)
def create_sales_return(order_id: int, payload: SalesReturnIn, db: Session = Depends(get_db)):
    """销售退货：针对已发货订单登记退货，自动加回成品库存、记退货流水并冲减客户应收账款。"""
    import uuid
    from app.api.finance import _refresh_status

    order = db.query(SalesOrder).filter(SalesOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="销售订单不存在")
    if (order.status or "") not in ("发货", "完成"):
        raise HTTPException(status_code=400, detail="只有「已发货」的订单可登记销售退货；若订单尚未发货请直接点「反审核（撤回草稿）」")

    qty = float(payload.quantity or 0)
    if qty <= 0:
        raise HTTPException(status_code=400, detail="退货数量必须大于 0")

    order_items = db.query(SalesOrderItem).filter(
        SalesOrderItem.order_id == order.id,
        SalesOrderItem.product_id == payload.product_id,
    ).all()
    if not order_items:
        raise HTTPException(status_code=400, detail="该商品不在本张销售订单明细中")

    ordered_prod_qty = sum(float(i.quantity or 0) for i in order_items)
    unit_price = float(order_items[0].unit_price or 0)
    already_ret_prod = sum(
        float(r.quantity or 0) for r in db.query(SalesReturn).filter(
            SalesReturn.sales_order_id == order.id,
            SalesReturn.product_id == payload.product_id,
        ).all()
    )
    if already_ret_prod + qty > ordered_prod_qty + 1e-6:
        raise HTTPException(
            status_code=400,
            detail=f"退货数量超出该商品下单数量（下单 {ordered_prod_qty:g}，已退 {already_ret_prod:g}，本次 {qty:g}）",
        )

    shipped_total = sum(
        float(d.quantity or 0) for d in db.query(Delivery).filter(Delivery.sales_order_id == order.id).all()
    )
    already_ret_total = sum(
        float(r.quantity or 0) for r in db.query(SalesReturn).filter(SalesReturn.sales_order_id == order.id).all()
    )
    if shipped_total > 0 and already_ret_total + qty > shipped_total + 1e-6:
        raise HTTPException(
            status_code=400,
            detail=f"累计退货数量超出已发货数量（已发 {shipped_total:g}，已退 {already_ret_total:g}，本次 {qty:g}）",
        )

    # 1) 成品加回库存 + 记库存流水
    inv = db.query(Inventory).filter(Inventory.product_id == payload.product_id).first()
    if not inv:
        inv = Inventory(product_id=payload.product_id, quantity=0.0, safety_stock=0.0)
        db.add(inv)
        db.flush()
    inv.quantity = round(float(inv.quantity or 0) + qty, 4)
    ret_no = f"SR-{now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4]}"
    reason_txt = (payload.reason or "").strip()
    db.add(InventoryTxn(
        product_id=payload.product_id, kind="销售退货", quantity=qty,
        balance=float(inv.quantity), ref_type="销售单", ref_no=order.order_no,
        note=f"销售退货 {ret_no}" + (f" · {reason_txt}" if reason_txt else ""),
        occurred_at=now(),
    ))

    # 2) 扣减订单净额与客户应收账款（若客户此前已全额付款，超出部分自动释放回客户预收余额）
    ret_amount = round(qty * unit_price, 2)
    order.amount = round(max(0.0, float(order.amount or 0) - ret_amount), 2)

    ar = db.query(Receivable).filter(
        Receivable.source_no == order.order_no,
        Receivable.source_type == "销售订单",
    ).first()
    if ar:
        ar.amount = round(max(0.0, float(ar.amount or 0) - ret_amount), 2)
        if float(ar.received or 0) > ar.amount + 1e-4:
            excess = round(float(ar.received or 0) - ar.amount, 2)
            allocs = db.query(PaymentAllocation).filter(
                PaymentAllocation.source_type == "应收",
                PaymentAllocation.source_id == ar.id,
            ).order_by(PaymentAllocation.id.desc()).all()
            rem_release = excess
            for a in allocs:
                if rem_release <= 1e-4:
                    break
                cut = min(float(a.amount or 0), rem_release)
                a.amount = round(float(a.amount or 0) - cut, 2)
                if a.amount <= 1e-4:
                    db.delete(a)
                rem_release -= cut
            ar.received = ar.amount
        _refresh_status(ar)

    ret_row = SalesReturn(
        return_no=ret_no, sales_order_id=order.id, product_id=payload.product_id,
        quantity=qty, unit_price=unit_price, amount=ret_amount,
        reason=reason_txt or None, returned_at=now(),
    )
    db.add(ret_row)
    db.commit()
    db.refresh(order)
    return {
        "message": f"退货登记成功：{qty:g} 件已加回库存，应收账款已扣减 ¥{ret_amount:,.2f}",
        "return_no": ret_no,
        "order": _order_detail(db, order),
    }
