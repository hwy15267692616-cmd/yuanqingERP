"""计件工资与批量报工模块：
1. 工单工序工价快照与单张工单临时改价（不影响标准工艺路线）；
2. 管理人员电脑端按「日期 + 工单 + 工序」多工人批量录数，新工人姓名自动入库；
3. 按月份/工人汇总计件工资、展开每日明细、一键导出工资表 Excel。
"""
from collections import defaultdict
from datetime import datetime
from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.auth import current_user
from app.db.base import get_db
from app.models import (
    Product, Routing, RoutingStep, User, Worker, WorkLog, WorkOrder, WorkOrderStepRate,
)
from app.timeutil import now

router = APIRouter(prefix="/api/v1", tags=["计件工资与批量报工"])


def _standard_steps(db: Session, product_id: int | None) -> list[RoutingStep]:
    if not product_id:
        return []
    rt = db.query(Routing).filter(
        Routing.product_id == product_id, Routing.status == "启用"
    ).order_by(Routing.id.desc()).first()
    if not rt:
        return []
    return db.query(RoutingStep).filter(
        RoutingStep.routing_id == rt.id
    ).order_by(RoutingStep.seq, RoutingStep.id).all()


def ensure_work_order_step_rates(db: Session, order: WorkOrder) -> list[WorkOrderStepRate]:
    """确保工单拥有独立的工序单价表：首次下达或首次读取时从产品标准工艺复制一份。"""
    db.flush()
    existing = db.query(WorkOrderStepRate).filter(
        WorkOrderStepRate.work_order_id == order.id
    ).order_by(WorkOrderStepRate.seq, WorkOrderStepRate.id).all()
    if existing:
        return existing
    std = _standard_steps(db, order.product_id)
    created = []
    for s in std:
        row = WorkOrderStepRate(
            work_order_id=order.id,
            seq=int(s.seq or 1),
            process_name=s.name,
            work_hours=float(s.work_hours or 0.0),
            piece_rate=float(s.piece_rate or 0.0),
        )
        db.add(row)
        created.append(row)
    if created:
        db.flush()
    return created


def resolve_step_piece_rate(db: Session, order: WorkOrder | None, process_name: str) -> float:
    """查询某工单某道工序生效的单件工价（工单临时价优先，标准工艺兜底）。"""
    if not order:
        return 0.0
    pname = (process_name or "").strip()
    rates = ensure_work_order_step_rates(db, order)
    for r in rates:
        if (r.process_name or "").strip() == pname:
            return float(r.piece_rate or 0.0)
    for s in _standard_steps(db, order.product_id):
        if (s.name or "").strip() == pname:
            return float(s.piece_rate or 0.0)
    return 0.0


def ensure_worker_saved(db: Session, worker_name: str | None):
    """录入新工人名字时自动沉淀到工人花名册，后续可直接下拉选择。"""
    name = (worker_name or "").strip()
    if not name:
        return
    if not db.query(Worker).filter(Worker.name == name).first():
        db.add(Worker(name=name, status="在职"))
        db.flush()


def compute_log_piece_amount(db: Session, log: WorkLog, order: WorkOrder | None = None) -> float:
    """计算单条报工记录的计件工资金额（历史数据若未填 piece_amount 则按工单/标准工价兜底）。"""
    good_qty = max(0.0, float(log.quantity or 0.0) - float(log.defect_quantity or 0.0))
    if log.piece_amount is not None and float(log.piece_amount or 0.0) > 0:
        return round(float(log.piece_amount), 2)
    rate = float(log.piece_rate or 0.0)
    if rate <= 0 and order is not None:
        rate = resolve_step_piece_rate(db, order, log.process or "")
    return round(good_qty * rate, 2)


# ---------------- 1. 工单工序工价查看与临时改价 ----------------

class StepRateItemIn(BaseModel):
    seq: int = 1
    process_name: str
    work_hours: float = 0.0
    piece_rate: float = 0.0


class StepRateListIn(BaseModel):
    steps: list[StepRateItemIn]


