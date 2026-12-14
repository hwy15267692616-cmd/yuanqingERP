"""通用 CRUD 工厂，供各资源路由复用。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel

from app.db.base import get_db


def make_router(model, schema_in, path: str, tag: str) -> APIRouter:
    """为一个 ORM 模型生成标准的 list/create/update/delete 路由。"""
    router = APIRouter(prefix=f"/api/v1/{path}", tags=[tag])

    @router.get("")
    def list_items(skip: int = 0, limit: int = 10000, db: Session = Depends(get_db)):
        # 单机 ERP 数据量不大，默认取全量；避免独立页面/脚本直接调接口时静默丢数据。
        # 仍保留上限保护，防止误传超大 limit 拖垮查询。
        return db.query(model).offset(max(0, skip)).limit(min(max(limit, 1), 10000)).all()

    @router.post("", status_code=201)
    def create_item(payload: schema_in, db: Session = Depends(get_db)):
        # 只取前端实际提交的字段：否则 schema 里默认 None 的时间字段会把
        # 数据库默认值（如报工时间、收付款日期）覆盖成 NULL
        data = payload.model_dump(exclude_unset=True)
        name = model.__name__
        if name in ("SalesOrder", "PurchaseOrder"):
            st = (data.get("status") or "草稿").strip()
            if st not in ("草稿", "取消"):
                raise HTTPException(status_code=400, detail="新建订单只能为「草稿」或「取消」，请保存后通过确认/入库操作推进状态")
        if name == "Inventory":
            if float(data.get("quantity") or 0) < 0 or float(data.get("safety_stock") or 0) < 0:
                raise HTTPException(status_code=400, detail="库存数量与安全库存不能为负数")
        if name == "WorkLog":
            qty_v = float(data.get("quantity") or 0)
            def_v = float(data.get("defect_quantity") or 0)
            if qty_v <= 0:
                raise HTTPException(status_code=400, detail="报工完成数量必须大于 0")
            if float(data.get("hours") or 0) < 0 or def_v < 0:
                raise HTTPException(status_code=400, detail="工时和不良数不能为负数")
            if def_v > qty_v + 1e-6:
                raise HTTPException(status_code=400, detail="不良数量不能超过本次报工完成数量")

        obj = model(**data)
        try:
            db.add(obj)
            db.flush()
            if name == "WorkOrder":
                from app.api.piecework import ensure_work_order_step_rates
                ensure_work_order_step_rates(db, obj)
            if name == "WorkLog":
                from app.models import WorkOrder
                from app.api.piecework import ensure_worker_saved, resolve_step_piece_rate
                from app.api.work_order_stock import sync_order_progress_and_stock
                ensure_worker_saved(db, obj.worker)
                wo = db.query(WorkOrder).filter(WorkOrder.id == obj.work_order_id).first()
                good_q = max(0.0, float(obj.quantity or 0.0) - float(obj.defect_quantity or 0.0))
                if obj.piece_rate is None:
                    obj.piece_rate = resolve_step_piece_rate(db, wo, obj.process or "")
                if obj.piece_amount is None:
                    obj.piece_amount = round(good_q * float(obj.piece_rate or 0.0), 2)
                if wo:
                    sync_order_progress_and_stock(db, wo, note=f"桌面报工 {obj.process or ''} 自动入库")
            db.commit()
            db.refresh(obj)
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=400, detail=f"{tag}编码或单号已存在（或关联记录重复），请检查后重试")
        return obj

    @router.put("/{item_id}")
    def update_item(item_id: int, payload: schema_in, db: Session = Depends(get_db)):
        obj = db.query(model).filter(model.id == item_id).first()
        if not obj:
            raise HTTPException(status_code=404, detail="记录不存在")
        updates = payload.model_dump(exclude_unset=True)
        name = model.__name__
        # 订单状态必须走业务动作（确认/入库/发货），否则把「发货」改回「草稿」
        # 再确认一次就会重复扣库存、重复生成应收
        if name in ("SalesOrder", "PurchaseOrder") and "status" in updates:
            if str(updates["status"]) != str(getattr(obj, "status", None)):
                raise HTTPException(status_code=400, detail="订单状态请通过「确认 / 入库 / 发货」等操作变更，不能直接修改")
        if name == "SalesOrder" and (obj.status or "") in ("已确认", "发货", "完成"):
            for k, lbl in (("order_no", "订单号"), ("customer_id", "客户"), ("amount", "金额")):
                if k in updates and str(updates[k]) != str(getattr(obj, k, None)):
                    raise HTTPException(status_code=400, detail=f"已确认订单不能直接修改「{lbl}」")
        if name == "PurchaseOrder" and (obj.status or "") in ("已入库", "完成"):
            for k, lbl in (("order_no", "采购单号"), ("supplier", "供应商"), ("amount", "金额")):
                if k in updates and str(updates[k]) != str(getattr(obj, k, None)):
                    raise HTTPException(status_code=400, detail=f"已入库采购单不能直接修改「{lbl}」")
        if name == "Inventory":
            if float(updates.get("quantity", obj.quantity) or 0) < 0 or float(updates.get("safety_stock", obj.safety_stock) or 0) < 0:
                raise HTTPException(status_code=400, detail="库存数量与安全库存不能为负数")
        old_wo_product_id = None
        old_wo_qty = 0.0
        wo_has_activity = False
        old_log_wo_id = None
        if name == "WorkOrder":
            from app.models import WorkLog, InventoryTxn
            old_wo_product_id = obj.product_id
            old_wo_qty = float(obj.quantity or 0.0)
            if "quantity" in updates and float(updates.get("quantity") or 0) <= 0:
                raise HTTPException(status_code=400, detail="工单计划数量必须大于 0")
            wo_has_activity = (
                db.query(WorkLog).filter(WorkLog.work_order_id == obj.id).first() is not None
                or db.query(InventoryTxn).filter(InventoryTxn.ref_type == "工单", InventoryTxn.ref_no == obj.order_no).first() is not None
            )
            if wo_has_activity:
                for k, lbl in (("order_no", "工单号"), ("product_id", "成品")):
                    if k in updates and str(updates[k]) != str(getattr(obj, k, None)):
                        raise HTTPException(status_code=400, detail=f"已有报工或领料/入库记录的工单不能修改「{lbl}」")
        if name == "WorkLog":
            old_log_wo_id = obj.work_order_id
            new_qty = float(updates.get("quantity", obj.quantity) or 0)
            new_def = float(updates.get("defect_quantity", obj.defect_quantity) or 0)
            new_hrs = float(updates.get("hours", obj.hours) or 0)
            if new_qty <= 0:
                raise HTTPException(status_code=400, detail="报工完成数量必须大于 0")
            if new_hrs < 0 or new_def < 0:
                raise HTTPException(status_code=400, detail="工时和不良数不能为负数")
            if new_def > new_qty + 1e-6:
                raise HTTPException(status_code=400, detail="不良数量不能超过本次报工完成数量")

        for key, value in updates.items():
            setattr(obj, key, value)
        try:
            db.flush()
            if name == "WorkOrder":
                from app.models import WorkOrderStepRate
                from app.api.piecework import ensure_work_order_step_rates
                from app.api.work_order_stock import reconcile_order_after_log_change
                if old_wo_product_id != obj.product_id:
                    db.query(WorkOrderStepRate).filter(WorkOrderStepRate.work_order_id == obj.id).delete()
                    db.flush()
                    ensure_work_order_step_rates(db, obj)
                elif wo_has_activity and abs(float(obj.quantity or 0) - old_wo_qty) > 1e-6:
                    reconcile_order_after_log_change(db, obj, note="修改工单计划数量同步库存")
            if name == "WorkLog":
                from app.models import WorkOrder
                from app.api.piecework import ensure_worker_saved, resolve_step_piece_rate
                from app.api.work_order_stock import reconcile_order_after_log_change
                ensure_worker_saved(db, obj.worker)
                wo = db.query(WorkOrder).filter(WorkOrder.id == obj.work_order_id).first()
                good_q = max(0.0, float(obj.quantity or 0.0) - float(obj.defect_quantity or 0.0))
                if "piece_rate" not in updates or obj.piece_rate is None:
                    obj.piece_rate = resolve_step_piece_rate(db, wo, obj.process or "")
                if "piece_amount" not in updates or obj.piece_amount is None:
                    obj.piece_amount = round(good_q * float(obj.piece_rate or 0.0), 2)
                if old_log_wo_id and old_log_wo_id != obj.work_order_id:
                    old_wo = db.query(WorkOrder).filter(WorkOrder.id == old_log_wo_id).first()
                    if old_wo:
                        reconcile_order_after_log_change(db, old_wo, note="报工改挂其它工单冲回入库")
                if wo:
                    reconcile_order_after_log_change(db, wo, note=f"修改报工 {obj.process or ''} 同步入库")
            db.commit()
            db.refresh(obj)
        except HTTPException:
            db.rollback()
            raise
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=400, detail=f"{tag}编码或单号已存在，请更换后再保存")
        return obj

    @router.delete("/{item_id}", status_code=204)
    def delete_item(item_id: int, db: Session = Depends(get_db)):
        obj = db.query(model).filter(model.id == item_id).first()
        if not obj:
            raise HTTPException(status_code=404, detail="记录不存在")
        name = model.__name__
        # 已确认/已发货的销售订单不能直接删，否则应收、发货单、出库流水会变成孤儿数据
        if name == "SalesOrder":
            if (obj.status or "") in ("已确认", "发货", "完成"):
                raise HTTPException(status_code=400, detail="该订单已确认或已发货，请先处理关联的应收、发货与收款记录后再删除")
            from app.models import SalesOrderItem
            db.query(SalesOrderItem).filter(SalesOrderItem.order_id == obj.id).delete()
        if name == "PurchaseOrder":
            if (obj.status or "") in ("已入库", "完成"):
                raise HTTPException(status_code=400, detail="该采购单已收货入库，不能直接删除")
            from app.models import PurchaseOrderItem
            db.query(PurchaseOrderItem).filter(PurchaseOrderItem.order_id == obj.id).delete()
        if name == "Routing":
            from app.models import RoutingStep
            db.query(RoutingStep).filter(RoutingStep.routing_id == obj.id).delete()
        if name == "WorkOrder":
            from app.models import WorkLog, CostRecord, InventoryTxn, WorkOrderStepRate
            if (obj.status or "") in ("生产中", "完工") or db.query(WorkLog).filter(
                WorkLog.work_order_id == obj.id
            ).first() or db.query(CostRecord).filter(
                CostRecord.work_order_id == obj.id
            ).first() or db.query(InventoryTxn).filter(
                InventoryTxn.ref_type == "工单", InventoryTxn.ref_no == obj.order_no
            ).first():
                raise HTTPException(status_code=400, detail="该工单已有生产报工、成本或出入库记录，不能直接删除")
            db.query(WorkOrderStepRate).filter(WorkOrderStepRate.work_order_id == obj.id).delete()
        if name == "Customer":
            from app.models import SalesOrder, Receivable, Delivery, FollowUp
            if (db.query(SalesOrder).filter(SalesOrder.customer_id == obj.id).first()
                    or db.query(Receivable).filter(Receivable.customer_id == obj.id).first()
                    or db.query(Delivery).filter(Delivery.customer_id == obj.id).first()
                    or db.query(FollowUp).filter(FollowUp.customer_id == obj.id).first()):
                raise HTTPException(status_code=400, detail="该客户已有订单、应收或跟进记录，不能删除")
        if name == "Product":
            from app.models import SalesOrderItem, PurchaseOrderItem, BomItem, WorkOrder, InventoryTxn, Inventory
            inv = db.query(Inventory).filter(Inventory.product_id == obj.id).first()
            if (db.query(SalesOrderItem).filter(SalesOrderItem.product_id == obj.id).first()
                    or db.query(PurchaseOrderItem).filter(PurchaseOrderItem.product_id == obj.id).first()
                    or db.query(BomItem).filter((BomItem.parent_product_id == obj.id) | (BomItem.child_product_id == obj.id)).first()
                    or db.query(WorkOrder).filter(WorkOrder.product_id == obj.id).first()
                    or db.query(InventoryTxn).filter(InventoryTxn.product_id == obj.id).first()
                    or (inv and float(inv.quantity or 0) != 0)):
                raise HTTPException(status_code=400, detail="该商品已有库存或已被订单/BOM/工单引用，不能删除")
            if inv:
                db.delete(inv)
        try:
            log_wo_id = obj.work_order_id if name == "WorkLog" else None
            log_proc = (obj.process or "") if name == "WorkLog" else ""
            db.delete(obj)
            db.flush()
            if name == "WorkLog" and log_wo_id:
                from app.models import WorkOrder
                from app.api.work_order_stock import reconcile_order_after_log_change
                wo = db.query(WorkOrder).filter(WorkOrder.id == log_wo_id).first()
                if wo:
                    reconcile_order_after_log_change(db, wo, note=f"删除报工记录（{log_proc}）冲回入库")
            db.commit()
        except HTTPException:
            db.rollback()
            raise
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=400, detail=f"该{tag}已被其它单据引用，不能删除")
        except Exception as exc:
            db.rollback()
            raise HTTPException(status_code=400, detail=f"删除失败：{str(exc)[:80]}")
        return None

    return router
