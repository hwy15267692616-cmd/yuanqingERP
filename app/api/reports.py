"""报表接口：销售/采购/生产/库存/财务多维统计，供报表中心消费。"""
from collections import defaultdict
from datetime import datetime
from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    SalesOrder, SalesOrderItem, PurchaseOrder, WorkOrder, WorkLog, CostRecord, Inventory,
    InventoryTxn, Product, Customer, Receivable, Payable, Payment,
)

router = APIRouter(prefix="/api/v1/reports", tags=["报表中心"])


@router.get("/sales")
def sales_report(db: Session = Depends(get_db)):
    """销售报表：按客户汇总金额与订单数，并列出最近订单。"""
    # 草稿单和已取消订单不计入营收、销量与排行
    orders = [o for o in db.query(SalesOrder).all()
              if (o.status or "") not in ("草稿", "取消")]
    by_customer = defaultdict(lambda: {"amount": 0.0, "orders": 0})
    for o in orders:
        cust = db.query(Customer).filter(Customer.id == o.customer_id).first()
        name = cust.name if cust else f"客户#{o.customer_id}"
        by_customer[name]["amount"] += float(o.amount or 0)
        by_customer[name]["orders"] += 1
    rows = [
        {"name": k, "amount": round(v["amount"], 2), "orders": v["orders"]}
        for k, v in sorted(by_customer.items(), key=lambda x: -x[1]["amount"])
    ]
    total = round(sum(float(o.amount or 0) for o in orders), 2)

    # 月度销售趋势（近 6 个月，按订单日期归属）
    month_amount = defaultdict(float)
    month_count = defaultdict(int)
    for o in orders:
        d = o.order_date or (o.created_at if hasattr(o, "created_at") else None)
        key = d.strftime("%Y-%m") if isinstance(d, datetime) else "未标日期"
        month_amount[key] += float(o.amount or 0)
        month_count[key] += 1
    from app.timeutil import now as _now
    now = _now()
    months = []
    for i in range(5, -1, -1):
        y, m = now.year, now.month - i
        while m <= 0:
            m += 12; y -= 1
        key = f"{y:04d}-{m:02d}"
        months.append({"month": f"{m}月", "amount": round(month_amount.get(key, 0.0), 2), "orders": month_count.get(key, 0)})
    # 未标日期的订单并入最后一个点，避免数据丢失
    if "未标日期" in month_amount:
        months[-1]["amount"] = round(months[-1]["amount"] + month_amount["未标日期"], 2)
        months[-1]["orders"] += month_count["未标日期"]

    # 商品销量排行（按明细数量，并扣减已发生的销售退货）
    from app.models import SalesReturn
    item_qty = defaultdict(float)
    item_amount = defaultdict(float)
    valid_ids = {o.id for o in orders}
    for it in db.query(SalesOrderItem).all():
        if it.order_id not in valid_ids:
            continue
        product = db.query(Product).filter(Product.id == it.product_id).first()
        name = product.name if product else f"商品#{it.product_id}"
        item_qty[name] += float(it.quantity or 0)
        item_amount[name] += float(it.quantity or 0) * float(it.unit_price or 0)
    for rt in db.query(SalesReturn).all():
        if rt.sales_order_id not in valid_ids:
            continue
        product = db.query(Product).filter(Product.id == rt.product_id).first()
        name = product.name if product else f"商品#{rt.product_id}"
        item_qty[name] = max(0.0, item_qty[name] - float(rt.quantity or 0))
        item_amount[name] = max(0.0, item_amount[name] - float(rt.amount or 0))
    by_product = [
        {"name": k, "quantity": round(v, 2), "amount": round(item_amount[k], 2)}
        for k, v in sorted(item_qty.items(), key=lambda x: -x[1])
    ]

    # 最近订单
    customer_names = {c.id: c.name for c in db.query(Customer).all()}
    recent = sorted(orders, key=lambda o: o.created_at or o.order_date or datetime.min, reverse=True)[:8]
    recent_orders = [
        {
            "order_no": o.order_no,
            "customer": customer_names.get(o.customer_id, f"客户#{o.customer_id}"),
            "amount": round(float(o.amount or 0), 2),
            "status": o.status or "",
            "date": (o.order_date or o.created_at).strftime("%m-%d") if (o.order_date or o.created_at) else "",
        }
        for o in recent
    ]
    # 已核销收款（用于平均客单价、成交客户等）
    settled_amount = round(float(db.query(func.coalesce(func.sum(Receivable.received), 0.0)).scalar()), 2)
    # 订单实际状态是「已确认/发货/完成」；兼容早期数据里可能的「已发货/已完成」
    confirmed_count = sum(1 for o in orders if (o.status or "") in ("已确认", "发货", "完成", "已发货", "已完成"))

    return {
        "total_amount": total,
        "order_count": len(orders),
        "confirmed_count": confirmed_count,
        "settled_amount": settled_amount,
        "avg_order_amount": round(total / len(orders), 2) if orders else 0.0,
        "by_customer": rows,
        "monthly_trend": months,
        "by_product": by_product,
        "recent_orders": recent_orders,
    }


