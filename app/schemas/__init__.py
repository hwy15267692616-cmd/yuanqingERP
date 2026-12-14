from pydantic import BaseModel
from datetime import datetime
from typing import Optional


class CustomerIn(BaseModel):
    name: str
    contact: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    level: Optional[str] = "普通"
    status: Optional[str] = "活跃"
    note: Optional[str] = None


class ProductIn(BaseModel):
    sku: str
    name: str
    category: Optional[str] = None
    unit: Optional[str] = "件"
    price: Optional[float] = 0.0
    cost: Optional[float] = 0.0
    status: Optional[str] = "在售"


class InventoryIn(BaseModel):
    product_id: int
    quantity: Optional[float] = 0.0
    safety_stock: Optional[float] = 0.0


class SalesOrderIn(BaseModel):
    order_no: str
    customer_id: int
    amount: Optional[float] = 0.0
    status: Optional[str] = "草稿"
    note: Optional[str] = None


class PurchaseOrderIn(BaseModel):
    order_no: str
    supplier: Optional[str] = None
    amount: Optional[float] = 0.0
    status: Optional[str] = "草稿"
    note: Optional[str] = None


class PaymentIn(BaseModel):
    kind: str
    party: Optional[str] = None
    amount: Optional[float] = 0.0
    method: Optional[str] = None
    status: Optional[str] = "已登记"
    paid_at: Optional[datetime] = None
    note: Optional[str] = None


class BomItemIn(BaseModel):
    parent_product_id: int
    child_product_id: int
    quantity: Optional[float] = 1.0
    loss_rate: Optional[float] = 0.0
    kind: Optional[str] = "外购"
    version: Optional[str] = "v1"
    status: Optional[str] = "启用"
    note: Optional[str] = None


class WorkOrderIn(BaseModel):
    order_no: str
    product_id: int
    quantity: Optional[float] = 0.0
    sales_order_id: Optional[int] = None
    status: Optional[str] = "草稿"
    planned_start: Optional[datetime] = None
    planned_end: Optional[datetime] = None
    note: Optional[str] = None


class WorkLogIn(BaseModel):
    work_order_id: int
    process: Optional[str] = "组装"
    worker: Optional[str] = None
    quantity: Optional[float] = 0.0
    hours: Optional[float] = 0.0
    defect_quantity: Optional[float] = 0.0
    piece_rate: Optional[float] = None
    piece_amount: Optional[float] = None
    logged_at: Optional[datetime] = None
    note: Optional[str] = None


class QualityCheckIn(BaseModel):
    kind: Optional[str] = "成品检"
    target: Optional[str] = None
    result: Optional[str] = "合格"
    inspector: Optional[str] = None
    defect: Optional[str] = None
    checked_at: Optional[datetime] = None
    note: Optional[str] = None


class OutsourceIn(BaseModel):
    order_no: str
    supplier: Optional[str] = None
    product_id: Optional[int] = None
    work_order_id: Optional[int] = None
    quantity: Optional[float] = 0.0
    fee: Optional[float] = 0.0
    status: Optional[str] = "已发料"
    sent_at: Optional[datetime] = None
    returned_at: Optional[datetime] = None
    note: Optional[str] = None


class CostRecordIn(BaseModel):
    work_order_id: int
    material_cost: Optional[float] = 0.0
    labor_cost: Optional[float] = 0.0
    machine_cost: Optional[float] = 0.0
    outsource_cost: Optional[float] = 0.0
    overhead: Optional[float] = 0.0
    total_cost: Optional[float] = 0.0
    note: Optional[str] = None


class MrpRequest(BaseModel):
    product_id: int
    quantity: float


class CostCalcRequest(BaseModel):
    labor_rate: Optional[float] = None  # 不传则读系统配置
    machine_rate: Optional[float] = None
    overhead_rate: Optional[float] = None


class SalesOrderItemIn(BaseModel):
    product_id: int
    quantity: Optional[float] = 0.0
    unit_price: Optional[float] = 0.0


class SalesOrderWithItemsIn(BaseModel):
    order_no: str
    customer_id: int
    items: list[SalesOrderItemIn]
    status: Optional[str] = "草稿"
    note: Optional[str] = None


