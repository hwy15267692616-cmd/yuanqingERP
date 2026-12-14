"""移动端扫码报工：扫码定位工单、带出工序、一步式报工与进度查询。

车间现场的专用路径，与电脑端通用「车间报工」表格并存，不改变原有数据结构。
扫码内容即工单号 order_no（已建唯一索引）。
"""
from app.timeutil import now
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import WorkOrder, WorkLog, Product, Routing, RoutingStep

router = APIRouter(prefix="/api/v1/mobile", tags=["移动报工"])


class ScanReportIn(BaseModel):
    order_no: str
    process: str = "组装"
    worker: str | None = None
    quantity: float = 0
    hours: float = 0
    defect_quantity: float = 0
    note: str | None = None


def _steps(db: Session, product_id: int) -> list[dict]:
    """按产品取启用工艺路线的工序；没有工艺路线时返回空列表，前端退化为手填。"""
    routing = db.query(Routing).filter(
        Routing.product_id == product_id, Routing.status == "启用"
    ).order_by(Routing.id.desc()).first()
    if not routing:
        return []
    steps = db.query(RoutingStep).filter(
        RoutingStep.routing_id == routing.id
    ).order_by(RoutingStep.seq, RoutingStep.id).all()
    return [
        {"id": s.id, "seq": s.seq, "name": s.name, "work_hours": float(s.work_hours or 0)}
        for s in steps
    ]


def _progress_summary(db: Session, order: WorkOrder) -> tuple[float, int, list[dict]]:
    """计算工单成品完成数（良品）、综合进度百分比与各工序进度。"""
    from app.api.work_order_stock import finished_good_qty
    db.flush()
    plan = float(order.quantity or 0)
    good = finished_good_qty(db, order.id)
    steps = _steps(db, order.product_id)
    logs = db.query(WorkLog).filter(WorkLog.work_order_id == order.id).all()

    by_proc: dict[str, float] = {}
    for r in logs:
        key = (r.process or "").strip()
        by_proc[key] = by_proc.get(key, 0.0) + max(0.0, float(r.quantity or 0) - float(r.defect_quantity or 0))

    enriched_steps = []
    for s in steps:
        sdone = round(max(0.0, by_proc.get((s["name"] or "").strip(), 0.0)), 2)
        srem = round(max(0.0, plan - sdone), 2) if plan > 0 else 0.0
        enriched_steps.append({**s, "done_qty": sdone, "remain_qty": srem})

    if plan <= 0:
        pct = 0
    elif good >= plan:
        pct = 100
    elif len(enriched_steps) >= 2:
        # 多工序时按各道工序推进比例折算进度，但未完成末道入库前最高显示 99%
        ratios = [min(1.0, s["done_qty"] / plan) for s in enriched_steps]
        step_pct = round(sum(ratios) / len(enriched_steps) * 100)
        good_pct = round(good / plan * 100)
        pct = min(99, max(step_pct, good_pct))
    else:
        pct = min(99, round(good / plan * 100))

    return good, pct, enriched_steps


def _wo_payload(db: Session, order: WorkOrder) -> dict:
    product = db.query(Product).filter(Product.id == order.product_id).first()
    done, pct, steps = _progress_summary(db, order)
    plan = float(order.quantity or 0)
    return {
        "id": order.id,
        "order_no": order.order_no,
        "status": order.status,
        "product_id": order.product_id,
        "product_name": product.name if product else "",
        "sku": product.sku if product else "",
        "plan_qty": plan,
        "done_qty": round(done, 2),
        "remain_qty": round(max(0.0, plan - done), 2),
        "progress": pct,
        "planned_start": order.planned_start.isoformat() if order.planned_start else None,
        "planned_end": order.planned_end.isoformat() if order.planned_end else None,
        "steps": steps,
    }


@router.get("/work-orders/by-no/{order_no}")
def work_order_by_no(order_no: str, db: Session = Depends(get_db)):
    """扫码/输入工单号定位工单，返回工单信息、进度与工艺工序。"""
    order = db.query(WorkOrder).filter(WorkOrder.order_no == order_no.strip()).first()
    if not order:
        raise HTTPException(status_code=404, detail=f"未找到工单 {order_no}")
    return _wo_payload(db, order)