@router.get("/purchase")
def purchase_report(db: Session = Depends(get_db)):
    """采购报表：按供应商汇总金额与单数。"""
    pos = [o for o in db.query(PurchaseOrder).all()
           if (o.status or "") not in ("草稿", "取消")]
    by_supplier = defaultdict(lambda: {"amount": 0.0, "orders": 0})
    for o in pos:
        name = o.supplier or "未填供应商"
        by_supplier[name]["amount"] += float(o.amount or 0)
        by_supplier[name]["orders"] += 1
    rows = [
        {"name": k, "amount": round(v["amount"], 2), "orders": v["orders"]}
        for k, v in sorted(by_supplier.items(), key=lambda x: -x[1]["amount"])
    ]
    return {
        "total_amount": round(sum(float(o.amount or 0) for o in pos), 2),
        "order_count": len(pos),
        "by_supplier": rows,
    }


def _aggregate_costs(db: Session) -> tuple[float, float, float]:
    """汇总全厂工单成本（total_cost, material_cost, labor_cost）。

    已做过「成本核算」的工单取最新一条 CostRecord；
    尚未核算成本但已有报工工时的工单，按 工时 × 系统人工费率 补齐人工成本并计入总成本，
    避免「只要算过 1 张工单，其余未算工单的人工费就全部丢失」。
    """
    from app.api.settings import get_number
    latest_by_wo: dict[int, CostRecord] = {}
    for c in db.query(CostRecord).order_by(CostRecord.id).all():
        if c.work_order_id is not None:
            latest_by_wo[c.work_order_id] = c

    rec_total = sum(float(c.total_cost or 0) for c in latest_by_wo.values())
    rec_mat = sum(float(c.material_cost or 0) for c in latest_by_wo.values())
    rec_lab = sum(float(c.labor_cost or 0) for c in latest_by_wo.values())

    uncosted_logs = [l for l in db.query(WorkLog).all() if l.work_order_id not in latest_by_wo]
    from app.models import FactoryProfile
    from app.api.piecework import compute_log_piece_amount
    prof = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    wage_mode = (prof.wage_mode if prof and prof.wage_mode else "计件").strip()
    orders_map = {o.id: o for o in db.query(WorkOrder).all()}

    if wage_mode == "计件":
        extra_labor = sum(compute_log_piece_amount(db, l, orders_map.get(l.work_order_id)) for l in uncosted_logs)
    elif wage_mode == "计时":
        uncosted_hours = sum(float(l.hours or 0) for l in uncosted_logs)
        labor_rate = get_number(db, "labor_rate", 50)
        extra_labor = uncosted_hours * labor_rate if uncosted_hours > 0 and labor_rate > 0 else 0.0
    else:
        extra_labor = 0.0

    total_cost = round(rec_total + extra_labor, 2)
    material_cost = round(rec_mat, 2)
    labor_cost = round(rec_lab + extra_labor, 2)
    return total_cost, material_cost, labor_cost


@router.get("/production")
def production_report(db: Session = Depends(get_db)):
    """生产报表：工单状态分布、产量、工时、不良率。"""
    from app.api.work_order_stock import finished_good_qty
    status_count = defaultdict(int)
    orders = db.query(WorkOrder).all()
    for o in orders:
        status_count[o.status or "未知"] += 1
    logs = db.query(WorkLog).all()
    raw_qty = sum(float(l.quantity or 0) for l in logs)
    # 成品产量按各工单实际完工工序产出累计，避免多道工序把同一批货翻倍统计
    good_qty = sum(finished_good_qty(db, o.id) for o in orders) if orders else raw_qty
    total_hours = sum(float(l.hours or 0) for l in logs)
    defect = sum(float(l.defect_quantity or 0) for l in logs)
    total_cost, material_cost, labor_cost = _aggregate_costs(db)
    denom = good_qty + defect
    return {
        "work_order_count": len(orders),
        "status_distribution": [{"name": k, "count": v} for k, v in sorted(status_count.items())],
        "produced_qty": round(good_qty, 2),
        "total_hours": round(total_hours, 2),
        "defect_qty": round(defect, 2),
        "defect_rate": round(defect / denom * 100, 2) if denom > 0 else 0.0,
        "total_cost": total_cost,
        "material_cost": material_cost,
        "labor_cost": labor_cost,
    }


