"""ERP 数据模型。

第一版：客户、商品、库存、销售订单、采购单、收付款。
第二版（制造）：BOM、生产工单、报工、质检、委外、成本归集。
第三版（业财一体）：供应商、采购明细、应收应付、核销、库存流水、工艺路线。
第四版（工厂定制）：工厂档案、工序模板，支持通用模板快速落地与叫法自定义。
第五版（排产基础）：设备台账、模具台账，支撑轻量 APS 排产。
第六版（客户跟进）：跟进记录，联系时间、沟通内容、下次跟进日期与到期提醒。
第七版（发货与催款）：销售发货单，串起订单到收款的中间环节；应收账龄按未收天数分档催款。
每类单据都带 status 与时间戳，便于后续接入审批、权限与审计。
"""
from app.timeutil import now
from datetime import datetime

from sqlalchemy import Column, Integer, String, Float, DateTime, ForeignKey, Text
from sqlalchemy.orm import relationship

from app.db.base import Base


class TimestampMixin:
    created_at = Column(DateTime, default=now, nullable=False)
    updated_at = Column(DateTime, default=now, onupdate=now, nullable=False)


class SystemConfig(Base, TimestampMixin):
    """系统配置：key-value 形式保存业务参数。"""
    __tablename__ = "system_configs"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(80), nullable=False, unique=True, index=True)
    value = Column(Text, nullable=False)
    label = Column(String(120))
    category = Column(String(40), default="通用")


class FactoryProfile(Base, TimestampMixin):
    """工厂档案：全厂唯一，保存行业、计费方式与业务叫法。"""

    __tablename__ = "factory_profiles"

    id = Column(Integer, primary_key=True)
    factory_name = Column(String(200), default="示例工厂")
    industry = Column(String(50), default="通用制造")
    product_type = Column(String(200), default="")
    template_key = Column(String(50), default="general")
    wage_mode = Column(String(20), default="计件")  # 计件 / 计时 / 暂不计算
    terminology = Column(Text, default="{}")  # JSON：业务叫法，可改显示名
    note = Column(Text)


class ProcessTemplate(Base, TimestampMixin):
    """工序模板：内置通用/鞋服/电器/阀门，也允许工厂自建。"""

    __tablename__ = "process_templates"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(50), unique=True, index=True)
    name = Column(String(100), nullable=False)
    industry = Column(String(50), default="通用制造")
    description = Column(Text)
    steps = Column(Text, nullable=False, default="[]")  # JSON：[{seq,name,work_hours}]
    is_builtin = Column(Integer, default=0)
    status = Column(String(20), default="启用")


class Equipment(Base, TimestampMixin):
    """设备台账：可承接的工序与日产能是轻量排产的基础。"""

    __tablename__ = "equipment"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(50), nullable=False, unique=True, index=True)
    name = Column(String(200), nullable=False)
    process = Column(String(200), default="")  # 可承接工序，多个用逗号分隔
    capacity_per_day = Column(Float, default=8.0)  # 每天可排工时（小时）
    status = Column(String(20), default="可用")  # 可用 / 维修 / 停用
    note = Column(Text)


class Mold(Base, TimestampMixin):
    """模具台账：寿命与已用次数用于领用提醒。"""

    __tablename__ = "molds"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(50), nullable=False, unique=True, index=True)
    name = Column(String(200), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"))
    used_count = Column(Float, default=0.0)
    life_count = Column(Float, default=0.0)  # 0 表示不限次数
    status = Column(String(20), default="可用")  # 可用 / 维修 / 报废
    note = Column(Text)


class User(Base, TimestampMixin):
    """ERP 用户：账号、角色、登录信息。"""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(64), nullable=False, unique=True, index=True)
    password_hash = Column(String(200), nullable=False)
    name = Column(String(64))  # 显示名
    role = Column(String(20), default="管理员")  # 管理员 / 销售 / 生产 / 财务
    status = Column(String(20), default="启用")
    last_login_at = Column(DateTime)