@router.get("/work-orders/{order_id}/step-rates")
def get_work_order_step_rates(order_id: int, db: Session = Depends(get_db)):
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="工单不存在")
    wo_rates = ensure_work_order_step_rates(db, order)
    db.commit()

    std_map = {(s.name or "").strip(): float(s.piece_rate or 0.0) for s in _standard_steps(db, order.product_id)}
    out = []
    for r in wo_rates:
        std_p = std_map.get((r.process_name or "").strip(), 0.0)
        cur_p = float(r.piece_rate or 0.0)
        out.append({
            "id": r.id,
            "seq": r.seq,
            "process_name": r.process_name,
            "work_hours": round(float(r.work_hours or 0.0), 4),
            "piece_rate": round(cur_p, 4),
            "standard_piece_rate": round(std_p, 4),
            "is_custom": abs(cur_p - std_p) > 1e-5,
        })
    return {"work_order_id": order.id, "order_no": order.order_no, "steps": out}


@router.put("/work-orders/{order_id}/step-rates")
def update_work_order_step_rates(
    order_id: int,
    payload: StepRateListIn,
    db: Session = Depends(get_db),
    actor: User = Depends(current_user),
):
    """管理员在本张工单临时修改工序单价（只影响本工单，不修改产品标准工艺表）。"""
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可临时修改工单工序工价")
    order = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="工单不存在")
    for s in payload.steps:
        if float(s.piece_rate or 0) < 0 or float(s.work_hours or 0) < 0:
            raise HTTPException(status_code=400, detail="单件工价和工时不能为负数")

    db.query(WorkOrderStepRate).filter(WorkOrderStepRate.work_order_id == order.id).delete()
    db.flush()
    rate_by_proc = {}
    for i, s in enumerate(payload.steps):
        pname = (s.process_name or "").strip()
        if not pname:
            continue
        pr = float(s.piece_rate or 0.0)
        rate_by_proc[pname] = pr
        db.add(WorkOrderStepRate(
            work_order_id=order.id,
            seq=int(s.seq or (i + 1)),
            process_name=pname,
            work_hours=float(s.work_hours or 0.0),
            piece_rate=pr,
        ))

    # 同步刷新本工单已有报工记录的工价与计件金额，确保先报工后调价也能即时算准
    for log in db.query(WorkLog).filter(WorkLog.work_order_id == order.id).all():
        p = (log.process or "").strip()
        if p in rate_by_proc:
            good_qty = max(0.0, float(log.quantity or 0.0) - float(log.defect_quantity or 0.0))
            log.piece_rate = rate_by_proc[p]
            log.piece_amount = round(good_qty * rate_by_proc[p], 2)

    db.commit()
    return get_work_order_step_rates(order_id, db)


# ---------------- 2. 工人花名册与电脑端批量报工 ----------------

@router.get("/piecework/workers")
def list_workers(db: Session = Depends(get_db)):
    names = {w.name.strip() for w in db.query(Worker).filter(Worker.status == "在职").all() if w.name and w.name.strip()}
    for l in db.query(WorkLog.worker).distinct().all():
        if l[0] and str(l[0]).strip():
            names.add(str(l[0]).strip())
    return sorted(names)


class BatchLogRowIn(BaseModel):
    worker: str
    good_quantity: float
    defect_quantity: float = 0.0
    hours: float = 0.0
    note: str | None = None


class BatchLogIn(BaseModel):
    logged_date: str | None = None  # YYYY-MM-DD
    work_order_id: int
    process: str
    piece_rate: float | None = None
    rows: list[BatchLogRowIn]


