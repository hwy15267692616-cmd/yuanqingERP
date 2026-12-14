"""工艺路线接口：带工序明细的工艺版本创建与详情。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import Routing, RoutingStep, Product
from app.schemas import RoutingWithStepsIn

router = APIRouter(prefix="/api/v1/routings", tags=["工艺路线"])


@router.post("/with-steps", status_code=201)
def create_routing(payload: RoutingWithStepsIn, db: Session = Depends(get_db)):
    if not payload.steps:
        raise HTTPException(status_code=400, detail="工艺路线至少一道工序")
    if not db.query(Product).filter(Product.id == payload.product_id).first():
        raise HTTPException(status_code=404, detail="产品不存在")
    for s in payload.steps:
        if float(s.work_hours or 0) < 0 or float(s.piece_rate or 0) < 0:
            raise HTTPException(status_code=400, detail="标准工时与单件工价不能为负数")
    routing = Routing(
        product_id=payload.product_id, version=payload.version or "v1",
        status=payload.status or "启用", note=payload.note,
    )
    db.add(routing)
    db.flush()
    for i, step in enumerate(payload.steps):
        db.add(RoutingStep(
            routing_id=routing.id, seq=step.seq or (i + 1), name=step.name.strip(),
            work_hours=float(step.work_hours or 0.0),
            piece_rate=float(step.piece_rate or 0.0),
            note=step.note,
        ))
    db.commit()
    db.refresh(routing)
    return _detail(db, routing)


@router.put("/{routing_id}/with-steps")
def update_routing(routing_id: int, payload: RoutingWithStepsIn, db: Session = Depends(get_db)):
    routing = db.query(Routing).filter(Routing.id == routing_id).first()
    if not routing:
        raise HTTPException(status_code=404, detail="工艺路线不存在")
    if not payload.steps:
        raise HTTPException(status_code=400, detail="工艺路线至少一道工序")
    for s in payload.steps:
        if float(s.work_hours or 0) < 0 or float(s.piece_rate or 0) < 0:
            raise HTTPException(status_code=400, detail="标准工时与单件工价不能为负数")
    routing.product_id = payload.product_id
    routing.version = payload.version or routing.version
    routing.status = payload.status or routing.status
    routing.note = payload.note
    db.query(RoutingStep).filter(RoutingStep.routing_id == routing.id).delete()
    db.flush()
    for i, step in enumerate(payload.steps):
        db.add(RoutingStep(
            routing_id=routing.id, seq=step.seq or (i + 1), name=step.name.strip(),
            work_hours=float(step.work_hours or 0.0),
            piece_rate=float(step.piece_rate or 0.0),
            note=step.note,
        ))
    db.commit()
    db.refresh(routing)
    return _detail(db, routing)


@router.get("/{routing_id}/detail")
def routing_detail(routing_id: int, db: Session = Depends(get_db)):
    routing = db.query(Routing).filter(Routing.id == routing_id).first()
    if not routing:
        raise HTTPException(status_code=404, detail="工艺路线不存在")
    return _detail(db, routing)


def _detail(db: Session, routing: Routing):
    product = db.query(Product).filter(Product.id == routing.product_id).first()
    steps = db.query(RoutingStep).filter(RoutingStep.routing_id == routing.id).order_by(RoutingStep.seq, RoutingStep.id).all()
    return {
        "id": routing.id,
        "product_id": routing.product_id,
        "product_name": product.name if product else f"#{routing.product_id}",
        "sku": product.sku if product else "",
        "version": routing.version,
        "status": routing.status,
        "note": routing.note,
        "steps": [
            {
                "id": s.id,
                "seq": s.seq,
                "name": s.name,
                "work_hours": round(float(s.work_hours or 0), 4),
                "piece_rate": round(float(s.piece_rate or 0), 4),
                "note": s.note,
            }
            for s in steps
        ],
        "total_hours": round(sum(float(s.work_hours or 0) for s in steps), 2),
        "total_piece_rate": round(sum(float(s.piece_rate or 0) for s in steps), 2),
    }