class Delivery(Base, TimestampMixin):
    """发货单：销售订单到收款之间的物流环节。"""
    __tablename__ = "deliveries"

    id = Column(Integer, primary_key=True, index=True)
    delivery_no = Column(String(50), unique=True, index=True)
    sales_order_id = Column(Integer, ForeignKey("sales_orders.id"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"))
    delivery_date = Column(DateTime, default=now)
    quantity = Column(Float, default=0.0)  # 本次发货数量
    tracking_no = Column(String(100))  # 物流单号
    carrier = Column(String(100))  # 物流公司
    status = Column(String(20), default="已发货")  # 已发货/已签收/异常
    note = Column(Text)


class Customer(Base, TimestampMixin):
    __tablename__ = "customers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False, index=True)
    contact = Column(String(100))
    phone = Column(String(50))
    address = Column(String(300))
    level = Column(String(20), default="普通")  # 普通 / 重点 / 战略
    status = Column(String(20), default="活跃")  # 活跃 / 停用
    note = Column(Text)

    sales_orders = relationship("SalesOrder", back_populates="customer")


class FollowUp(Base, TimestampMixin):
    """客户跟进记录：一次联系的时间、方式、内容，以及下次跟进日期。"""
    __tablename__ = "follow_ups"

    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=False, index=True)
    contact_date = Column(DateTime, default=now)  # 本次联系时间
    method = Column(String(30), default="电话")  # 电话/微信/上门/邮件/其他
    content = Column(Text)  # 沟通内容
    next_date = Column(DateTime)  # 下次跟进日期，到期提醒依据
    owner = Column(String(50))  # 跟进人
    status = Column(String(20), default="待跟进")  # 待跟进/已完成
    note = Column(Text)


class Product(Base, TimestampMixin):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, index=True)
    sku = Column(String(100), unique=True, index=True)
    name = Column(String(200), nullable=False)
    category = Column(String(100))
    unit = Column(String(20), default="件")
    price = Column(Float, default=0.0)  # 销售单价
    cost = Column(Float, default=0.0)  # 成本价
    status = Column(String(20), default="在售")

    inventory = relationship("Inventory", back_populates="product", uselist=False)


class Inventory(Base, TimestampMixin):
    __tablename__ = "inventory"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, unique=True)
    quantity = Column(Float, default=0.0)
    safety_stock = Column(Float, default=0.0)  # 安全库存，低于则预警

    product = relationship("Product", back_populates="inventory")


class SalesOrder(Base, TimestampMixin):
    __tablename__ = "sales_orders"

    id = Column(Integer, primary_key=True, index=True)
    order_no = Column(String(50), unique=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=False)
    amount = Column(Float, default=0.0)
    status = Column(String(20), default="草稿")  # 草稿/确认/发货/完成/取消
    order_date = Column(DateTime, default=now)
    note = Column(Text)

    customer = relationship("Customer", back_populates="sales_orders")
    items = relationship("SalesOrderItem", back_populates="order", cascade="all, delete-orphan")


class SalesOrderItem(Base):
    __tablename__ = "sales_order_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("sales_orders.id"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity = Column(Float, default=0.0)
    unit_price = Column(Float, default=0.0)

    order = relationship("SalesOrder", back_populates="items")


class PurchaseOrder(Base, TimestampMixin):
    __tablename__ = "purchase_orders"

    id = Column(Integer, primary_key=True, index=True)
    order_no = Column(String(50), unique=True, index=True)
    supplier = Column(String(200))
    amount = Column(Float, default=0.0)
    status = Column(String(20), default="草稿")  # 草稿/确认/入库/完成/取消
    order_date = Column(DateTime, default=now)
    note = Column(Text)

    items = relationship("PurchaseOrderItem", back_populates="order", cascade="all, delete-orphan")


class Payment(Base, TimestampMixin):
    __tablename__ = "payments"

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(20), nullable=False)  # 收款 / 付款
    party = Column(String(200))  # 客户或供应商名称
    amount = Column(Float, default=0.0)
    method = Column(String(50))  # 现金/转账/微信/支付宝
    status = Column(String(20), default="已登记")
    paid_at = Column(DateTime, default=now)
    note = Column(Text)


class PaymentAllocation(Base, TimestampMixin):
    """收付款流水 ↔ 应收/应付 的核销明细，用于删除流水时精确回滚。"""

    __tablename__ = "payment_allocations"

    id = Column(Integer, primary_key=True, index=True)
    payment_id = Column(Integer, ForeignKey("payments.id"), nullable=False, index=True)
    kind = Column(String(20), nullable=False)  # 收款 / 付款
    source_type = Column(String(20), default="应收")  # 应收 / 应付
    source_id = Column(Integer, nullable=False)
    amount = Column(Float, default=0.0)


# ---------------- 制造模块 ----------------

