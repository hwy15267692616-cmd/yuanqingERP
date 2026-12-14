"""轻量排产：按工单剩余量、工艺工时与设备占用，排出每道工序的计划时间。

不追求 APS 的复杂约束，只解决中小工厂最常见的问题：
「这张单什么时候能做完、要用哪台设备、会不会撞车」。
排产结果只读计算，点「写入计划」才回写工单的计划时间。
"""
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    Equipment, WorkOrder, WorkLog, Product, Routing, RoutingStep, User,
)
from app.schemas import SchedulePlanIn, ScheduleApplyIn
from app.api.auth import current_user

router = APIRouter(prefix="/api/v1/scheduling", tags=["轻量排产"])

DAY_START = 8  # 上班时间 08:00，可在页面上按工厂实际改（后端常量，注释说明）


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="minutes") if dt else None


def _parse(value: str) -> datetime:
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"时间格式无效：{value}")


def _shift_to_work(cur: datetime, hours_per_day: float) -> datetime:
    """把时间点挪到工作时间窗口内。"""
    if cur.hour < DAY_START:
        return cur.replace(hour=DAY_START, minute=0, second=0, microsecond=0)
    if cur.hour >= DAY_START + hours_per_day:
        return (cur + timedelta(days=1)).replace(hour=DAY_START, minute=0, second=0, microsecond=0)
    return cur


def _add_hours(start: datetime, hours: float, hours_per_day: float) -> datetime:
    """按每天工作小时折算结束时间，跨天自动顺延到次日上班。"""
    cur = _shift_to_work(start, hours_per_day)
    remain = float(hours)
    while remain > 1e-9:
        left_today = (DAY_START + hours_per_day) - (cur.hour + cur.minute / 60 + cur.second / 3600)
        if left_today <= 1e-9:
            cur = (cur + timedelta(days=1)).replace(hour=DAY_START, minute=0, second=0, microsecond=0)
            continue
        if remain <= left_today:
            return cur + timedelta(hours=remain)
        remain -= left_today
        cur = (cur + timedelta(days=1)).replace(hour=DAY_START, minute=0, second=0, microsecond=0)
    return cur


def _done_qty(db: Session, order_id: int) -> float:
    from app.api.work_order_stock import finished_good_qty
    return finished_good_qty(db, order_id)


def _steps(db: Session, product_id: int) -> list[RoutingStep]:
    routing = db.query(Routing).filter(
        Routing.product_id == product_id, Routing.status == "启用"
    ).order_by(Routing.id.desc()).first()
    if not routing:
        return []
    return db.query(RoutingStep).filter(RoutingStep.routing_id == routing.id).order_by(RoutingStep.seq).all()


def _match_equipment(equipments: list[Equipment], process_name: str) -> Equipment | None:
    """工序名与设备「可承接工序」做包含匹配；不考虑维修/停用设备。"""
    for eq in equipments:
        names = [n.strip() for n in (eq.process or "").replace("，", ",").replace("/", ",").split(",") if n.strip()]
        if process_name in names or any(n in process_name or process_name in n for n in names):
            return eq
    return None


