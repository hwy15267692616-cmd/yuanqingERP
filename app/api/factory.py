"""工厂定制：工厂档案、业务叫法、工序模板与一键套用。

设计目标：即使工厂暂时没有详细资料，也能用通用模板先把 ERP 跑起来；
后续只需在这里改名称、工序和费率，不改代码。
"""
from app.timeutil import now
import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import FactoryProfile, ProcessTemplate, Product, Routing, RoutingStep, User, SystemConfig
from app.api.auth import current_user

router = APIRouter(prefix="/factory", tags=["工厂定制"])

# 通用模板：没有真实工艺资料时的默认值，工时仅作排产/人工成本占位，可随时改
BUILTIN_TEMPLATES = [
    {
        "key": "general", "name": "通用 5 步", "industry": "通用制造",
        "description": "还不确定具体工序时先用它：备料 → 加工 → 组装 → 检验 → 包装",
        "steps": [
            {"seq": 1, "name": "备料", "work_hours": 0.5},
            {"seq": 2, "name": "加工", "work_hours": 1.0},
            {"seq": 3, "name": "组装", "work_hours": 1.0},
            {"seq": 4, "name": "检验", "work_hours": 0.3},
            {"seq": 5, "name": "包装", "work_hours": 0.2},
        ],
    },
    {
        "key": "shoes", "name": "鞋服制造", "industry": "鞋服",
        "description": "裁断 → 针车 → 成型 → 检验 → 包装",
        "steps": [
            {"seq": 1, "name": "裁断", "work_hours": 0.4},
            {"seq": 2, "name": "针车", "work_hours": 1.5},
            {"seq": 3, "name": "成型", "work_hours": 0.8},
            {"seq": 4, "name": "检验", "work_hours": 0.3},
            {"seq": 5, "name": "包装", "work_hours": 0.2},
        ],
    },
    {
        "key": "electrical", "name": "电器装配", "industry": "电器",
        "description": "备料 → 装配 → 接线 → 测试 → 包装",
        "steps": [
            {"seq": 1, "name": "备料", "work_hours": 0.3},
            {"seq": 2, "name": "装配", "work_hours": 1.0},
            {"seq": 3, "name": "接线", "work_hours": 0.6},
            {"seq": 4, "name": "测试", "work_hours": 0.4},
            {"seq": 5, "name": "包装", "work_hours": 0.2},
        ],
    },
    {
        "key": "valve", "name": "阀门制造", "industry": "阀门",
        "description": "铸造 → 机加工 → 装配 → 试压 → 包装",
        "steps": [
            {"seq": 1, "name": "铸造", "work_hours": 0.8},
            {"seq": 2, "name": "机加工", "work_hours": 1.2},
            {"seq": 3, "name": "装配", "work_hours": 0.7},
            {"seq": 4, "name": "试压", "work_hours": 0.4},
            {"seq": 5, "name": "包装", "work_hours": 0.2},
        ],
    },
]

DEFAULT_TERMINOLOGY = {
    "product": "产品",
    "work_order": "生产工单",
    "work_log": "车间报工",
    "mobile_report": "手机报工",
    "quality": "质量检验",
    "routing": "工艺路线",
}


def _loads(value: str | None, default):
    try:
        return json.loads(value or "")
    except (ValueError, TypeError):
        return default


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def ensure_factory_defaults(db: Session):
    """首次启动写入工厂档案与内置工序模板，已存在的记录不覆盖。"""
    if not db.query(FactoryProfile).filter(FactoryProfile.id == 1).first():
        db.add(FactoryProfile(
            id=1, factory_name="示例工厂", industry="通用制造", product_type="",
            template_key="general", wage_mode="计件",
            terminology=_dumps(DEFAULT_TERMINOLOGY), note="通用模板初始化，可随时修改",
        ))
    for tpl in BUILTIN_TEMPLATES:
        if not db.query(ProcessTemplate).filter(ProcessTemplate.key == tpl["key"]).first():
            db.add(ProcessTemplate(
                key=tpl["key"], name=tpl["name"], industry=tpl["industry"],
                description=tpl["description"], steps=_dumps(tpl["steps"]),
                is_builtin=1, status="启用",
            ))
    db.commit()


