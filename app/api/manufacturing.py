"""制造业务接口：MRP 算料与工单成本归集。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    Product, Inventory, BomItem, WorkOrder, WorkLog, Outsource, CostRecord, FactoryProfile,
)
from app.schemas import MrpRequest, CostCalcRequest
from app.api.settings import get_number

router = APIRouter(prefix="/api/v1", tags=["制造业务"])


def _stock(db: Session, product_id: int) -> float:
    inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
    return float(inv.quantity or 0) if inv else 0.0


def _expand_bom(db: Session, product_id: int, qty: float, out: dict, depth: int = 0):
    """递归展开 BOM。自制件继续向下展开，外购/外协件停在净需求。"""
    if depth >= 6:
        return
    children = db.query(BomItem).filter(
        BomItem.parent_product_id == product_id,
        BomItem.status == "启用",
    ).all()
    for item in children:
        need = qty * float(item.quantity or 0) * (1 + float(item.loss_rate or 0) / 100)
        child = db.query(Product).filter(Product.id == item.child_product_id).first()
        if not child:
            continue
        key = int(item.child_product_id)
        rec = out.setdefault(key, {
            "product_id": key,
            "sku": child.sku,
            "name": child.name,
            "kind": item.kind,
            "gross": 0.0,
            "stock": _stock(db, key),
            "net": 0.0,
            "suggestion": "",
            "level": depth + 1,
        })
        old_net = rec["net"]
        rec["gross"] = round(rec["gross"] + need, 4)
        rec["net"] = round(max(0.0, rec["gross"] - rec["stock"]), 4)
        rec["suggestion"] = "下达生产工单" if item.kind == "自制" else ("委外加工" if item.kind == "外协" else "生成采购申请")
        delta_net = round(rec["net"] - old_net, 4)
        if item.kind == "自制" and delta_net > 0:
            _expand_bom(db, key, delta_net, out, depth + 1)


@router.post("/mrp/calculate")
def calculate_mrp(payload: MrpRequest, db: Session = Depends(get_db)):
    """按成品数量和 BOM 展开物料需求，扣除现有库存给出净需求与建议动作。"""
    product = db.query(Product).filter(Product.id == payload.product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="成品不存在")
    if payload.quantity <= 0:
        raise HTTPException(status_code=400, detail="数量必须大于 0")

    out: dict = {}
    _expand_bom(db, product.id, payload.quantity, out)
    if not out:
        return {
            "product": {"id": product.id, "sku": product.sku, "name": product.name},
            "quantity": payload.quantity,
            "items": [],
            "message": "该成品尚未维护 BOM，请先到「BOM 管理」录入物料清单。",
        }
    rows = sorted(out.values(), key=lambda r: (r["level"], r["product_id"]))
    return {
        "product": {"id": product.id, "sku": product.sku, "name": product.name},
        "quantity": payload.quantity,
        "items": rows,
        "shortage_count": sum(1 for r in rows if r["net"] > 0),
        "message": f"展开 {len(rows)} 项物料，其中 {sum(1 for r in rows if r['net'] > 0)} 项需要补料。",
    }


def _material_cost(db: Session, product_id: int, qty: float, out: dict, depth: int = 0):
    """按 BOM 累计材料成本。"""
    if depth >= 6:
        return
    for item in db.query(BomItem).filter(
        BomItem.parent_product_id == product_id, BomItem.status == "启用"
    ).all():
        child = db.query(Product).filter(Product.id == item.child_product_id).first()
        if not child:
            continue
        amount = qty * float(item.quantity or 0) * float(child.cost or 0)
        if item.kind == "自制":
            _material_cost(db, child.id, qty * float(item.quantity or 0), out, depth + 1)
        else:
            out["material"] += amount


@router.post("/work-orders/{order_id}/calculate-cost")
def calculate_work_order_cost(order_id: int, payload: CostCalcRequest, db: Session = Depends(get_db)):
    """归集工单成本：材料（BOM×成本价）+ 人工（报工工时×费率）+ 外协费 + 制造费用。"""
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="工单不存在")

    acc = {"material": 0.0}
    _material_cost(db, order.product_id, float(order.quantity or 0), acc)

    # 费率优先用请求传入，否则读系统配置
    labor_rate = float(payload.labor_rate) if payload.labor_rate is not None else get_number(db, "labor_rate", 50)
    machine_rate = float(payload.machine_rate) if payload.machine_rate is not None else get_number(db, "machine_rate", 0)
    # 系统设置里按「百分数」存（15 表示 15%），接口手动传入时按小数（0.15）；
    # 两种入口统一成小数比例，避免老板填 15 被当成 1500%
    overhead_rate = (float(payload.overhead_rate) if payload.overhead_rate is not None
                     else get_number(db, "overhead_rate", 15) / 100.0)
    profit_margin = get_number(db, "profit_margin", 0.25)
    if profit_margin > 1:
        profit_margin = profit_margin / 100.0

    logs = db.query(WorkLog).filter(WorkLog.work_order_id == order_id).all()
    total_hours = sum(float(log.hours or 0) for log in logs)
    total_qty = sum(float(log.quantity or 0) for log in logs)

    profile = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    wage_mode = (profile.wage_mode if profile and profile.wage_mode else "计件").strip()

    from app.api.piecework import compute_log_piece_amount
    piece_labor = sum(compute_log_piece_amount(db, log, order) for log in logs)

    # 若页面显式切到「手动填写」传入了人工小时费率，则按手动小时费率试算；
    # 否则严格遵循「工厂定制」设定的工资方式（计件 / 计时 / 暂不计算）。
    if payload.labor_rate is not None:
        labor = total_hours * labor_rate
        effective_mode = "手动小时费率"
    elif wage_mode == "计件":
        labor = piece_labor
        effective_mode = "计件"
    elif wage_mode == "计时":
        labor = total_hours * labor_rate
        effective_mode = "计时"
    else:
        labor = 0.0
        effective_mode = "暂不计算"

    machine = total_hours * machine_rate

    outsource = db.query(Outsource).filter(Outsource.work_order_id == order_id).all()
    outsource_fee = sum(float(o.fee or 0) for o in outsource)
    overhead = (acc["material"] + labor) * overhead_rate
    total = acc["material"] + labor + machine + outsource_fee + overhead

    record = db.query(CostRecord).filter(CostRecord.work_order_id == order_id).first()
    if not record:
        record = CostRecord(work_order_id=order_id)
        db.add(record)
    record.material_cost = round(acc["material"], 2)
    record.labor_cost = round(labor, 2)
    record.machine_cost = round(machine, 2)
    record.outsource_cost = round(outsource_fee, 2)
    record.overhead = round(overhead, 2)
    record.total_cost = round(total, 2)
    record.note = f"[{effective_mode}] 报工 {total_qty:g} 件 / {total_hours:g} 小时，单件成本 {round(total / order.quantity, 2) if order.quantity else 0}"
    db.commit()
    db.refresh(record)

    unit = round(total / order.quantity, 2) if order.quantity else 0.0
    product = db.query(Product).filter(Product.id == order.product_id).first()
    return {
        "record": record,
        "wage_mode": effective_mode,
        "quantity": order.quantity,
        "unit_cost": unit,
        "suggested_price": round(unit * (1 + profit_margin), 2),
        "current_price": float(product.price or 0) if product else 0.0,
        "message": f"工单总成本 ¥{round(total, 2):,.2f}（人工按「{effective_mode}」归集 ¥{round(labor, 2):,.2f}），单件 ¥{unit:,.2f}；按 {profit_margin * 100:g}% 毛利建议售价 ¥{round(unit * (1 + profit_margin), 2):,.2f}。",
    }