class BomItem(Base, TimestampMixin):
    """BOM 物料清单条目。parent/child 都是商品；child 可自制、外购或外协。"""

    __tablename__ = "bom_items"

    id = Column(Integer, primary_key=True, index=True)
    parent_product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    child_product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    quantity = Column(Float, default=1.0)  # 单位成品耗用量
    loss_rate = Column(Float, default=0.0)  # 损耗率 %
    kind = Column(String(20), default="外购")  # 自制 / 外购 / 外协
    version = Column(String(20), default="v1")
    status = Column(String(20), default="启用")  # 启用 / 停用
    note = Column(Text)


class WorkOrder(Base, TimestampMixin):
    """生产工单：制造执行的主轴。"""

    __tablename__ = "work_orders"

    id = Column(Integer, primary_key=True, index=True)
    order_no = Column(String(50), unique=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity = Column(Float, default=0.0)
    sales_order_id = Column(Integer, ForeignKey("sales_orders.id"))
    status = Column(String(20), default="草稿")  # 草稿/已下达/生产中/完工/取消
    planned_start = Column(DateTime)
    planned_end = Column(DateTime)
    note = Column(Text)


class WorkLog(Base, TimestampMixin):
    """报工记录：工序完成后登记，是进度与计件成本的数据源。"""

    __tablename__ = "work_logs"

    id = Column(Integer, primary_key=True, index=True)
    work_order_id = Column(Integer, ForeignKey("work_orders.id"), nullable=False, index=True)
    process = Column(String(100), default="组装")
    worker = Column(String(100))
    quantity = Column(Float, default=0.0)  # 完成总数量（合格 + 不良）
    hours = Column(Float, default=0.0)  # 工时
    defect_quantity = Column(Float, default=0.0)  # 不良数量
    piece_rate = Column(Float, default=0.0)  # 报工时单件工价（元）
    piece_amount = Column(Float, default=0.0)  # 本条计件工资（合格数 × 单件工价）
    logged_at = Column(DateTime, default=now)
    note = Column(Text)


class QualityCheck(Base, TimestampMixin):
    """质检记录：来料 IQC / 工序检 / 成品出货检。"""

    __tablename__ = "quality_checks"

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(20), default="成品检")  # 来料检 / 工序检 / 成品检
    target = Column(String(200))  # 关联对象描述：工单号、物料或客户
    result = Column(String(20), default="合格")  # 合格 / 不合格
    inspector = Column(String(100))
    defect = Column(String(200))
    checked_at = Column(DateTime, default=now)
    note = Column(Text)


class Outsource(Base, TimestampMixin):
    """委外加工：发料 → 回料 → 质检 → 对账的闭环。"""

    __tablename__ = "outsources"

    id = Column(Integer, primary_key=True, index=True)
    order_no = Column(String(50), unique=True, index=True)
    supplier = Column(String(200))
    product_id = Column(Integer, ForeignKey("products.id"))
    work_order_id = Column(Integer, ForeignKey("work_orders.id"), index=True)  # 归属工单，用于成本归集
    quantity = Column(Float, default=0.0)
    fee = Column(Float, default=0.0)  # 加工费
    status = Column(String(20), default="已发料")  # 已发料/已回料/已质检/已对账
    sent_at = Column(DateTime, default=now)
    returned_at = Column(DateTime)
    note = Column(Text)


class CostRecord(Base, TimestampMixin):
    """订单/工单成本归集：材料 + 人工 + 机台 + 外协 + 制造费用。"""

    __tablename__ = "cost_records"

    id = Column(Integer, primary_key=True, index=True)
    work_order_id = Column(Integer, ForeignKey("work_orders.id"), nullable=False, index=True)
    material_cost = Column(Float, default=0.0)
    labor_cost = Column(Float, default=0.0)
    machine_cost = Column(Float, default=0.0)
    outsource_cost = Column(Float, default=0.0)
    overhead = Column(Float, default=0.0)
    total_cost = Column(Float, default=0.0)
    note = Column(Text)


# ---------------- 业财一体模块 ----------------

class Supplier(Base, TimestampMixin):
    """供应商档案。"""

    __tablename__ = "suppliers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False, index=True)
    contact = Column(String(100))
    phone = Column(String(50))
    address = Column(String(300))
    level = Column(String(20), default="普通")
    status = Column(String(20), default="活跃")
    note = Column(Text)


