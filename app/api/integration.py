"""跨系统流转：把「远擎 AI 获客」导出的企业数据导入 ERP 成为客户。

两个系统数据库独立（获客=PostgreSQL，ERP=SQLite），这里通过标准 JSON 桥接：
获客侧导出企业 JSON → ERP 侧预览 diff → 勾选导入，并记录来源，可追溯。
"""
from datetime import datetime
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import Customer

router = APIRouter(prefix="/integration", tags=["跨系统流转"])

# 获客字段 → ERP 客户字段
FIELD_MAP = {
    "business_name": "name", "name": "name",
    "contact": "contact", "contact_name": "contact",
    "phone": "phone",
    "province": "address", "city": "address", "district": "address", "address": "address",
}


def _to_customer(item: dict) -> dict:
    """把获客企业记录映射成 ERP 客户字段。"""
    out: dict = {}
    addr_parts = []
    for src, dst in FIELD_MAP.items():
        v = item.get(src)
        if v is None or str(v).strip() == "":
            continue
        if dst == "address":
            addr_parts.append(str(v).strip())
        elif dst not in out:
            out[dst] = str(v).strip()
    if addr_parts:
        out["address"] = "".join(dict.fromkeys(addr_parts))  # 去重保序拼接
    out["level"] = "普通"
    out["status"] = "活跃"
    return out


@router.post("/yq-lead/preview")
def preview(items: List[dict], db: Session = Depends(get_db)):
    """预览：接收获客企业数组，映射成 ERP 客户，标出与现有客户是否重复。"""
    existing = {c.name.strip(): c for c in db.query(Customer).all()}
    result = []
    for item in items:
        mapped = _to_customer(item)
        name = mapped.get("name", "")
        if not name:
            continue
        dup = existing.get(name)
        result.append({
            "source_id": item.get("id") or item.get("record_id"),
            "mapped": mapped,
            "duplicate": bool(dup),
            "existing_id": dup.id if dup else None,
            "raw": {k: item.get(k) for k in ("business_name", "phone", "city", "industry") if item.get(k)},
        })
    return {"total": len(items), "preview": result}


@router.post("/yq-lead/import")
def import_customers(payload: dict, db: Session = Depends(get_db)):
    """导入：payload = {"items": [企业dict...], "skip_duplicates": true}。
    来源记录在客户 address 前缀标注 [获客导入]，便于追溯。"""
    items = payload.get("items") or []
    skip_dup = payload.get("skip_duplicates", True)
    existing = {c.name.strip() for c in db.query(Customer).all()}
    created, skipped = 0, 0
    for item in items:
        mapped = _to_customer(item)
        name = mapped.get("name", "")
        if not name:
            skipped += 1
            continue
        if skip_dup and name in existing:
            skipped += 1
            continue
        addr = mapped.get("address", "")
        mapped["address"] = f"[获客导入]{addr}" if addr else "[获客导入]"
        db.add(Customer(**mapped))
        existing.add(name)
        created += 1
    db.commit()
    return {"created": created, "skipped": skipped, "total": len(items)}