def _profile_payload(row: FactoryProfile) -> dict:
    terms = dict(DEFAULT_TERMINOLOGY)
    terms.update(_loads(row.terminology, {}) or {})
    return {
        "id": row.id,
        "factory_name": row.factory_name or "",
        "industry": row.industry or "",
        "product_type": row.product_type or "",
        "template_key": row.template_key or "general",
        "wage_mode": row.wage_mode or "计件",
        "terminology": terms,
        "note": row.note or "",
    }


def _template_payload(row: ProcessTemplate) -> dict:
    return {
        "id": row.id,
        "key": row.key,
        "name": row.name,
        "industry": row.industry or "",
        "description": row.description or "",
        "steps": _loads(row.steps, []),
        "is_builtin": bool(row.is_builtin),
        "status": row.status,
    }


def _require_admin(actor: User):
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可修改工厂配置")


@router.get("/profile")
def get_profile(db: Session = Depends(get_db), _: User = Depends(current_user)):
    row = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    if not row:
        ensure_factory_defaults(db)
        row = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    return _profile_payload(row)


class ProfileIn(BaseModel):
    factory_name: str | None = None
    industry: str | None = None
    product_type: str | None = None
    template_key: str | None = None
    wage_mode: str | None = None
    terminology: dict | None = None
    note: str | None = None


