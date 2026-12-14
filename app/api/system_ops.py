"""系统运维与单据打印接口：局域网地址探测、数据库自动/手动热备份、送货单与生产单打印数据。"""
import os
import socket
import sqlite3
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.api.auth import current_user
from app.db.base import BACKUP_DIR, DATA_FILE, get_db
from app.models import (
    BomItem, Customer, Delivery, FactoryProfile, Product, Routing, RoutingStep,
    SalesOrder, SalesOrderItem, SystemConfig, User, WorkOrder, WorkOrderStepRate,
)
from app.timeutil import now

router = APIRouter(prefix="/api/v1", tags=["系统运维与打印"])

_LAST_AUTO_BACKUP_DATE: str | None = None


def _atomic_sqlite_backup(src_path: Path, dst_path: Path):
    """使用 SQLite 原生在线热备份 API，即使有人正在录单也不会备份出损坏文件。"""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_path), timeout=15)
    dst_conn = sqlite3.connect(str(dst_path), timeout=15)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def ensure_daily_backup(keep_days: int = 30) -> Path | None:
    """每日自动备份 erp.db 到 backups/ 目录，按日期命名并保留最近 30 天。"""
    global _LAST_AUTO_BACKUP_DATE
    today_str = date.today().isoformat()
    if _LAST_AUTO_BACKUP_DATE == today_str:
        target = BACKUP_DIR / f"erp_{today_str}.db"
        if target.is_file():
            return target

    if not DATA_FILE.is_file() or DATA_FILE.stat().st_size == 0:
        return None

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / f"erp_{today_str}.db"
    if not target.is_file():
        _atomic_sqlite_backup(DATA_FILE, target)

    # 清理超过 keep_days 天的自动按日备份（仅清理 erp_YYYY-MM-DD.db 命名的自动备份）
    auto_files = sorted(
        [f for f in BACKUP_DIR.glob("erp_????-??-??.db") if f.is_file()],
        key=lambda f: f.name,
        reverse=True,
    )
    for stale in auto_files[keep_days:]:
        try:
            stale.unlink()
        except OSError:
            pass

    _LAST_AUTO_BACKUP_DATE = today_str
    return target


