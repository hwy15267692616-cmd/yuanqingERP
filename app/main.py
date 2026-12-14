"""ERP 系统后端入口。"""
from datetime import date as _date, datetime as _datetime
from fastapi import FastAPI, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.base import Base, engine, get_db, SessionLocal, ensure_schema_upgrades
from app.models import (
    Customer, FollowUp, Product, Inventory, SalesOrder, PurchaseOrder, Payment,
    BomItem, WorkOrder, WorkLog, QualityCheck, Outsource, CostRecord,
    Supplier, PurchaseOrderItem, InventoryTxn, Receivable, Payable, Routing, RoutingStep,
    Equipment, Mold, Delivery,
)
from app.schemas import (
    CustomerIn, FollowUpIn, ProductIn, InventoryIn, SalesOrderIn, PurchaseOrderIn, PaymentIn,
    BomItemIn, WorkOrderIn, WorkLogIn, QualityCheckIn, OutsourceIn, CostRecordIn,
    SupplierIn, InventoryTxnIn, ReceivableIn, PayableIn, RoutingIn,
    EquipmentIn, MoldIn, DeliveryIn,
)
from app.api.crud import make_router
from app.api.payments import router as payments_router
from app.api.manufacturing import router as manufacturing_router
from app.api.work_order_stock import router as work_order_stock_router
from app.api.sales import router as sales_router
from app.api.purchasing import router as purchasing_router
from app.api.finance import router as finance_router
from app.api.reports import router as reports_router
from app.api.routing import router as routing_router
from app.api.inventory_moves import router as inventory_moves_router
from app.api.auth import (
    router as auth_router, hash_password, current_user, ROLE_PERMISSIONS, parse_token,
    required_module_for_api, role_can_access,
)
from app.api.excel import router as excel_router
from app.api.integration import router as integration_router
from app.api.settings import router as settings_router, ensure_defaults
from app.api.mobile_report import router as mobile_report_router
from app.api.factory import router as factory_router, ensure_factory_defaults
from app.api.scheduling import router as scheduling_router
from app.api.mobile_ops import router as mobile_ops_router
from app.api.customer_board import router as customer_board_router
from app.api.followups import router as followups_router
from app.api.delivery_collection import router as delivery_collection_router
from app.api.system_ops import router as system_ops_router, ensure_daily_backup
from app.api.piecework import router as piecework_router
from app.models import User

Base.metadata.create_all(bind=engine)
ensure_schema_upgrades()

app = FastAPI(title="远擎 ERP 系统", version="1.2.0")


def ensure_admin():
    """首次启动预置管理员账号和默认配置。"""
    db = SessionLocal()
    try:
        is_empty = db.query(User).count() == 0
        if not db.query(User).filter(User.username == "admin").first():
            db.add(User(username="admin", password_hash=hash_password("admin123"),
                        name="管理员", role="管理员", status="启用"))
        if is_empty and not db.query(User).filter(User.username == "sales01").first():
            db.add(User(username="sales01", password_hash=hash_password("sales123"),
                        name="销售员", role="销售", status="启用"))
        db.commit()
        ensure_defaults(db)
        ensure_factory_defaults(db)
    finally:
        db.close()


ensure_admin()
ensure_daily_backup()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 认证（登录/me/users 自身已处理权限）
app.include_router(auth_router, prefix="/api/v1")


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """业务接口必须登录；公开接口放行。"""
    path = request.url.path
    # 预检请求不携带凭证，直接放行，否则独立页面的跨域请求会被 401 拦下
    if request.method == "OPTIONS":
        return await call_next(request)
    public = (path.startswith("/api/v1/auth/") or path == "/api/v1/health"
              or path in ("/docs", "/openapi.json", "/redoc") or not path.startswith("/api/"))
    if public:
        return await call_next(request)
    auth = request.headers.get("Authorization", "")
    payload = parse_token(auth[7:]) if auth.startswith("Bearer ") else None
    if not payload:
        return JSONResponse(status_code=401, content={"detail": "未登录或会话已过期"})
    # 会话有效性以数据库为准：停用账号或改过角色后，旧 token 立即失效，
    # 不能继续用 token 里签发的 7 天角色快照
    _db = SessionLocal()
    try:
        actor = _db.query(User).filter(User.id == payload.get("uid")).first()
        role = actor.role if actor and actor.status == "启用" else None
    finally:
        _db.close()
    if not role:
        return JSONResponse(status_code=401, content={"detail": "账号已停用或不存在，请重新登录"})
    # 真正的角色校验：把 API 路径映射到前端权限模块，再按角色判断。
    # 映射不到或角色无权，一律 403。管理员在 role_can_access 内直接放行。
    if path == "/api/v1/dashboard":
        return await call_next(request)  # 工作台对所有登录角色开放
    # 工厂叫法属于显示配置，登录后前端会读取；只放行 GET，写入仍按 /factory 权限拦截
    if path == "/api/v1/factory/profile" and request.method == "GET":
        return await call_next(request)
    # 跨天自动备份检测（轻量对比内存日期，一天最多执行一次在线热备份）
    ensure_daily_backup()
    # 关联下拉只读放行：销售在「委外加工」需选工单号，生产在「生产工单」需选销售单号
    if request.method == "GET":
        if path == "/api/v1/work-orders" and role_can_access(role, "/outsources"):
            return await call_next(request)
        if path == "/api/v1/sales-orders" and role_can_access(role, "/work-orders"):
            return await call_next(request)
        if path == "/api/v1/print/delivery-note" and (role_can_access(role, "/sales-orders") or role_can_access(role, "/deliveries")):
            return await call_next(request)
        if path == "/api/v1/piecework/workers" and (role_can_access(role, "/work-logs") or role_can_access(role, "/piecework")):
            return await call_next(request)
    module = required_module_for_api(path)
    if not role_can_access(role, module):
        return JSONResponse(status_code=403, content={"detail": "当前角色无权访问该模块"})
    return await call_next(request)