@router.post("/piecework/batch-log", status_code=201)
def batch_create_work_logs(payload: BatchLogIn, db: Session = Depends(get_db)):
    """管理人员批量录入计件产量：一次选好日期+工单+工序，多行工人一次保存。"""
    order = db.query(WorkOrder).filter(WorkOrder.id == payload.work_order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="生产工单不存在")
    if order.status == "取消":
        raise HTTPException(status_code=400, detail="已取消的工单不能录入报工")
    process = (payload.process or "").strip()
    if not process:
        raise HTTPException(status_code=400, detail="请选择或填写工序")
    if not payload.rows:
        raise HTTPException(status_code=400, detail="请至少填写一行工人产量")

    if payload.logged_date:
        try:
            dt_base = datetime.fromisoformat(payload.logged_date.strip()[:10])
            cur = now()
            logged_time = dt_base.replace(hour=cur.hour, minute=cur.minute, second=cur.second)
        except ValueError:
            raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    else:
        logged_time = now()

    # 单件工价：若前端传入非负值则用前端确认值，否则自动读取本工单该工序工价
    unit_rate = (
        float(payload.piece_rate)
        if payload.piece_rate is not None and float(payload.piece_rate) >= 0
        else resolve_step_piece_rate(db, order, process)
    )
    if unit_rate < 0:
        raise HTTPException(status_code=400, detail="单件工价不能为负数")

    created_rows = []
    total_good = 0.0
    total_wage = 0.0
    for idx, r in enumerate(payload.rows, start=1):
        worker_name = (r.worker or "").strip()
        if not worker_name:
            raise HTTPException(status_code=400, detail=f"第 {idx} 行缺少工人姓名")
        good = float(r.good_quantity or 0.0)
        defect = float(r.defect_quantity or 0.0)
        hrs = float(r.hours or 0.0)
        if good < 0 or defect < 0 or hrs < 0:
            raise HTTPException(status_code=400, detail=f"第 {idx} 行数量或工时不能为负数")
        if good <= 0 and defect <= 0:
            raise HTTPException(status_code=400, detail=f"第 {idx} 行合格数量与不良数量不能同时为 0")

        ensure_worker_saved(db, worker_name)
        wage = round(good * unit_rate, 2)
        log = WorkLog(
            work_order_id=order.id,
            process=process,
            worker=worker_name,
            quantity=round(good + defect, 4),
            defect_quantity=round(defect, 4),
            hours=round(hrs, 4),
            piece_rate=round(unit_rate, 4),
            piece_amount=wage,
            logged_at=logged_time,
            note=r.note,
        )
        db.add(log)
        created_rows.append(log)
        total_good += good
        total_wage += wage

    from app.api.work_order_stock import sync_order_progress_and_stock
    stock_res = sync_order_progress_and_stock(db, order, note=f"批量报工 {process} 自动入库")
    db.commit()
    return {
        "message": f"已保存 {len(created_rows)} 条报工记录：合格合计 {total_good:g} 件，计件工资合计 ¥{round(total_wage, 2):,.2f}",
        "created_count": len(created_rows),
        "total_good_quantity": round(total_good, 4),
        "total_piece_amount": round(total_wage, 2),
        "work_order_status": order.status,
        "stock_in": stock_res,
    }


# ---------------- 3. 计件工资月度汇总与 Excel 导出 ----------------