def _detect_lan_ips() -> list[str]:
    ips: list[str] = []
    # 1) 通过路由探测优先拿到当前正在上网/连路由器的主网卡 IP（不实际发包）
    for probe in ("192.168.1.1", "10.0.0.1", "223.5.5.5"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.2)
            s.connect((probe, 80))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
        except OSError:
            pass
    # 2) 枚举主机所有网卡 IPv4
    try:
        _, _, host_ips = socket.gethostbyname_ex(socket.gethostname())
        for ip in host_ips:
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def _list_backup_files() -> list[dict]:
    if not BACKUP_DIR.is_dir():
        return []
    files = sorted(
        [f for f in BACKUP_DIR.glob("*.db") if f.is_file()],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    return [
        {
            "filename": f.name,
            "size_kb": round(f.stat().st_size / 1024, 1),
            "modified_at": now().fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }
        for f in files[:30]
    ]


@router.get("/system/lan-info")
def get_lan_info(_: User = Depends(current_user)):
    """返回本机局域网访问地址与自动备份状态，供「系统设置」展示。"""
    ensure_daily_backup()
    ips = _detect_lan_ips()
    is_packaged = bool(os.environ.get("ERP_WEB_DIR"))
    ui_port = 8010 if is_packaged else 5187
    urls = [f"http://{ip}:{ui_port}" for ip in ips]
    return {
        "ips": ips,
        "ui_port": ui_port,
        "api_port": 8010,
        "is_packaged": is_packaged,
        "urls": urls,
        "backup_dir": str(BACKUP_DIR),
        "backups": _list_backup_files(),
    }


@router.post("/system/backups/create")
def create_manual_backup(actor: User = Depends(current_user)):
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可执行备份")
    if not DATA_FILE.is_file():
        raise HTTPException(status_code=404, detail="未找到数据库文件")
    stamp = now().strftime("%Y-%m-%d_%H%M%S")
    dst = BACKUP_DIR / f"erp_手动备份_{stamp}.db"
    _atomic_sqlite_backup(DATA_FILE, dst)
    return {
        "message": f"已备份至 backups/{dst.name}",
        "filename": dst.name,
        "backups": _list_backup_files(),
    }


@router.get("/system/backups/download")
def download_backup(actor: User = Depends(current_user)):
    """立即生成最新一致性热备份并下载到浏览器（方便拷入 U 盘）。"""
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可下载账本备份")
    if not DATA_FILE.is_file():
        raise HTTPException(status_code=404, detail="未找到数据库文件")
    ensure_daily_backup()
    stamp = now().strftime("%Y-%m-%d_%H%M%S")
    dst = BACKUP_DIR / f"erp_手动备份_{stamp}.db"
    _atomic_sqlite_backup(DATA_FILE, dst)
    download_name = f"远擎ERP账本备份_{stamp}.db"
    return FileResponse(
        path=str(dst),
        media_type="application/octet-stream",
        filename=download_name,
    )


def _company_title(db: Session) -> str:
    cfg = db.query(SystemConfig).filter(SystemConfig.key == "company_name").first()
    if cfg and (cfg.value or "").strip():
        return cfg.value.strip()
    prof = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    if prof and (prof.factory_name or "").strip() and prof.factory_name != "示例工厂":
        return prof.factory_name.strip()
    return "远擎制造"


@router.get("/print/delivery-note")
def print_delivery_note(
    sales_order_id: int | None = None,
    delivery_id: int | None = None,
    db: Session = Depends(get_db),
):
    """获取送货单打印数据（可从销售订单或某次发货记录打印）。"""
    delivery = None
    if delivery_id is not None:
        delivery = db.query(Delivery).filter(Delivery.id == delivery_id).first()
        if not delivery:
            raise HTTPException(status_code=404, detail="发货记录不存在")
        sales_order_id = delivery.sales_order_id
    if not sales_order_id:
        raise HTTPException(status_code=400, detail="请指定销售订单或发货单")

    order = db.query(SalesOrder).filter(SalesOrder.id == sales_order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="销售订单不存在")
    customer = db.query(Customer).filter(Customer.id == order.customer_id).first()
    raw_items = db.query(SalesOrderItem).filter(SalesOrderItem.order_id == order.id).all()

    items = []
    total_qty = 0.0
    calc_amount = 0.0
    for idx, it in enumerate(raw_items, start=1):
        prod = db.query(Product).filter(Product.id == it.product_id).first()
        qty = float(it.quantity or 0)
        price = float(it.unit_price or 0)
        sub = round(qty * price, 2)
        total_qty += qty
        calc_amount += sub
        items.append({
            "seq": idx,
            "sku": prod.sku if prod else "",
            "product_name": prod.name if prod else f"商品#{it.product_id}",
            "unit": (prod.unit if prod and prod.unit else "件"),
            "quantity": round(qty, 4),
            "unit_price": round(price, 2),
            "subtotal": sub,
        })

    doc_date = (
        delivery.delivery_date.strftime("%Y-%m-%d")
        if delivery and delivery.delivery_date
        else (order.order_date.strftime("%Y-%m-%d") if order.order_date else now().strftime("%Y-%m-%d"))
    )
    final_amount = round(calc_amount if raw_items else float(order.amount or 0), 2)
    return {
        "company_name": _company_title(db),
        "doc_no": delivery.delivery_no if delivery else order.order_no,
        "order_no": order.order_no,
        "delivery_no": delivery.delivery_no if delivery else "",
        "date": doc_date,
        "customer_name": customer.name if customer else f"客户#{order.customer_id}",
        "customer_contact": (customer.contact or "") if customer else "",
        "customer_phone": (customer.phone or "") if customer else "",
        "customer_address": (customer.address or "") if customer else "",
        "carrier": (delivery.carrier or "") if delivery else "",
        "tracking_no": (delivery.tracking_no or "") if delivery else "",
        "ship_quantity": round(float(delivery.quantity or 0), 4) if delivery else round(total_qty, 4),
        "items": items,
        "total_quantity": round(total_qty, 4),
        "total_amount": final_amount,
        "note": (delivery.note if delivery and delivery.note else order.note) or "",
    }


@router.get("/print/work-order/{order_id}")
def print_work_order(order_id: int, db: Session = Depends(get_db)):
    """获取生产工单打印数据（供下发车间班组长）。"""
    wo = db.query(WorkOrder).filter(WorkOrder.id == order_id).first()
    if not wo:
        raise HTTPException(status_code=404, detail="生产工单不存在")
    prod = db.query(Product).filter(Product.id == wo.product_id).first()
    so = db.query(SalesOrder).filter(SalesOrder.id == wo.sales_order_id).first() if wo.sales_order_id else None
    cust = db.query(Customer).filter(Customer.id == so.customer_id).first() if so else None

    # 优先读取本工单专属工序工价快照，若无则回退产品启用工艺路线
    wo_steps = db.query(WorkOrderStepRate).filter(
        WorkOrderStepRate.work_order_id == wo.id
    ).order_by(WorkOrderStepRate.seq, WorkOrderStepRate.id).all()
    if wo_steps:
        steps = [
            {"seq": s.seq, "name": s.process_name, "work_hours": round(float(s.work_hours or 0), 2), "piece_rate": round(float(s.piece_rate or 0), 4)}
            for s in wo_steps
        ]
    else:
        rt = db.query(Routing).filter(
            Routing.product_id == wo.product_id, Routing.status == "启用"
        ).order_by(Routing.id.desc()).first()
        r_steps = db.query(RoutingStep).filter(
            RoutingStep.routing_id == rt.id
        ).order_by(RoutingStep.seq, RoutingStep.id).all() if rt else []
        steps = [
            {"seq": s.seq, "name": s.name, "work_hours": round(float(s.work_hours or 0), 2), "piece_rate": round(float(s.piece_rate or 0), 4)}
            for s in r_steps
        ]

    boms = db.query(BomItem).filter(
        BomItem.parent_product_id == wo.product_id, BomItem.status == "启用"
    ).order_by(BomItem.id).all()
    materials = []
    plan_qty = float(wo.quantity or 0)
    for b in boms:
        mp = db.query(Product).filter(Product.id == b.child_product_id).first()
        need = round(plan_qty * float(b.quantity or 0) * (1 + float(b.loss_rate or 0) / 100), 4)
        materials.append({
            "sku": mp.sku if mp else "",
            "name": mp.name if mp else f"物料#{b.child_product_id}",
            "unit": (mp.unit if mp and mp.unit else "件"),
            "unit_qty": float(b.quantity or 0),
            "loss_rate": float(b.loss_rate or 0),
            "need_qty": need,
        })

    return {
        "company_name": _company_title(db),
        "order_no": wo.order_no,
        "status": wo.status or "草稿",
        "created_date": wo.created_at.strftime("%Y-%m-%d") if wo.created_at else now().strftime("%Y-%m-%d"),
        "product_name": prod.name if prod else f"产品#{wo.product_id}",
        "sku": prod.sku if prod else "",
        "unit": (prod.unit if prod and prod.unit else "件"),
        "quantity": round(plan_qty, 4),
        "sales_order_no": so.order_no if so else "",
        "customer_name": cust.name if cust else "",
        "planned_start": wo.planned_start.strftime("%Y-%m-%d") if wo.planned_start else "",
        "planned_end": wo.planned_end.strftime("%Y-%m-%d") if wo.planned_end else "",
        "steps": steps,
        "materials": materials,
        "note": wo.note or "",
    }