# 通用进销存
app.include_router(make_router(Customer, CustomerIn, "customers", "客户"))
app.include_router(make_router(FollowUp, FollowUpIn, "follow-ups", "客户跟进"))
app.include_router(followups_router)
app.include_router(make_router(Product, ProductIn, "products", "商品"))
app.include_router(make_router(Inventory, InventoryIn, "inventory", "库存"))
app.include_router(make_router(SalesOrder, SalesOrderIn, "sales-orders", "销售订单"))
app.include_router(make_router(PurchaseOrder, PurchaseOrderIn, "purchase-orders", "采购单"))
app.include_router(payments_router)

# 制造模块
app.include_router(make_router(BomItem, BomItemIn, "bom-items", "BOM"))
app.include_router(make_router(WorkOrder, WorkOrderIn, "work-orders", "生产工单"))
app.include_router(make_router(WorkLog, WorkLogIn, "work-logs", "报工"))
app.include_router(make_router(QualityCheck, QualityCheckIn, "quality-checks", "质检"))
app.include_router(make_router(Outsource, OutsourceIn, "outsources", "委外"))
app.include_router(make_router(CostRecord, CostRecordIn, "cost-records", "成本"))
app.include_router(manufacturing_router)
app.include_router(work_order_stock_router)
app.include_router(sales_router)

# 业财一体
app.include_router(make_router(Supplier, SupplierIn, "suppliers", "供应商"))
app.include_router(make_router(InventoryTxn, InventoryTxnIn, "inventory-txns", "库存流水"))
app.include_router(make_router(Routing, RoutingIn, "routings", "工艺路线"))
app.include_router(make_router(Equipment, EquipmentIn, "equipment", "设备台账"))
app.include_router(make_router(Mold, MoldIn, "molds", "模具台账"))
app.include_router(purchasing_router)
app.include_router(finance_router)
app.include_router(reports_router)
app.include_router(routing_router)
app.include_router(inventory_moves_router)
app.include_router(mobile_report_router)
app.include_router(excel_router, prefix="/api/v1")
app.include_router(integration_router, prefix="/api/v1")
app.include_router(settings_router, prefix="/api/v1")
app.include_router(factory_router, prefix="/api/v1")
app.include_router(scheduling_router)
app.include_router(mobile_ops_router)
app.include_router(customer_board_router)
app.include_router(delivery_collection_router)
app.include_router(system_ops_router)
app.include_router(piecework_router)


@app.get("/api/v1/health")
def health():
    return {"status": "ok", "service": "erp", "version": "1.2.0"}


