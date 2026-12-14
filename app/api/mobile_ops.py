"""移动端领料与质检扫码：车间现场不用在长表里翻找，扫工单号即可操作。

领料按 BOM 算出应领量，提交后扣库存并写「生产领料」流水；
质检扫码登记来料/工序/成品检，结果进入质检台账与生产报表。
"""
from app.timeutil import now
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    WorkOrder, BomItem, Product, Inventory, InventoryTxn, QualityCheck,
)
from app.schemas import MaterialIssueIn, QualityScanIn

router = APIRouter(prefix="/api/v1/mobile", tags=["移动领料质检"])


def _order_by_no(db: Session, order_no: str) -> WorkOrder:
    order = db.query(WorkOrder).filter(WorkOrder.order_no == (order_no or "").strip()).first()
    if not order:
        raise HTTPException(status_code=404, detail=f"未找到工单 {order_no}")
    if order.status == "取消":
        raise HTTPException(status_code=400, detail="该工单已取消，不能操作")
    return order


def _stock(db: Session, product_id: int) -> float:
    row = db.query(Inventory).filter(Inventory.product_id == product_id).first()
    return float(row.quantity or 0) if row else 0.0


def _issued(db: Session, order: WorkOrder, product_id: int) -> float:
    """按工单号累计已领数量（流水里用负数记出库）。"""
    rows = db.query(InventoryTxn).filter(
        InventoryTxn.kind == "生产领料",
        InventoryTxn.ref_type == "工单",
        InventoryTxn.ref_no == order.order_no,
        InventoryTxn.product_id == product_id,
    ).all()
    return round(sum(abs(float(r.quantity or 0)) for r in rows), 4)


@router.get("/work-orders/{order_id}/materials")
def order_materials(order_id: int, db: Session = Depends(get_db)):
    """按工单 BOM 列出应领物料、已领数量、剩余需求与当前库存。"""
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="工单不存在")
    items = db.query(BomItem).filter(
        BomItem.parent_product_id == order.product_id, BomItem.status == "启用"
    ).order_by(BomItem.id).all()
    result = []
    for item in items:
        product = db.query(Product).filter(Product.id == item.child_product_id).first()
        if not product:
            continue
        need = float(order.quantity or 0) * float(item.quantity or 0) * (1 + float(item.loss_rate or 0) / 100)
        need = round(need, 4)
        issued = _issued(db, order, product.id)
        result.append({
            "product_id": product.id, "sku": product.sku, "name": product.name,
            "kind": item.kind or "外购", "unit_qty": float(item.quantity or 0),
            "loss_rate": float(item.loss_rate or 0), "need_qty": need,
            "issued_qty": issued, "remain_qty": round(max(0.0, need - issued), 4),
            "stock": _stock(db, product.id),
        })
    return {
        "order_id": order.id, "order_no": order.order_no,
        "product_name": (db.query(Product).filter(Product.id == order.product_id).first() or Product(name="")).name,
        "quantity": float(order.quantity or 0),
        "items": result,
        "message": f"该工单 BOM 共 {len(result)} 项物料" if result else "该产品尚未维护 BOM，可手填物料领用（需先有商品档案）",
    }


@router.post("/material-issue", status_code=201)
def material_issue(payload: MaterialIssueIn, db: Session = Depends(get_db)):
    """扫码领料：扣减库存 + 记生产领料流水，按工单累计已领量。"""
    order = _order_by_no(db, payload.order_no)
    qty = float(payload.quantity or 0)
    if qty <= 0:
        raise HTTPException(status_code=400, detail="领料数量必须大于 0")
    product = db.query(Product).filter(Product.id == payload.product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="物料不存在")

    inv = db.query(Inventory).filter(Inventory.product_id == product.id).first()
    current = float(inv.quantity or 0) if inv else 0.0
    if current < qty:
        raise HTTPException(status_code=400, detail=f"库存不足：{product.name} 当前 {current:g} 件，需要 {qty:g} 件")
    if not inv:
        inv = Inventory(product_id=product.id, quantity=0.0, safety_stock=0.0)
        db.add(inv)
        db.flush()
    inv.quantity = current - qty
    note = f"扫码领料 · {payload.worker or '现场'}" + (f" · {payload.note}" if payload.note else "")
    txn = InventoryTxn(
        product_id=product.id, kind="生产领料", quantity=-qty,
        balance=float(inv.quantity), ref_type="工单", ref_no=order.order_no,
        note=note, occurred_at=now(),
    )
    db.add(txn)
    db.commit()
    db.refresh(txn)

    bom = db.query(BomItem).filter(
        BomItem.parent_product_id == order.product_id,
        BomItem.child_product_id == product.id, BomItem.status == "启用",
    ).first()
    need = float(order.quantity or 0) * float(bom.quantity or 0) * (1 + float(bom.loss_rate or 0) / 100) if bom else 0.0
    issued = _issued(db, order, product.id)
    return {
        "txn_id": txn.id, "order_no": order.order_no,
        "product_id": product.id, "product_name": product.name,
        "quantity": qty, "balance": float(inv.quantity),
        "need_qty": round(need, 4), "issued_qty": issued,
        "remain_qty": round(max(0.0, need - issued), 4),
        "message": f"领料成功：{product.name} {qty:g} 件，库存余额 {float(inv.quantity):g} 件",
    }


@router.post("/quality-checks/scan", status_code=201)
def quality_scan(payload: QualityScanIn, db: Session = Depends(get_db)):
    """扫码质检：工单号带出检验对象，快速登记合格/不合格与不良描述。"""
    target = (payload.target or "").strip()
    order_no = (payload.order_no or "").strip()
    if order_no:
        order = _order_by_no(db, order_no)
        if not target:
            product = db.query(Product).filter(Product.id == order.product_id).first()
            target = f"{order.order_no}" + (f" · {product.name}" if product else "")
    if not target:
        raise HTTPException(status_code=400, detail="请扫描工单号或填写检验对象")
    kind = payload.kind or "工序检"
    if kind not in ("来料检", "工序检", "成品检"):
        raise HTTPException(status_code=400, detail="检验类型只能是来料检/工序检/成品检")
    result = payload.result or "合格"
    if result not in ("合格", "不合格"):
        raise HTTPException(status_code=400, detail="检验结果只能是合格/不合格")
    if result == "不合格" and not (payload.defect or "").strip():
        raise HTTPException(status_code=400, detail="判定不合格时必须填写不良描述")

    row = QualityCheck(
        kind=kind, target=target, result=result,
        inspector=payload.inspector, defect=payload.defect,
        note=payload.note, checked_at=now(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "id": row.id, "kind": row.kind, "target": row.target, "result": row.result,
        "inspector": row.inspector, "defect": row.defect,
        "message": f"{kind}已登记：{target} · {result}",
    }


@router.get("/work-orders/{order_id}/quality-checks")
def order_quality_checks(order_id: int, db: Session = Depends(get_db)):
    """查看某工单关联的质检记录（按检验对象中的工单号匹配）。"""
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="工单不存在")
    rows = db.query(QualityCheck).filter(
        QualityCheck.target.contains(order.order_no)
    ).order_by(QualityCheck.id.desc()).all()
    return [{
        "id": r.id, "kind": r.kind, "target": r.target, "result": r.result,
        "inspector": r.inspector, "defect": r.defect,
        "checked_at": r.checked_at.isoformat() if r.checked_at else None,
    } for r in rows]