@router.post("/plan")
def build_plan(payload: SchedulePlanIn, db: Session = Depends(get_db), _: User = Depends(current_user)):
    """计算排产计划（只读，不写数据库）。"""
    hours_per_day = float(payload.hours_per_day or 8)
    if hours_per_day <= 0 or hours_per_day > 24:
        raise HTTPException(status_code=400, detail="每天工作小时应在 0~24 之间")
    if payload.start_date:
        try:
            anchor = datetime.fromisoformat(payload.start_date.replace("Z", "")).replace(tzinfo=None)
        except ValueError:
            raise HTTPException(status_code=400, detail="开始日期格式应为 YYYY-MM-DD")
    else:
        from app.timeutil import now as _now
        anchor = _now().replace(hour=DAY_START, minute=0, second=0, microsecond=0)
    anchor = anchor.replace(hour=DAY_START, minute=0, second=0, microsecond=0)

    query = db.query(WorkOrder).filter(WorkOrder.status.in_(["已下达", "生产中"]))
    if payload.work_order_ids:
        query = query.filter(WorkOrder.id.in_(payload.work_order_ids))
    orders = query.order_by(WorkOrder.planned_start, WorkOrder.id).all()
    if not orders:
        return {
            "message": "没有可排产的工单。请先创建工单并把状态改为「已下达」。",
            "plans": [], "equipment_load": [], "warnings": ["没有已下达或生产中的工单"],
        }

    equipments = db.query(Equipment).filter(Equipment.status == "可用").all()
    busy_until: dict[int, datetime] = {eq.id: anchor for eq in equipments}
    equip_hours: dict[int, float] = {eq.id: 0.0 for eq in equipments}
    virtual_until = anchor
    plans, warnings = [], []

    for order in orders:
        product = db.query(Product).filter(Product.id == order.product_id).first()
        remain_qty = float(order.quantity or 0) - _done_qty(db, order.id)
        if remain_qty <= 0:
            continue
        steps = _steps(db, order.product_id)
        if not steps:
            warnings.append(f"{order.order_no} 未维护工艺路线，无法排产")
            continue

        cursor = max(anchor, order.planned_start or anchor)
        step_plans, total_hours = [], 0.0
        for step in steps:
            hours = round(float(step.work_hours or 0) * remain_qty, 2)
            if hours <= 0:
                hours = round(0.2 * remain_qty, 2)
                warnings.append(f"{order.order_no} / {step.name} 未填标准工时，按 0.2 小时/件估算")
            eq = _match_equipment(equipments, step.name)
            if eq:
                # 设备日产能填 0 或负数会让工时折算陷入死循环，兜底最小 0.5 小时
                eff_hpd = min(hours_per_day, max(0.5, float(eq.capacity_per_day or hours_per_day)))
                start = max(_shift_to_work(cursor, eff_hpd), busy_until.get(eq.id, anchor))
                finish = _add_hours(start, hours, eff_hpd)
                busy_until[eq.id] = finish
                equip_hours[eq.id] = equip_hours.get(eq.id, 0) + hours
                equipment_name, eq_id = eq.name, eq.id
            else:
                warnings.append(f"{order.order_no} / {step.name} 没有可用设备，暂按通用工位估算")
                start = max(_shift_to_work(cursor, hours_per_day), virtual_until)
                finish = _add_hours(start, hours, hours_per_day)
                virtual_until = finish
                equipment_name, eq_id = "通用工位（待配设备）", None
            cursor = finish
            total_hours += hours
            step_plans.append({
                "seq": step.seq, "name": step.name, "equipment_id": eq_id,
                "equipment": equipment_name, "hours": hours,
                "start": _iso(start), "end": _iso(finish),
            })

        delay_hours = 0.0
        if order.planned_end and cursor > order.planned_end:
            delay_hours = round((cursor - order.planned_end).total_seconds() / 3600, 2)
            warnings.append(f"{order.order_no} 预计比原计划晚 {delay_hours:g} 小时完工")
        plans.append({
            "work_order_id": order.id,
            "order_no": order.order_no,
            "product_name": product.name if product else f"#{order.product_id}",
            "quantity": float(order.quantity or 0),
            "remain_qty": round(remain_qty, 2),
            "total_hours": round(total_hours, 2),
            "planned_start": _iso(max(anchor, order.planned_start or anchor)),
            "planned_end": _iso(cursor),
            "delayed": delay_hours > 0,
            "delay_hours": delay_hours,
            "steps": step_plans,
        })

    load = []
    for eq in equipments:
        load.append({
            "equipment_id": eq.id, "code": eq.code, "name": eq.name,
            "hours": round(equip_hours.get(eq.id, 0), 2),
            "busy_until": _iso(busy_until.get(eq.id, anchor)),
            "capacity_per_day": float(eq.capacity_per_day or hours_per_day),
        })
    load.sort(key=lambda r: -r["hours"])
    delayed_count = sum(1 for p in plans if p["delayed"])
    return {
        "start_date": anchor.date().isoformat(),
        "hours_per_day": hours_per_day,
        "plans": plans,
        "equipment_load": load,
        "warnings": warnings,
        "message": f"已排产 {len(plans)} 张工单" + (f"，其中 {delayed_count} 张有延期风险" if delayed_count else "") + "。",
    }


@router.post("/apply")
def apply_plan(payload: ScheduleApplyIn, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    """把排产结果写入工单计划时间（管理员和生产角色可操作）。"""
    if actor.role not in ("管理员", "生产"):
        raise HTTPException(status_code=403, detail="仅管理员或生产角色可写入排产计划")
    updated = 0
    for item in payload.plans:
        order_id = int(item.get("work_order_id") or 0)
        order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
        if not order:
            raise HTTPException(status_code=404, detail=f"工单 {order_id} 不存在")
        if item.get("planned_start"):
            order.planned_start = _parse(item["planned_start"])
        if item.get("planned_end"):
            order.planned_end = _parse(item["planned_end"])
        updated += 1
    db.commit()
    return {"updated": updated, "message": f"已把 {updated} 张工单的计划时间写入工单档案"}