@app.get("/api/v1/dashboard")
def dashboard(db: Session = Depends(get_db)):
    """工作台概览数据。"""
    low_stock = db.query(func.count(Inventory.id)).filter(
        Inventory.quantity < Inventory.safety_stock
    ).scalar()
    active_orders = db.query(func.count(WorkOrder.id)).filter(
        WorkOrder.status.in_(["已下达", "生产中"])
    ).scalar()
    quality_alerts = db.query(func.count(QualityCheck.id)).filter(
        QualityCheck.result == "不合格"
    ).scalar()
    receivable_open = float(db.query(func.coalesce(func.sum(Receivable.amount), 0.0)).scalar()) - float(
        db.query(func.coalesce(func.sum(Receivable.received), 0.0)).scalar())
    payable_open = float(db.query(func.coalesce(func.sum(Payable.amount), 0.0)).scalar()) - float(
        db.query(func.coalesce(func.sum(Payable.paid), 0.0)).scalar())
    # 最近业务动态：汇总销售/采购/工单/质检的最新记录
    customer_names = {c.id: c.name for c in db.query(Customer).all()}
    activity = []
    for o in db.query(SalesOrder).order_by(SalesOrder.created_at.desc()).limit(3).all():
        t = o.created_at or o.order_date
        activity.append({
            "kind": "sale", "title": f"销售订单 {o.order_no} · {o.status or '已录入'}",
            "detail": f"{customer_names.get(o.customer_id, '客户')} · ¥{float(o.amount or 0):,.2f}",
            "time": t.strftime("%m-%d %H:%M") if t else "",
        })
    for o in db.query(PurchaseOrder).order_by(PurchaseOrder.created_at.desc()).limit(3).all():
        t = o.created_at or o.order_date
        activity.append({
            "kind": "purchase", "title": f"采购单 {o.order_no} · {o.status or '已录入'}",
            "detail": f"{o.supplier or '供应商'} · ¥{float(o.amount or 0):,.2f}",
            "time": t.strftime("%m-%d %H:%M") if t else "",
        })
    for o in db.query(WorkOrder).order_by(WorkOrder.created_at.desc()).limit(2).all():
        t = o.created_at
        activity.append({
            "kind": "work", "title": f"生产工单 {o.order_no} · {o.status or '已下达'}",
            "detail": f"数量 {float(o.quantity or 0):g}",
            "time": t.strftime("%m-%d %H:%M") if t else "",
        })
    for q in db.query(QualityCheck).filter(QualityCheck.result == "不合格").order_by(QualityCheck.created_at.desc()).limit(2).all():
        t = q.created_at
        activity.append({
            "kind": "alert", "title": "质量检验发现不合格",
            "detail": f"{q.kind or '质检'} · {q.defect or q.target or ''}",
            "time": t.strftime("%m-%d %H:%M") if t else "",
        })
    activity.sort(key=lambda a: a["time"], reverse=True)

    # 待办事项：按真实数据生成
    todos = []
    if quality_alerts:
        todos.append({"kind": "alert", "title": "处理质量异常", "detail": f"{quality_alerts} 项不合格待复检", "to": "/quality"})
    if receivable_open > 0:
        todos.append({"kind": "sale", "title": "跟催应收账款", "detail": f"¥{receivable_open:,.2f} 待收回", "to": "/collections"})
    # 逾期应收：到期日已过且还有未收
    overdue_ar = []
    for r in db.query(Receivable).all():
        if not r.due_date:
            continue
        due = r.due_date.date() if isinstance(r.due_date, _datetime) else r.due_date
        if due and due < _date.today() and (float(r.amount or 0) - float(r.received or 0)) > 0.01:
            overdue_ar.append(r)
    if overdue_ar:
        overdue_sum = sum(float(r.amount or 0) - float(r.received or 0) for r in overdue_ar)
        todos.append({"kind": "sale", "title": "逾期账款待催",
                      "detail": f"{len(overdue_ar)} 笔逾期 · ¥{overdue_sum:,.2f}", "to": "/collections"})
    # 已确认但未发货的销售订单
    to_ship = db.query(func.count(SalesOrder.id)).filter(SalesOrder.status == "已确认").scalar()
    if to_ship:
        todos.append({"kind": "sale", "title": "待发货订单",
                      "detail": f"{to_ship} 张已确认订单未登记发货", "to": "/deliveries"})
    if payable_open > 0:
        todos.append({"kind": "purchase", "title": "安排付款", "detail": f"¥{payable_open:,.2f} 待支付", "to": "/finance"})
    if low_stock:
        todos.append({"kind": "work", "title": "补充库存", "detail": f"{low_stock} 个商品低于安全库存", "to": "/inventory"})

    # 客户跟进到期提醒：逾期 + 今日到期
    today = _date.today()
    pending = db.query(FollowUp).filter(FollowUp.status == "待跟进", FollowUp.next_date.isnot(None)).all()
    due_names = []
    for f in pending:
        d = f.next_date.date() if isinstance(f.next_date, _datetime) else f.next_date
        if d and d <= today:
            c = db.query(Customer).filter(Customer.id == f.customer_id).first()
            due_names.append(c.name if c else f"客户#{f.customer_id}")
    if due_names:
        todos.insert(0, {"kind": "sale", "title": "客户跟进到期",
                         "detail": f"{len(due_names)} 家待跟进：{'、'.join(due_names[:3])}{'…' if len(due_names) > 3 else ''}",
                         "to": "/customer-followups"})

    # 近 6 个月真实月度统计（按当前真实年月动态回推 6 个月，不造假波形）
    from app.timeutil import now as _now
    from collections import defaultdict as _defaultdict
    _cur = _now()
    month_keys = []
    for _i in range(5, -1, -1):
        _y, _m = _cur.year, _cur.month - _i
        while _m <= 0:
            _m += 12
            _y -= 1
        month_keys.append((f"{_y:04d}-{_m:02d}", f"{_m}月"))

    sales_by_m = _defaultdict(float)
    for o in db.query(SalesOrder).all():
        if (o.status or "") in ("草稿", "取消"):
            continue
        dt = o.order_date or o.created_at
        if dt:
            sales_by_m[dt.strftime("%Y-%m")] += float(o.amount or 0)

    ar_open_by_m = _defaultdict(float)
    for r in db.query(Receivable).all():
        open_v = max(0.0, float(r.amount or 0) - float(r.received or 0))
        if open_v > 0.01 and r.created_at:
            ar_open_by_m[r.created_at.strftime("%Y-%m")] += open_v

    ap_open_by_m = _defaultdict(float)
    for p in db.query(Payable).all():
        open_v = max(0.0, float(p.amount or 0) - float(p.paid or 0))
        if open_v > 0.01 and p.created_at:
            ap_open_by_m[p.created_at.strftime("%Y-%m")] += open_v

    wo_by_m = _defaultdict(int)
    for w in db.query(WorkOrder).all():
        if (w.status or "") != "取消" and w.created_at:
            wo_by_m[w.created_at.strftime("%Y-%m")] += 1

    monthly_trend = [
        {
            "key": k,
            "month": label,
            "sales": round(sales_by_m.get(k, 0.0), 2),
            "receivable_open": round(ar_open_by_m.get(k, 0.0), 2),
            "payable_open": round(ap_open_by_m.get(k, 0.0), 2),
            "work_orders": wo_by_m.get(k, 0),
        }
        for k, label in month_keys
    ]

    return {
        "customers": db.query(func.count(Customer.id)).scalar(),
        "suppliers": db.query(func.count(Supplier.id)).scalar(),
        "products": db.query(func.count(Product.id)).scalar(),
        "sales_orders": db.query(func.count(SalesOrder.id)).scalar(),
        "purchase_orders": db.query(func.count(PurchaseOrder.id)).scalar(),
        "sales_amount": round(sum(float(o.amount or 0) for o in db.query(SalesOrder).all()
                                  if (o.status or "") not in ("草稿", "取消")), 2),
        "low_stock_items": low_stock or 0,
        "work_orders": db.query(func.count(WorkOrder.id)).scalar(),
        "active_work_orders": active_orders or 0,
        "bom_items": db.query(func.count(BomItem.id)).scalar(),
        "quality_alerts": quality_alerts or 0,
        "receivable_open": round(receivable_open, 2),
        "payable_open": round(payable_open, 2),
        "monthly_trend": monthly_trend,
        "recent_activity": activity[:6],
        "todos": todos[:4],
    }


