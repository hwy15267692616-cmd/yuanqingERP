"""Excel 批量导入导出：客户/供应商/商品/库存导入，销售/采购/报表导出。"""
import io
from typing import Dict, List

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import (
    Customer, Supplier, Product, Inventory, SalesOrder, PurchaseOrder,
    SalesOrderItem, PurchaseOrderItem,
)

router = APIRouter(prefix="/excel", tags=["Excel"])

# 资源 → (模型, 可导入字段, 中文字段名, 数字字段)
IMPORT_SPECS: Dict[str, tuple] = {
    "customers": (Customer, ["name", "contact", "phone", "level", "status"],
                  ["名称*", "联系人", "电话", "等级", "状态"], set()),
    "suppliers": (Supplier, ["name", "contact", "phone", "level", "status"],
                  ["名称*", "联系人", "电话", "等级", "状态"], set()),
    "products": (Product, ["sku", "name", "category", "price", "cost", "status"],
                 ["编码*", "名称*", "分类", "售价", "成本价", "状态"], {"price", "cost"}),
    "inventory": (Inventory, ["product_id", "quantity", "safety_stock"],
                  ["商品ID*", "数量", "安全库存"], {"product_id", "quantity", "safety_stock"}),
}


def _sheet_response(headers: List[str], rows: List[List], filename: str) -> StreamingResponse:
    wb = Workbook()
    ws = wb.active
    ws.title = "数据"
    ws.append(headers)
    head_fill = PatternFill("solid", fgColor="1F326C")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head_fill
    for row in rows:
        ws.append(row)
    for col in ws.columns:
        width = max((len(str(c.value or "")) for c in col), default=8)
        ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 10), 40)
    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    from urllib.parse import quote
    safe = quote(f"{filename}.xlsx")
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{safe}"},
    )


@router.get("/template/{resource}")
def download_template(resource: str):
    """下载导入模板。"""
    spec = IMPORT_SPECS.get(resource)
    if not spec:
        raise HTTPException(status_code=404, detail="该资源不支持导入")
    _, _, cn, _ = spec
    return _sheet_response(cn, [], f"{resource}_导入模板")


@router.post("/import/{resource}")
async def import_excel(resource: str, file: UploadFile = File(...), db: Session = Depends(get_db)):
    """导入 Excel，返回成功数和错误行。"""
    spec = IMPORT_SPECS.get(resource)
    if not spec:
        raise HTTPException(status_code=404, detail="该资源不支持导入")
    model, fields, cn, numeric = spec
    content = await file.read()
    try:
        wb = load_workbook(io.BytesIO(content), data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"无法解析 Excel：{e}")
    if not rows:
        raise HTTPException(status_code=400, detail="Excel 是空的")

    header_row = [str(c or "").strip() for c in rows[0]]
    # 按中文名或字段名定位列
    col_map: Dict[int, str] = {}
    for idx, h in enumerate(header_row):
        for i, field in enumerate(fields):
            if h == cn[i] or h == field or h.rstrip("*＊") == cn[i].rstrip("*＊"):
                col_map[idx] = field
    if not col_map:
        raise HTTPException(status_code=400, detail="表头不匹配，请使用模板")

    created, errors = 0, []
    for row_no, row in enumerate(rows[1:], start=2):
        data = {}
        for idx, field in col_map.items():
            v = row[idx] if idx < len(row) else None
            if v is not None and str(v).strip() != "":
                data[field] = v
        # 必填校验（表头带 * 号的列均必填）
        missing_col = next(
            (cn[idx] for idx, f in enumerate(fields)
             if cn[idx].endswith("*") and (f not in data or not str(data[f]).strip())),
            None,
        )
        if missing_col:
            errors.append(f"第{row_no}行：缺少必填「{missing_col.rstrip('*')}」")
            continue
        # 数字字段转换
        for f in numeric:
            if f in data:
                try:
                    val = float(data[f])
                    data[f] = int(val) if f == "product_id" else val
                except (ValueError, TypeError):
                    errors.append(f"第{row_no}行：「{f}」不是数字")
                    break
        else:
            # 库存导入不允许负数，已有库存则更新并写调整流水
            if resource == "inventory":
                qty = float(data.get("quantity", 0) or 0)
                if qty < 0:
                    errors.append(f"第{row_no}行：库存数量不能为负数")
                    continue
                pid = int(data["product_id"])
                if not db.query(Product).filter(Product.id == pid).first():
                    errors.append(f"第{row_no}行：商品ID #{pid} 不存在")
                    continue
                try:
                    from app.models import InventoryTxn
                    from app.timeutil import now
                    inv = db.query(Inventory).filter(Inventory.product_id == pid).first()
                    old_qty = float(inv.quantity or 0) if inv else 0.0
                    if inv:
                        inv.quantity = qty
                        if "safety_stock" in data:
                            inv.safety_stock = max(0.0, float(data["safety_stock"] or 0))
                    else:
                        inv = Inventory(product_id=pid, quantity=qty,
                                        safety_stock=max(0.0, float(data.get("safety_stock", 0) or 0)))
                        db.add(inv)
                    delta = round(qty - old_qty, 4)
                    if abs(delta) > 1e-6:
                        db.add(InventoryTxn(
                            product_id=pid, kind="期初导入", quantity=delta,
                            balance=qty, ref_type="Excel导入", ref_no="",
                            note="Excel 批量导入库存", occurred_at=now(),
                        ))
                    db.commit()
                    created += 1
                except Exception as e:
                    db.rollback()
                    errors.append(f"第{row_no}行：{str(e)[:60]}")
                continue
            try:
                db.add(model(**data))
                db.commit()
                created += 1
            except Exception as e:
                db.rollback()
                errors.append(f"第{row_no}行：{str(e)[:60]}")
    return {"created": created, "errors": errors, "total": len(rows) - 1}