def _build_piecework_summary(db: Session, month: str | None, worker_kw: str | None) -> dict:
    target_month = (month or "").strip() or now().strftime("%Y-%m")
    kw = (worker_kw or "").strip()

    orders = {o.id: o for o in db.query(WorkOrder).all()}
    products = {p.id: p for p in db.query(Product).all()}

    all_logs = db.query(WorkLog).order_by(WorkLog.logged_at.desc(), WorkLog.id.desc()).all()
    by_worker: dict[str, dict] = defaultdict(lambda: {
        "worker": "",
        "log_count": 0,
        "good_quantity": 0.0,
        "defect_quantity": 0.0,
        "total_wage": 0.0,
        "details": [],
    })

    for l in all_logs:
        dt = l.logged_at or l.created_at
        m_key = dt.strftime("%Y-%m") if dt else ""
        if m_key != target_month:
            continue
        wname = (l.worker or "").strip() or "未署名工人"
        if kw and kw not in wname:
            continue
        wo = orders.get(l.work_order_id)
        prod = products.get(wo.product_id) if wo else None
        good_qty = round(max(0.0, float(l.quantity or 0.0) - float(l.defect_quantity or 0.0)), 4)
        defect_qty = round(float(l.defect_quantity or 0.0), 4)
        rate = float(l.piece_rate or 0.0)
        if rate <= 0 and wo is not None:
            rate = resolve_step_piece_rate(db, wo, l.process or "")
        wage = compute_log_piece_amount(db, l, wo)

        bucket = by_worker[wname]
        bucket["worker"] = wname
        bucket["log_count"] += 1
        bucket["good_quantity"] = round(bucket["good_quantity"] + good_qty, 4)
        bucket["defect_quantity"] = round(bucket["defect_quantity"] + defect_qty, 4)
        bucket["total_wage"] = round(bucket["total_wage"] + wage, 2)
        bucket["details"].append({
            "log_id": l.id,
            "date": dt.strftime("%Y-%m-%d") if dt else "",
            "order_no": wo.order_no if wo else f"#{l.work_order_id}",
            "product_name": prod.name if prod else "",
            "sku": prod.sku if prod else "",
            "unit": (prod.unit if prod and prod.unit else "件"),
            "process": l.process or "",
            "good_quantity": good_qty,
            "defect_quantity": defect_qty,
            "piece_rate": round(rate, 4),
            "piece_amount": wage,
            "note": l.note or "",
        })

    workers_list = sorted(by_worker.values(), key=lambda x: (-x["total_wage"], x["worker"]))
    return {
        "month": target_month,
        "worker_count": len(workers_list),
        "total_good_quantity": round(sum(w["good_quantity"] for w in workers_list), 4),
        "total_defect_quantity": round(sum(w["defect_quantity"] for w in workers_list), 4),
        "total_wage": round(sum(w["total_wage"] for w in workers_list), 2),
        "workers": workers_list,
    }


@router.get("/piecework/summary")
def piecework_summary(
    month: str | None = None,
    worker: str | None = None,
    db: Session = Depends(get_db),
):
    return _build_piecework_summary(db, month, worker)


@router.get("/piecework/export")
def export_piecework_excel(
    month: str | None = None,
    worker: str | None = None,
    db: Session = Depends(get_db),
):
    """导出计件工资表 Excel（含「工资汇总表」和「每日计件明细」两个工作表）。"""
    data = _build_piecework_summary(db, month, worker)
    wb = Workbook()

    # Sheet 1: 计件工资汇总
    ws1 = wb.active
    ws1.title = "计件工资汇总"
    head_fill = PatternFill("solid", fgColor="1E3A5F")
    head_font = Font(color="FFFFFF", bold=True)

    headers1 = ["序号", "月份", "工人姓名", "报工笔数", "当月合格总件数", "当月不良件数", "当月计件总工资（元）"]
    ws1.append(headers1)
    for cell in ws1[1]:
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center")

    for idx, w in enumerate(data["workers"], start=1):
        ws1.append([
            idx,
            data["month"],
            w["worker"],
            w["log_count"],
            w["good_quantity"],
            w["defect_quantity"],
            w["total_wage"],
        ])
    ws1.append([
        "合计",
        data["month"],
        f"共 {data['worker_count']} 人",
        sum(w["log_count"] for w in data["workers"]),
        data["total_good_quantity"],
        data["total_defect_quantity"],
        data["total_wage"],
    ])
    for cell in ws1[ws1.max_row]:
        cell.font = Font(bold=True)
    for col in ws1.columns:
        ws1.column_dimensions[col[0].column_letter].width = 18

    # Sheet 2: 每日计件明细
    ws2 = wb.create_sheet(title="每日计件明细")
    headers2 = ["日期", "工人姓名", "工单号", "产品款式", "工序", "合格件数", "不良件数", "单件工价（元）", "计件金额（元）", "备注"]
    ws2.append(headers2)
    for cell in ws2[1]:
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center")

    for w in data["workers"]:
        for d in w["details"]:
            ws2.append([
                d["date"],
                w["worker"],
                d["order_no"],
                d["product_name"],
                d["process"],
                d["good_quantity"],
                d["defect_quantity"],
                d["piece_rate"],
                d["piece_amount"],
                d["note"],
            ])
    for col in ws2.columns:
        ws2.column_dimensions[col[0].column_letter].width = 16

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    from urllib.parse import quote
    fname = quote(f"计件工资表_{data['month']}.xlsx")
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )
