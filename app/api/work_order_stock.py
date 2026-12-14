"""工单完工入库：车间报工做出来的良品，按工单计入成品库存。

设计要点（工厂老板视角）：
- 报工时自动入库，不用再多点一次；
- 入库量 = 报工完成数 - 不良数，最多不超过工单计划量，超产部分要人工确认；
- 幂等：重复调用只补差额，绝不重复加库存；
- 每次入库都写「完工入库」库存流水，ref_no 记工单号，可追溯。
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import WorkOrder, WorkLog, Product, Inventory, InventoryTxn, Routing, RoutingStep
from app.timeutil import now

router = APIRouter(prefix="/api/v1/work-orders", tags=["完工入库"])


def _inventory(db: Session, product_id: int) -> Inventory:
    inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
    if not inv:
        inv = Inventory(product_id=product_id, quantity=0.0, safety_stock=0.0)
        db.add(inv)
        db.flush()
    return inv


def _current_stock(db: Session, product_id: int) -> float:
    inv = db.query(Inventory).filter(Inventory.product_id == product_id).first()
    return float(inv.quantity or 0) if inv else 0.0


def _active_routing_steps(db: Session, product_id: int | None) -> list[RoutingStep]:
    if not product_id:
        return []
    routing = db.query(Routing).filter(
        Routing.product_id == product_id, Routing.status == "启用"
    ).order_by(Routing.id.desc()).first()
    if not routing:
        return []
    return db.query(RoutingStep).filter(
        RoutingStep.routing_id == routing.id
    ).order_by(RoutingStep.seq, RoutingStep.id).all()


def _order_step_names(db: Session, order: WorkOrder | None) -> list[str]:
    """优先取工单自身的工序快照（WorkOrderStepRate），若无则回退产品启用工艺路线。"""
    if not order:
        return []
    from app.models import WorkOrderStepRate
    wo_rates = db.query(WorkOrderStepRate).filter(
        WorkOrderStepRate.work_order_id == order.id
    ).order_by(WorkOrderStepRate.seq, WorkOrderStepRate.id).all()
    if wo_rates:
        return [(r.process_name or "").strip() for r in wo_rates if (r.process_name or "").strip()]
    steps = _active_routing_steps(db, order.product_id)
    return [(s.name or "").strip() for s in steps if (s.name or "").strip()]


def finished_good_qty(db: Session, order_id: int) -> float:
    """累计良品数 = 完工工序（或无多工序时的全部报工）完成数 − 不良数。

    若产品维护了多道启用工序（如 裁断 → 缝帮 → 成型），前道半成品工序（裁断、缝帮）
    只代表在制品流转，不能提前算作成品入库，只有末道工序（或非前道自定义报工）计入成品。
    """
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    logs = db.query(WorkLog).filter(WorkLog.work_order_id == order_id).all()
    if not logs:
        return 0.0
    step_names = _order_step_names(db, order)
    if len(step_names) >= 2:
        intermediate = set(step_names[:-1])
        target_logs = [l for l in logs if (l.process or "").strip() not in intermediate]
    else:
        target_logs = logs
    net = sum(float(l.quantity or 0) - float(l.defect_quantity or 0) for l in target_logs)
    return round(max(0.0, net), 4)


def sync_order_progress_and_stock(db: Session, order: WorkOrder, note: str = "") -> dict:
    """根据最新报工记录同步工单状态（草稿/已下达 → 生产中 → 完工）并自动入库良品。"""
    db.flush()
    logs = db.query(WorkLog).filter(WorkLog.work_order_id == order.id).all()
    good = finished_good_qty(db, order.id)
    plan = float(order.quantity or 0)
    if logs and order.status in ("草稿", "已下达"):
        order.status = "生产中"
    if plan > 0 and good + 1e-6 >= plan and order.status in ("生产中", "已下达"):
        order.status = "完工"
    return stock_in(db, order, note=note)


def reconcile_order_after_log_change(db: Session, order: WorkOrder, note: str = "") -> dict:
    """报工被删除、修改或工单改计划量后，双向校准完工入库库存与工单状态。"""
    db.flush()
    logs = db.query(WorkLog).filter(WorkLog.work_order_id == order.id).all()
    good = finished_good_qty(db, order.id)
    plan = float(order.quantity or 0)
    target = min(good, plan) if plan > 0 else good
    already = received_qty(db, order.order_no)

    res = {"in_qty": 0.0, "total_in": already, "balance": _current_stock(db, order.product_id)}
    if already > target + 1e-6:
        excess = round(already - target, 4)
        avail = _current_stock(db, order.product_id)
        if avail + 1e-6 < excess:
            raise HTTPException(
                status_code=400,
                detail=f"无法删改该报工：自动入库的成品已被发货或领用（需冲回库存 {excess:g}，当前库存仅剩 {avail:g}）",
            )
        inv = _inventory(db, order.product_id)
        inv.quantity = round(float(inv.quantity or 0) - excess, 4)
        db.add(InventoryTxn(
            product_id=order.product_id, kind="完工入库", quantity=-excess,
            balance=float(inv.quantity), ref_type="工单", ref_no=order.order_no,
            note=note or f"工单 {order.order_no} 删改报工冲回入库", occurred_at=now(),
        ))
        db.flush()
        res = {"in_qty": -excess, "total_in": round(already - excess, 4), "balance": float(inv.quantity)}
    elif target > already + 1e-6 and order.status != "取消":
        res = stock_in(db, order, note=note)

    if order.status != "取消":
        if not logs and order.status in ("生产中", "完工"):
            order.status = "已下达"
        elif plan > 0 and good + 1e-6 < plan and order.status == "完工":
            order.status = "生产中"
        elif plan > 0 and good + 1e-6 >= plan and order.status in ("草稿", "已下达", "生产中"):
            order.status = "完工"
        elif logs and order.status in ("草稿", "已下达"):
            order.status = "生产中"
    return res


def received_qty(db: Session, order_no: str) -> float:
    """该工单已入库数量（按「完工入库」流水累计，天然幂等）。"""
    qty = db.query(func.coalesce(func.sum(InventoryTxn.quantity), 0.0)).filter(
        InventoryTxn.kind == "完工入库",
        InventoryTxn.ref_type == "工单",
        InventoryTxn.ref_no == order_no,
    ).scalar()
    return round(float(qty or 0), 4)


def stock_in(db: Session, order: WorkOrder, note: str = "") -> dict:
    """把本单尚未入库的良品补进成品库存。调用方负责 commit。"""
    # 报工记录是刚 add 的，Session 配了 autoflush=False，必须先 flush 才统计得到
    db.flush()
    plan = float(order.quantity or 0)
    good = finished_good_qty(db, order.id)
    target = min(good, plan) if plan > 0 else good
    already = received_qty(db, order.order_no)
    delta = round(target - already, 4)
    if delta <= 0:
        return {
            "in_qty": 0.0, "total_in": already, "balance": _current_stock(db, order.product_id),
            "message": "本单良品已全部入库，无需重复入库",
        }

    inv = _inventory(db, order.product_id)
    inv.quantity = float(inv.quantity or 0) + delta
    db.add(InventoryTxn(
        product_id=order.product_id, kind="完工入库", quantity=delta,
        balance=float(inv.quantity), ref_type="工单", ref_no=order.order_no,
        note=note or f"工单 {order.order_no} 报工良品入库", occurred_at=now(),
    ))
    db.flush()
    return {
        "in_qty": delta, "total_in": round(already + delta, 4),
        "balance": float(inv.quantity),
        "message": f"完工入库成功：{delta:g} 件已计入成品库存",
    }


def _row(db: Session, order: WorkOrder, products: dict) -> dict:
    plan = float(order.quantity or 0)
    good = finished_good_qty(db, order.id)
    already = received_qty(db, order.order_no)
    target = min(good, plan) if plan > 0 else good
    p = products.get(order.product_id)
    return {
        "order_id": order.id,
        "order_no": order.order_no,
        "product_id": order.product_id,
        "product_name": p.name if p else f"商品#{order.product_id}",
        "unit": (p.unit if p else "件") or "件",
        "status": order.status or "草稿",
        "plan_qty": plan,
        "good_qty": good,
        "in_qty": already,
        "remain_qty": round(max(0.0, target - already), 4),
        "stock": _current_stock(db, order.product_id),
    }


@router.get("/stock-summary")
def stock_summary(db: Session = Depends(get_db)):
    """完工入库总览：每张工单的计划量、良品量、已入库、可入库。"""
    products = {p.id: p for p in db.query(Product).all()}
    orders = db.query(WorkOrder).order_by(WorkOrder.id.desc()).all()
    return [_row(db, o, products) for o in orders]


@router.get("/{order_id}/stock-status")
def stock_status(order_id: int, db: Session = Depends(get_db)):
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="工单不存在")
    products = {p.id: p for p in db.query(Product).all()}
    return _row(db, order, products)


@router.post("/{order_id}/finish-to-stock")
def finish_to_stock(order_id: int, db: Session = Depends(get_db)):
    """手动补入库：报工已自动入库，这里用于补漏、返工后补入库等场景。"""
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="工单不存在")
    if order.status == "取消":
        raise HTTPException(status_code=400, detail="已取消的工单不能入库")
    result = stock_in(db, order, note=f"工单 {order.order_no} 手动完工入库")
    db.commit()
    return {
        "message": result["message"], "order_no": order.order_no,
        "in_qty": result["in_qty"], "total_in": result["total_in"],
        "balance": result["balance"],
    }