@router.put("/profile")
def update_profile(payload: ProfileIn, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    _require_admin(actor)
    row = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    if not row:
        ensure_factory_defaults(db)
        row = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    for field in ("factory_name", "industry", "product_type", "template_key", "wage_mode", "note"):
        value = getattr(payload, field)
        if value is not None:
            setattr(row, field, value.strip() if isinstance(value, str) else value)
    if payload.terminology is not None:
        terms = dict(DEFAULT_TERMINOLOGY)
        terms.update({k: str(v) for k, v in payload.terminology.items() if k in DEFAULT_TERMINOLOGY and v})
        row.terminology = _dumps(terms)
    db.commit()
    db.refresh(row)
    return _profile_payload(row)


@router.get("/templates")
def list_templates(db: Session = Depends(get_db), _: User = Depends(current_user)):
    rows = db.query(ProcessTemplate).order_by(ProcessTemplate.is_builtin.desc(), ProcessTemplate.id).all()
    return [_template_payload(r) for r in rows]


class TemplateIn(BaseModel):
    name: str
    industry: str | None = "自定义"
    description: str | None = None
    steps: list[dict]


@router.post("/templates", status_code=201)
def create_template(payload: TemplateIn, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    _require_admin(actor)
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="模板名称不能为空")
    steps = []
    for i, s in enumerate(payload.steps or []):
        step_name = str(s.get("name") or "").strip()
        if not step_name:
            continue
        steps.append({
            "seq": int(s.get("seq") or i + 1),
            "name": step_name,
            "work_hours": float(s.get("work_hours") or 0),
        })
    if not steps:
        raise HTTPException(status_code=400, detail="至少需要一道有效工序")
    key = f"custom-{int(now().timestamp())}"
    row = ProcessTemplate(
        key=key, name=name, industry=payload.industry or "自定义",
        description=payload.description, steps=_dumps(steps), is_builtin=0, status="启用",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _template_payload(row)


@router.delete("/templates/{template_id}")
def delete_template(template_id: int, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    _require_admin(actor)
    row = db.query(ProcessTemplate).filter(ProcessTemplate.id == template_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="模板不存在")
    if row.is_builtin:
        raise HTTPException(status_code=400, detail="内置模板不能删除")
    db.delete(row)
    db.commit()
    return {"message": "已删除"}


class ApplyIn(BaseModel):
    template_id: int
    product_ids: list[int] | None = None
    replace: bool = False


@router.post("/apply-template")
def apply_template(payload: ApplyIn, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    """把工序模板写成产品工艺路线；默认跳过已有启用路线，避免覆盖工厂现有数据。"""
    _require_admin(actor)
    tpl = db.query(ProcessTemplate).filter(ProcessTemplate.id == payload.template_id).first()
    if not tpl:
        raise HTTPException(status_code=404, detail="模板不存在")
    steps = _loads(tpl.steps, [])
    if not steps:
        raise HTTPException(status_code=400, detail="模板没有工序")
    query = db.query(Product)
    if payload.product_ids:
        query = query.filter(Product.id.in_(payload.product_ids))
    products = query.order_by(Product.id).all()
    if not products:
        raise HTTPException(status_code=400, detail="没有可套用的产品，请先录入商品")

    applied, skipped = [], []
    for product in products:
        existing = db.query(Routing).filter(
            Routing.product_id == product.id, Routing.status == "启用"
        ).order_by(Routing.id.desc()).first()
        if existing and not payload.replace:
            skipped.append(product.name)
            continue
        if existing and payload.replace:
            existing.status = "停用"
            existing.note = (existing.note or "") + " [被模板替换]"
        routing = Routing(
            product_id=product.id, version="模板-v1", status="启用",
            note=f"由工序模板「{tpl.name}」生成",
        )
        db.add(routing)
        db.flush()
        for i, step in enumerate(steps):
            db.add(RoutingStep(
                routing_id=routing.id,
                seq=int(step.get("seq") or i + 1),
                name=step.get("name") or f"工序{i + 1}",
                work_hours=float(step.get("work_hours") or 0),
            ))
        applied.append(product.name)
    profile = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    if profile:
        profile.template_key = tpl.key or profile.template_key
    db.commit()
    return {
        "applied_count": len(applied), "skipped_count": len(skipped),
        "applied": applied, "skipped": skipped,
        "message": f"已为 {len(applied)} 个产品套用「{tpl.name}」" + (f"，跳过 {len(skipped)} 个已有工艺的产品" if skipped else ""),
    }


@router.get("/overview")
def overview(db: Session = Depends(get_db), _: User = Depends(current_user)):
    """配置完成度，告诉用户还差什么，不强迫一次性填完。"""
    profile = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    if not profile:
        ensure_factory_defaults(db)
        profile = db.query(FactoryProfile).filter(FactoryProfile.id == 1).first()
    product_count = db.query(Product).count()
    routing_count = db.query(Routing).filter(Routing.status == "启用").count()
    rate_rows = db.query(SystemConfig).filter(SystemConfig.key.in_(["labor_rate", "machine_rate", "overhead_rate"])).all()
    rates_ready = any(float(r.value or 0) > 0 for r in rate_rows if str(r.value).replace(".", "", 1).isdigit())
    checklist = [
        {"key": "profile", "label": "工厂档案", "done": bool(profile.factory_name and profile.factory_name != "示例工厂"),
         "hint": "填写工厂名称和主要产品", "to": "/factory"},
        {"key": "products", "label": "产品资料", "done": product_count > 0,
         "hint": "至少录入 1 个产品", "to": "/products"},
        {"key": "process", "label": "工序工艺", "done": routing_count > 0,
         "hint": "套用一套工序模板", "to": "/factory"},
        {"key": "cost", "label": "计费参数", "done": rates_ready,
         "hint": "设置人工/机台费率或制造费用比例", "to": "/settings"},
    ]
    return {
        "profile": _profile_payload(profile),
        "product_count": product_count,
        "routing_count": routing_count,
        "template_count": db.query(ProcessTemplate).count(),
        "checklist": checklist,
        "done_count": sum(1 for c in checklist if c["done"]),
    }