@router.get("/work-orders/{order_id}/progress")
def work_order_progress(order_id: int, db: Session = Depends(get_db)):
    """工单进度与报工流水，供移动端确认页与完成页刷新。"""
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="工单不存在")
    logs = db.query(WorkLog).filter(WorkLog.work_order_id == order_id).order_by(WorkLog.id).all()
    payload = _wo_payload(db, order)
    payload["logs"] = [
        {
            "id": log.id,
            "process": log.process,
            "worker": log.worker,
            "quantity": float(log.quantity or 0),
            "hours": float(log.hours or 0),
            "defect_quantity": float(log.defect_quantity or 0),
            "logged_at": log.logged_at.isoformat() if log.logged_at else None,
        }
        for log in logs
    ]
    return payload


@router.post("/work-logs/scan")
def scan_report(payload: ScanReportIn, db: Session = Depends(get_db)):
    """一步式扫码报工：用工单号定位，写报工记录并自动推进工单状态。"""
    order_no = (payload.order_no or "").strip()
    if not order_no:
        raise HTTPException(status_code=400, detail="缺少工单号")
    order = db.query(WorkOrder).filter(WorkOrder.order_no == order_no).first()
    if not order:
        raise HTTPException(status_code=404, detail=f"未找到工单 {order_no}")
    if order.status == "取消":
        raise HTTPException(status_code=400, detail="该工单已取消，不能报工")
    if order.status == "完工":
        raise HTTPException(status_code=400, detail="该工单已完工，如需补报请先改为生产中")
    if payload.quantity <= 0:
        raise HTTPException(status_code=400, detail="完成数量必须大于 0")
    if payload.hours < 0 or payload.defect_quantity < 0:
        raise HTTPException(status_code=400, detail="工时和不良数不能为负数")
    if payload.defect_quantity > payload.quantity:
        raise HTTPException(status_code=400, detail="不良数量不能超过本次报工完成数量")

    from app.api.piecework import ensure_worker_saved, resolve_step_piece_rate
    ensure_worker_saved(db, payload.worker)
    proc_name = payload.process or "组装"
    unit_rate = resolve_step_piece_rate(db, order, proc_name)
    good_qty = max(0.0, float(payload.quantity or 0) - float(payload.defect_quantity or 0))

    previous_status = order.status
    log = WorkLog(
        work_order_id=order.id,
        process=proc_name,
        worker=payload.worker,
        quantity=payload.quantity,
        hours=payload.hours,
        defect_quantity=payload.defect_quantity,
        piece_rate=round(unit_rate, 4),
        piece_amount=round(good_qty * unit_rate, 2),
        logged_at=now(),
        note=payload.note,
    )
    db.add(log)

    from app.api.work_order_stock import sync_order_progress_and_stock
    stock_result = sync_order_progress_and_stock(db, order, note=f"报工 {log.process} 自动入库")
    done, pct, _ = _progress_summary(db, order)
    plan = float(order.quantity or 0)
    db.commit()
    db.refresh(log)

    over = round(max(0.0, done - plan), 2) if plan else 0
    return {
        "log": {
            "id": log.id, "work_order_id": order.id, "process": log.process,
            "worker": log.worker, "quantity": float(log.quantity or 0),
            "hours": float(log.hours or 0), "defect_quantity": float(log.defect_quantity or 0),
            "logged_at": log.logged_at.isoformat() if log.logged_at else None,
        },
        "order_no": order.order_no,
        "status_from": previous_status,
        "status_to": order.status,
        "plan_qty": plan,
        "done_qty": round(done, 2),
        "progress": min(100, pct),
        "over_qty": over,
        "stock_in": stock_result,
        "message": (
            f"报工成功：{log.process} {payload.quantity:g} 件 / {payload.hours:g} 小时。"
            + (f" 已自动完工入库 {stock_result['in_qty']:g} 件。" if stock_result["in_qty"] > 0 else "")
            + (f"累计超出计划 {over:g} 件，请留意。" if over else "")
        ),
    }
