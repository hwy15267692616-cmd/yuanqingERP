"""客户跟进：通用 CRUD + 到期提醒汇总。

提醒口径：
- 逾期：next_date < 今天 且 status=待跟进
- 今日到期：next_date 是今天 且 status=待跟进
- 即将到期：今天 < next_date <= 今天+7天 且 status=待跟进
"""
from datetime import datetime, timedelta, date

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import FollowUp, Customer

router = APIRouter(prefix="/api/v1/follow-ups", tags=["客户跟进"])


def _iso(dt):
    return dt.strftime("%Y-%m-%d") if dt else None


def _days_until(dt, today: date) -> int:
    if not dt:
        return 9999
    d = dt.date() if isinstance(dt, datetime) else dt
    return (d - today).days


@router.get("/reminders")
def reminders(db: Session = Depends(get_db)):
    """到期提醒汇总：逾期/今日/7天内到期的待跟进记录。"""
    today = date.today()
    rows = db.query(FollowUp).filter(FollowUp.status == "待跟进", FollowUp.next_date.isnot(None)).all()
    customers = {c.id: c.name for c in db.query(Customer).all()}

    overdue, today_due, upcoming = [], [], []
    for f in rows:
        days = _days_until(f.next_date, today)
        item = {
            "id": f.id,
            "customer_id": f.customer_id,
            "customer_name": customers.get(f.customer_id, f"#{f.customer_id}"),
            "method": f.method or "",
            "content": f.content or "",
            "next_date": _iso(f.next_date),
            "days": days,
            "owner": f.owner or "",
        }
        if days < 0:
            overdue.append(item)
        elif days == 0:
            today_due.append(item)
        elif days <= 7:
            upcoming.append(item)

    overdue.sort(key=lambda x: x["next_date"])
    upcoming.sort(key=lambda x: x["next_date"])
    return {
        "overdue": overdue,
        "today": today_due,
        "upcoming": upcoming,
        "counts": {
            "overdue": len(overdue), "today": len(today_due), "upcoming": len(upcoming),
            "need_attention": len(overdue) + len(today_due),
        },
    }


@router.post("/{item_id}/complete")
def complete(item_id: int, db: Session = Depends(get_db)):
    """把一条跟进标记为已完成。"""
    f = db.query(FollowUp).filter(FollowUp.id == item_id).first()
    if not f:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="跟进记录不存在")
    f.status = "已完成"
    db.commit()
    return {"message": "已标记完成"}