# 一键安装包：后端自托管前端静态页面。必须注册在所有 /api 路由之后，
# 否则 /{full_path:path} 通配路由会抢先拦截 /api/v1/dashboard 返回 HTML。
import os as _os
from pathlib import Path as _Path
from fastapi import HTTPException as _HTTPException

_web_dir = _os.environ.get("ERP_WEB_DIR")
if _web_dir and _Path(_web_dir).is_dir():
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import FileResponse as _FileResponse

    _assets = _Path(_web_dir) / "assets"
    if _assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(_assets)), name="assets")

    @app.get("/favicon.svg", include_in_schema=False)
    def _favicon():
        f = _Path(_web_dir) / "favicon.svg"
        return _FileResponse(str(f)) if f.is_file() else _FileResponse(str(_Path(_web_dir) / "index.html"))

    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa(full_path: str):
        """SPA 回退：静态文件优先，其余返回 index.html 交给前端路由。"""
        if full_path == "api" or full_path.startswith("api/"):
            raise _HTTPException(status_code=404, detail="接口不存在")
        candidate = (_Path(_web_dir) / full_path).resolve()
        web_root = _Path(_web_dir).resolve()
        # 防目录穿越（is_relative_to 可拦截同前缀兄弟目录）
        if candidate.is_file() and candidate.is_relative_to(web_root):
            return _FileResponse(str(candidate))
        return _FileResponse(str(web_root / "index.html"))