@router.get("/export/{resource}")
def export_excel(resource: str, db: Session = Depends(get_db)):
    """通用资源导出。"""
    model_map = {
        "customers": (Customer, ["id", "name", "contact", "phone", "level", "status"], ["ID", "名称", "联系人", "电话", "等级", "状态"]),
        "suppliers": (Supplier, ["id", "name", "contact", "phone", "level", "status"], ["ID", "名称", "联系人", "电话", "等级", "状态"]),
        "products": (Product, ["id", "sku", "name", "category", "price", "cost", "status"], ["ID", "编码", "名称", "分类", "售价", "成本价", "状态"]),
        "inventory": (Inventory, ["id", "product_id", "quantity", "safety_stock"], ["ID", "商品ID", "数量", "安全库存"]),
    }
    cfg = model_map.get(resource)
    if not cfg:
        raise HTTPException(status_code=404, detail="该资源不支持导出")
    model, fields, cn = cfg
    rows = db.query(model).order_by(model.id).all()
    data = [[getattr(r, f, None) for f in fields] for r in rows]
    return _sheet_response(cn, data, f"{resource}_{len(rows)}条")


@router.get("/export-orders/{kind}")
def export_orders(kind: str, db: Session = Depends(get_db)):
    """导出销售/采购订单（含明细）。"""
    if kind == "sales":
        orders = db.query(SalesOrder).order_by(SalesOrder.id).all()
        rows = [[o.id, o.order_no, o.customer_id, o.amount, o.status,
                 str(o.order_date)[:10] if o.order_date else ""] for o in orders]
        return _sheet_response(["ID", "订单号", "客户ID", "金额", "状态", "日期"], rows, "销售订单")
    if kind == "purchase":
        orders = db.query(PurchaseOrder).order_by(PurchaseOrder.id).all()
        rows = [[o.id, o.order_no, o.supplier, o.amount, o.status,
                 str(o.order_date)[:10] if o.order_date else ""] for o in orders]
        return _sheet_response(["ID", "采购单号", "供应商", "金额", "状态", "日期"], rows, "采购订单")
    raise HTTPException(status_code=404, detail="不支持的订单类型")
