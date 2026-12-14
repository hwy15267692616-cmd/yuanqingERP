"""系统配置：业务参数可配置，成本核算/MRP 等读取配置而非硬编码。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import SystemConfig, User
from app.api.auth import current_user

router = APIRouter(prefix="/settings", tags=["系统设置"])

# 默认配置：key -> (默认值, 显示名, 分类)
DEFAULTS = {
    "labor_rate": ("50", "人工工时费率（元/小时）", "成本"),
    "machine_rate": ("0", "机台工时费率（元/小时）", "成本"),
    "overhead_rate": ("15", "制造费用率（%，按材料+人工计提）", "成本"),
    "profit_margin": ("0.25", "建议售价毛利率", "成本"),
    "default_loss_rate": ("2", "BOM 默认损耗率（%）", "生产"),
    "safety_stock_default": ("0", "商品默认安全库存", "库存"),
    "company_name": ("远擎科技", "企业名称", "通用"),
    "payment_term_days": ("30", "应收账期（天，确认订单后自动生成到期日）", "财务"),
    # 图11新增：固定资产折旧方法与存货计价方法（文本配置）
    "depreciation_method": ("年限平均法", "固定资产折旧方法", "财务"),
    "inventory_valuation_method": ("月末一次加权平均法", "存货计价方法", "财务"),
    # 财务数据估值参数（默认 0，不产生虚构数字）
    "fixed_assets_amount": ("0", "固定资产原值（元）", "财务"),
    "depreciation_rate": ("0", "年折旧率（%）", "财务"),
    "income_tax_rate": ("25", "所得税费率（%）", "财务"),
    "inventory_depreciation_rate": ("0", "存货折旧比例（%）", "库存"),
}


def _get(db: Session, key: str, default: str = "") -> str:
    row = db.query(SystemConfig).filter(SystemConfig.key == key).first()
    if row is not None:
        return row.value
    if key in DEFAULTS:
        return DEFAULTS[key][0]
    return default


def get_number(db: Session, key: str, default: float = 0.0) -> float:
    """供业务接口读取的数字配置。"""
    try:
        return float(_get(db, key, str(default)))
    except (ValueError, TypeError):
        return default


def ensure_defaults(db: Session):
    """首次启动写入默认配置；清理已下线的旧配置。"""
    for key, (value, label, category) in DEFAULTS.items():
        if not db.query(SystemConfig).filter(SystemConfig.key == key).first():
            db.add(SystemConfig(key=key, value=value, label=label, category=category))
    # overhead_rate 已恢复为正式配置项：成本核算的制造费用率由这里统一维护，
    # 不能再删除，否则又会退回硬编码默认值、设置页也改不了。
    db.commit()


@router.get("")
def list_settings(db: Session = Depends(get_db), _: User = Depends(current_user)):
    rows = db.query(SystemConfig).order_by(SystemConfig.category, SystemConfig.key).all()
    if not rows:
        ensure_defaults(db)
        rows = db.query(SystemConfig).order_by(SystemConfig.category, SystemConfig.key).all()
    return [{"key": r.key, "value": r.value, "label": r.label, "category": r.category} for r in rows]


@router.put("/{key}")
def update_setting(key: str, payload: dict, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可修改配置")
    row = db.query(SystemConfig).filter(SystemConfig.key == key).first()
    if not row:
        raise HTTPException(status_code=404, detail="配置项不存在")
    value = payload.get("value")
    if value is None:
        raise HTTPException(status_code=400, detail="缺少 value")
    # 文本型配置项（企业名、折旧方法、存货计价方法）不做数字校验
    text_keys = ("company_name", "depreciation_method", "inventory_valuation_method")
    if key in DEFAULTS and key not in text_keys:
        import math
        try:
            num = float(value)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="该配置项必须是数字")
        if not math.isfinite(num) or num < 0:
            raise HTTPException(status_code=400, detail="配置数值不能为负数或无效数字")
    row.value = str(value)
    db.commit()
    return {"key": key, "value": row.value}