class OrderConfirmRequest(BaseModel):
    deduct_inventory: Optional[bool] = True


# ---------------- 业财一体 ----------------

class SupplierIn(BaseModel):
    name: str
    contact: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    level: Optional[str] = "普通"
    status: Optional[str] = "活跃"
    note: Optional[str] = None


class PurchaseOrderItemIn(BaseModel):
    product_id: int
    quantity: Optional[float] = 0.0
    unit_price: Optional[float] = 0.0


class PurchaseOrderWithItemsIn(BaseModel):
    order_no: str
    supplier: Optional[str] = None
    items: list[PurchaseOrderItemIn]
    status: Optional[str] = "草稿"
    note: Optional[str] = None


class InventoryTxnIn(BaseModel):
    product_id: int
    kind: str
    quantity: Optional[float] = 0.0
    ref_type: Optional[str] = None
    ref_no: Optional[str] = None
    note: Optional[str] = None


class ReceivableIn(BaseModel):
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    source_type: Optional[str] = "销售订单"
    source_no: Optional[str] = None
    amount: Optional[float] = 0.0
    status: Optional[str] = "未收"
    due_date: Optional[datetime] = None
    note: Optional[str] = None


class PayableIn(BaseModel):
    supplier_id: Optional[int] = None
    supplier: Optional[str] = None
    source_type: Optional[str] = "采购单"
    source_no: Optional[str] = None
    amount: Optional[float] = 0.0
    status: Optional[str] = "未付"
    due_date: Optional[datetime] = None
    note: Optional[str] = None


class SettleRequest(BaseModel):
    amount: float
    method: Optional[str] = "转账"
    note: Optional[str] = None


class RoutingStepIn(BaseModel):
    seq: Optional[int] = 1
    name: str
    work_hours: Optional[float] = 0.0
    piece_rate: Optional[float] = 0.0
    note: Optional[str] = None


class RoutingIn(BaseModel):
    product_id: int
    version: Optional[str] = "v1"
    status: Optional[str] = "启用"
    note: Optional[str] = None


class RoutingWithStepsIn(BaseModel):
    product_id: int
    version: Optional[str] = "v1"
    status: Optional[str] = "启用"
    note: Optional[str] = None
    steps: list[RoutingStepIn]


class EquipmentIn(BaseModel):
    code: str
    name: str
    process: Optional[str] = None
    capacity_per_day: Optional[float] = 8.0
    status: Optional[str] = "可用"
    note: Optional[str] = None


class MoldIn(BaseModel):
    code: str
    name: str
    product_id: Optional[int] = None
    used_count: Optional[float] = 0.0
    life_count: Optional[float] = 0.0
    status: Optional[str] = "可用"
    note: Optional[str] = None


class SchedulePlanIn(BaseModel):
    work_order_ids: Optional[list[int]] = None
    start_date: Optional[str] = None  # YYYY-MM-DD，默认今天
    hours_per_day: Optional[float] = 8.0


class ScheduleApplyIn(BaseModel):
    plans: list[dict]  # [{work_order_id, planned_start, planned_end}]


class MaterialIssueIn(BaseModel):
    order_no: str
    product_id: int
    quantity: float
    worker: Optional[str] = None
    note: Optional[str] = None


class QualityScanIn(BaseModel):
    order_no: Optional[str] = None
    kind: Optional[str] = "工序检"
    target: Optional[str] = None
    result: Optional[str] = "合格"
    inspector: Optional[str] = None
    defect: Optional[str] = None
    note: Optional[str] = None


class FollowUpIn(BaseModel):
    customer_id: int
    contact_date: Optional[datetime] = None
    method: Optional[str] = "电话"
    content: Optional[str] = None
    next_date: Optional[datetime] = None
    owner: Optional[str] = None
    status: Optional[str] = "待跟进"
    note: Optional[str] = None


class DeliveryIn(BaseModel):
    sales_order_id: int
    customer_id: Optional[int] = None
    delivery_date: Optional[datetime] = None
    quantity: Optional[float] = 0.0
    tracking_no: Optional[str] = None
    carrier: Optional[str] = None
    status: Optional[str] = "已发货"
    note: Optional[str] = None


class SalesReturnIn(BaseModel):
    product_id: int
    quantity: float
    reason: Optional[str] = None