@router.get("/inventory")
def inventory_report(db: Session = Depends(get_db)):
    """库存报表：库存总额、预警条目、出入库流水汇总。"""
    rows = []
    for inv in db.query(Inventory).all():
        product = db.query(Product).filter(Product.id == inv.product_id).first()
        qty = float(inv.quantity or 0)
        cost = float(product.cost or 0) if product else 0.0
        rows.append({
            "product_id": inv.product_id,
            "name": product.name if product else f"#{inv.product_id}",
            "sku": product.sku if product else "",
            "quantity": qty,
            "safety_stock": float(inv.safety_stock or 0),
            "value": round(qty * cost, 2),
            "low": qty < float(inv.safety_stock or 0),
        })
    rows.sort(key=lambda r: r["value"], reverse=True)
    in_qty = sum(float(t.quantity or 0) for t in db.query(InventoryTxn).filter(InventoryTxn.quantity > 0).all())
    out_qty = abs(sum(float(t.quantity or 0) for t in db.query(InventoryTxn).filter(InventoryTxn.quantity < 0).all()))

    # 按商品分类归集库存价值：原料/材料→原材料，半成品→半成品，其余→成品
    raw = semi = finished = 0.0
    for inv in db.query(Inventory).all():
        product = db.query(Product).filter(Product.id == inv.product_id).first()
        qty = float(inv.quantity or 0)
        cost = float(product.cost or 0) if product else 0.0
        cat = (product.category or "") if product else ""
        value = qty * cost
        if "半成品" in cat:
            semi += value
        elif "原料" in cat or "材料" in cat:
            raw += value
        else:
            finished += value
    # 存货折旧：按配置的比例估算（默认 0）
    from app.api.settings import get_number
    depreciation = round((raw + semi + finished) * get_number(db, "inventory_depreciation_rate", 0) / 100, 2)
    return {
        "total_value": round(sum(r["value"] for r in rows), 2),
        "low_stock_count": sum(1 for r in rows if r["low"]),
        "txn_count": db.query(InventoryTxn).count(),
        "total_in": round(in_qty, 2),
        "total_out": round(out_qty, 2),
        "raw_material_value": round(raw, 2),
        "semi_finished_value": round(semi, 2),
        "finished_value": round(finished, 2),
        "depreciation": depreciation,
        "items": rows,
    }


@router.get("/finance")
def finance_report(db: Session = Depends(get_db)):
    """财务报表：应收应付余额、现金收支、利润粗算。"""
    from sqlalchemy import func
    ar_amount = float(db.query(func.coalesce(func.sum(Receivable.amount), 0.0)).scalar())
    ar_received = float(db.query(func.coalesce(func.sum(Receivable.received), 0.0)).scalar())
    ap_amount = float(db.query(func.coalesce(func.sum(Payable.amount), 0.0)).scalar())
    ap_paid = float(db.query(func.coalesce(func.sum(Payable.paid), 0.0)).scalar())
    income = float(db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(Payment.kind == "收款").scalar())
    expense = float(db.query(func.coalesce(func.sum(Payment.amount), 0.0)).filter(Payment.kind == "付款").scalar())
    total_cost = float(db.query(func.coalesce(func.sum(CostRecord.total_cost), 0.0)).scalar())
    sales_amount = sum(float(o.amount or 0) for o in db.query(SalesOrder).all()
                       if (o.status or "") not in ("草稿", "取消"))

    # 财务数据口径：从真实单据聚合，折旧/所得税按系统配置估算
    from app.api.settings import get_number
    production_cost, material_cost, labor_cost = _aggregate_costs(db)
    # 固定资产折旧：资产原值 × 年折旧率（按配置，默认 0）
    fixed_assets = get_number(db, "fixed_assets_amount", 0)
    depreciation_rate = get_number(db, "depreciation_rate", 0)
    depreciation = round(fixed_assets * depreciation_rate / 100, 2)
    # production_cost 是工单总成本，里面已经包含人工成本，不能再单独减一次
    operating_profit = round(sales_amount - production_cost - depreciation, 2)
    tax_rate = get_number(db, "income_tax_rate", 25)
    income_tax = round(max(0.0, operating_profit) * tax_rate / 100, 2)
    net_profit = round(operating_profit - income_tax, 2)
    return {
        "sales_amount": round(sales_amount, 2),
        "production_cost": round(production_cost, 2),
        "gross_profit": round(sales_amount - production_cost, 2),
        "receivable_open": round(ar_amount - ar_received, 2),
        "payable_open": round(ap_amount - ap_paid, 2),
        "cash_in": round(income, 2),
        "cash_out": round(expense, 2),
        "net_cash": round(income - expense, 2),
        # 财务数据页 9 项
        "revenue": round(sales_amount, 2),
        "material_cost": round(material_cost, 2),
        "labor_cost": round(labor_cost, 2),
        "depreciation": depreciation,
        "income_tax": income_tax,
        "operating_profit": operating_profit,
        "net_profit": net_profit,
    }