class PurchaseOrderItem(Base):
    """采购单明细行。"""

    __tablename__ = "purchase_order_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("purchase_orders.id"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity = Column(Float, default=0.0)
    unit_price = Column(Float, default=0.0)

    order = relationship("PurchaseOrder", back_populates="items")


class InventoryTxn(Base, TimestampMixin):
    """库存流水：每一次出入库都留痕，支持追溯与台账。"""

    __tablename__ = "inventory_txns"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    kind = Column(String(20), nullable=False)  # 采购入库/销售出库/生产领料/完工入库/盘盈/盘亏/其他
    quantity = Column(Float, default=0.0)  # 正=入库，负=出库
    balance = Column(Float, default=0.0)  # 变动后结存
    ref_type = Column(String(30))  # 销售单/采购单/工单/手动
    ref_no = Column(String(50))
    note = Column(Text)
    occurred_at = Column(DateTime, default=now)


class Receivable(Base, TimestampMixin):
    """应收账款：销售确认后生成，收款核销后减少未收。"""

    __tablename__ = "receivables"

    id = Column(Integer, primary_key=True, index=True)
    receivable_no = Column(String(50), unique=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"))
    customer_name = Column(String(200))
    source_type = Column(String(30), default="销售订单")
    source_no = Column(String(50))  # 关联销售单号
    amount = Column(Float, default=0.0)  # 应收金额
    received = Column(Float, default=0.0)  # 已收金额
    status = Column(String(20), default="未收")  # 未收/部分收款/已收清
    due_date = Column(DateTime)
    note = Column(Text)


class Payable(Base, TimestampMixin):
    """应付账款：采购入库后生成，付款核销后减少未付。"""

    __tablename__ = "payables"

    id = Column(Integer, primary_key=True, index=True)
    payable_no = Column(String(50), unique=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"))
    supplier = Column(String(200))
    source_type = Column(String(30), default="采购单")
    source_no = Column(String(50))
    amount = Column(Float, default=0.0)
    paid = Column(Float, default=0.0)
    status = Column(String(20), default="未付")  # 未付/部分付款/已付清
    due_date = Column(DateTime)
    note = Column(Text)


class Routing(Base, TimestampMixin):
    """工艺路线：一个产品可有多条工艺版本，含多道工序。"""

    __tablename__ = "routings"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    version = Column(String(20), default="v1")
    status = Column(String(20), default="启用")
    note = Column(Text)

    steps = relationship("RoutingStep", back_populates="routing", cascade="all, delete-orphan")


class RoutingStep(Base):
    """工序：工艺路线中的一道工序、标准工时与单件工价。"""

    __tablename__ = "routing_steps"

    id = Column(Integer, primary_key=True, index=True)
    routing_id = Column(Integer, ForeignKey("routings.id"), nullable=False)
    seq = Column(Integer, default=1)  # 工序顺序
    name = Column(String(100), nullable=False)  # 工序名称
    work_hours = Column(Float, default=0.0)  # 标准工时（小时）
    piece_rate = Column(Float, default=0.0)  # 单件工价（元）
    note = Column(Text)

    routing = relationship("Routing", back_populates="steps")


class WorkOrderStepRate(Base, TimestampMixin):
    """工单级工序单价快照：下达工单时从标准工艺带出，支持单张工单临时改价且不影响标准工艺。"""

    __tablename__ = "work_order_step_rates"

    id = Column(Integer, primary_key=True, index=True)
    work_order_id = Column(Integer, ForeignKey("work_orders.id"), nullable=False, index=True)
    seq = Column(Integer, default=1)
    process_name = Column(String(100), nullable=False)
    work_hours = Column(Float, default=0.0)
    piece_rate = Column(Float, default=0.0)


class Worker(Base, TimestampMixin):
    """车间工人花名册：录入报工时自动沉淀新姓名，供下拉选择。"""

    __tablename__ = "workers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True, index=True)
    status = Column(String(20), default="在职")


class SalesReturn(Base, TimestampMixin):
    """销售退货单：针对已发货销售订单登记退货，自动加回库存并冲减应收账款。"""

    __tablename__ = "sales_returns"

    id = Column(Integer, primary_key=True, index=True)
    return_no = Column(String(50), unique=True, index=True)
    sales_order_id = Column(Integer, ForeignKey("sales_orders.id"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    quantity = Column(Float, default=0.0)
    unit_price = Column(Float, default=0.0)
    amount = Column(Float, default=0.0)
    reason = Column(Text)
    returned_at = Column(DateTime, default=now)
