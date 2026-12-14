"""库存调整接口：手动盘盈盘亏并自动记流水。"""
from app.timeutil import now
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import Product, Inventory, InventoryTxn
from app.schemas import InventoryTxnIn

router = APIRouter(prefix="/api/v1/inventory", tags=["库存调整"])


@router.post("/adjust", status_code=201)
def adjust_inventory(payload: InventoryTxnIn, db: Session = Depends(get_db)):
    """手动调整库存：qty 正数入库、负数出库，写入流水并更新结存。"""
    if not db.query(Product).filter(Product.id == payload.product_id).first():
        raise HTTPException(status_code=404, detail="商品不存在")
    if payload.quantity == 0:
        raise HTTPException(status_code=400, detail="调整数量不能为 0")
    kind = payload.kind or ("盘盈" if payload.quantity > 0 else "盘亏")
    inv = db.query(Inventory).filter(Inventory.product_id == payload.product_id).first()
    if not inv:
        inv = Inventory(product_id=payload.product_id, quantity=0.0, safety_stock=0.0)
        db.add(inv)
        db.flush()
    inv.quantity = float(inv.quantity or 0) + float(payload.quantity)
    if inv.quantity < 0:
        raise HTTPException(status_code=400, detail="调整后库存不能为负")
    txn = InventoryTxn(
        product_id=payload.product_id, kind=kind, quantity=float(payload.quantity),
        balance=float(inv.quantity), ref_type=payload.ref_type or "手动",
        ref_no=payload.ref_no, note=payload.note, occurred_at=now(),
    )
    db.add(txn)
    db.commit()
    db.refresh(txn)
    return txn
