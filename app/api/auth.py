"""ERP 认证与权限：登录、会话、角色权限。

密码用标准库 hashlib.pbkdf2_hmac 加盐哈希；会话用 HMAC 签名的 token，
不依赖额外库。token 放在 localStorage，前端每次请求带 Authorization: Bearer。
"""
from app.timeutil import now
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from app.db.base import get_db
from app.models import User

router = APIRouter(prefix="/auth", tags=["认证"])

# 会话密钥：生产环境应从环境变量注入
SECRET = os.environ.get("YQ_ERP_SECRET", "yq-erp-local-demo-secret-change-me")
TOKEN_TTL = 7 * 24 * 3600  # 7 天

# 角色 → 允许的模块路径前缀
ROLE_PERMISSIONS = {
    "管理员": ["*"],
    "销售": ["/", "/reports", "/customers", "/customer-board", "/customer-followups", "/lead-import", "/sales-orders", "/deliveries", "/collections", "/products", "/inventory",
             "/inventory-txns", "/finance", "/payments", "/outsources"],
    "生产": ["/", "/reports", "/products", "/inventory", "/inventory-txns", "/bom",
             "/routings", "/mrp", "/work-orders", "/work-order-finish", "/work-logs", "/piecework", "/mobile-report", "/quality",
             "/outsources", "/cost", "/equipment", "/molds", "/scheduling",
             "/mobile-issue", "/mobile-quality"],
    "财务": ["/", "/reports", "/customers", "/customer-board", "/customer-followups", "/suppliers", "/sales-orders", "/purchase-orders",
             "/finance", "/payments", "/deliveries", "/collections", "/products", "/inventory", "/inventory-txns", "/piecework"],
}


# API 路径段 → 前端权限模块。用于后端真正执行角色校验。
# 未列出的路径段默认拒绝（管理员除外），避免新增接口被意外放开。
API_MODULE_MAP = {
    "dashboard": "/",
    "health": "/",
    "customers": "/customers",
    "customer-board": "/customer-board",
    "follow-ups": "/customer-followups",
    "lead-import": "/lead-import",
    "integration": "/lead-import",
    "sales-orders": "/sales-orders",
    "deliveries": "/deliveries",
    "collections": "/collections",
    "finance": "/finance",
    "payments": "/payments",
    "purchase-orders": "/purchase-orders",
    "suppliers": "/suppliers",
    "products": "/products",
    "inventory": "/inventory",
    "inventory-txns": "/inventory-txns",
    "bom-items": "/bom",
    "routings": "/routings",
    "mrp": "/mrp",
    "work-orders": "/work-orders",
    "work-logs": "/work-logs",
    "piecework": "/piecework",
    "quality-checks": "/quality",
    "outsources": "/outsources",
    "cost-records": "/cost",
    "equipment": "/equipment",
    "molds": "/molds",
    "scheduling": "/scheduling",
    "reports": "/reports",
    "settings": "/settings",
    "system": "/settings",
    "factory": "/factory",
    "excel": "/reports",  # 导出导入按报表权限，导出的数据受各资源接口二次约束
}
# mobile 子路径按第二个路径段细分
MOBILE_MODULE_MAP = {
    "material-issue": "/mobile-issue",
    "quality-checks": "/mobile-quality",
    "work-logs": "/mobile-report",
    "work-orders": "/mobile-report",
}


def required_module_for_api(path: str) -> Optional[str]:
    """把 /api/v1/xxx/... 映射到前端权限模块路径；无法映射返回 None（拒绝）。"""
    if not path.startswith("/api/v1/"):
        return None  # 非业务接口由其它规则处理
    rest = path[len("/api/v1/"):].strip("/")
    if not rest:
        return None
    parts = rest.split("/")
    first = parts[0]
    if first == "mobile":
        if len(parts) < 2:
            return None
        sub = parts[1]
        # 领料/质检按工单号查明细的接口，按实际使用页面鉴权，不要一律按手机报工放行
        if sub == "work-orders" and len(parts) >= 4:
            if parts[3] == "materials":
                return "/mobile-issue"
            if parts[3] == "quality-checks":
                return "/mobile-quality"
        return MOBILE_MODULE_MAP.get(sub)
    if first == "excel":
        # Excel 按「操作的资源」鉴权，不能让有报表权限的角色顺手导出/导入客户名单
        if len(parts) >= 3 and parts[1] in ("template", "import", "export"):
            return API_MODULE_MAP.get(parts[2])
        if len(parts) >= 3 and parts[1] == "export-orders":
            if parts[2] == "sales":
                return "/sales-orders"
            if parts[2] == "purchase":
                return "/purchase-orders"
            return None
        return None
    if first == "print":
        if len(parts) >= 2 and parts[1] == "delivery-note":
            return "/sales-orders"
        if len(parts) >= 2 and parts[1] == "work-order":
            return "/work-orders"
        return None
    if first == "piecework":
        if len(parts) >= 2 and parts[1] in ("workers", "batch-log"):
            return "/work-logs"
        return "/piecework"
    if first == "work-orders":
        if len(parts) >= 2 and parts[1] == "stock-summary":
            return "/work-order-finish"
        if len(parts) >= 3 and parts[2] in ("stock-status", "finish-to-stock"):
            return "/work-order-finish"
        if len(parts) >= 3 and parts[2] == "calculate-cost":
            return "/cost"
    return API_MODULE_MAP.get(first)


def role_can_access(role: str, module: Optional[str]) -> bool:
    """判断角色是否能访问某模块。管理员全部放行；module 为 None 则拒绝。"""
    perms = ROLE_PERMISSIONS.get(role)
    if not perms:
        return False
    if "*" in perms:
        return True
    if module is None:
        return False
    # 精确匹配或以模块为前缀（如 / 前缀覆盖子路径）
    for p in perms:
        if p == module or (p == "/" and module == "/"):
            return True
    return False


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120000)
    return base64.b64encode(salt).decode() + ":" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_b64, dk_b64 = stored.split(":", 1)
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120000)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def make_token(user_id: int, role: str) -> str:
    payload = {"uid": user_id, "role": role, "exp": int(time.time()) + TOKEN_TTL}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig


def parse_token(token: str) -> Optional[dict]:
    try:
        body, sig = token.rsplit(".", 1)
        expected = hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def current_user(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> User:
    """从 Authorization 头解析当前用户。"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")
    payload = parse_token(authorization[7:])
    if not payload:
        raise HTTPException(status_code=401, detail="会话已过期，请重新登录")
    user = db.query(User).filter(User.id == payload.get("uid")).first()
    if not user or user.status != "启用":
        raise HTTPException(status_code=401, detail="账号不可用")
    return user


@router.post("/login")
def login(payload: dict, db: Session = Depends(get_db)):
    username = str(payload.get("username", "")).strip()
    password = str(payload.get("password", ""))
    user = db.query(User).filter(User.username == username).first()
    if not user or not verify_password(password, user.password_hash):
        raise HTTPException(status_code=401, detail="账号或密码错误")
    if user.status != "启用":
        raise HTTPException(status_code=403, detail="账号已停用")
    from datetime import datetime
    user.last_login_at = now()
    db.commit()
    return {
        "token": make_token(user.id, user.role),
        "user": {"id": user.id, "username": user.username, "name": user.name or user.username, "role": user.role},
        "permissions": ROLE_PERMISSIONS.get(user.role, ["/"]),
    }


@router.get("/me")
def me(user: User = Depends(current_user)):
    return {
        "user": {"id": user.id, "username": user.username, "name": user.name or user.username, "role": user.role},
        "permissions": ROLE_PERMISSIONS.get(user.role, ["/"]),
    }


@router.post("/logout")
def logout():
    # 无状态 token，前端删除本地 token 即可
    return {"message": "已退出登录"}


@router.get("/users")
def list_users(db: Session = Depends(get_db), actor: User = Depends(current_user)):
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可查看账号列表")
    users = db.query(User).order_by(User.id).all()
    return [{"id": u.id, "username": u.username, "name": u.name, "role": u.role,
             "status": u.status, "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None} for u in users]


@router.post("/users")
def create_user(payload: dict, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可创建账号")
    username = str(payload.get("username", "")).strip()
    password = str(payload.get("password", ""))
    if not username or not password:
        raise HTTPException(status_code=400, detail="账号和密码不能为空")
    if db.query(User).filter(User.username == username).first():
        raise HTTPException(status_code=400, detail="账号已存在")
    role = payload.get("role", "销售")
    if role not in ROLE_PERMISSIONS:
        raise HTTPException(status_code=400, detail="角色无效")
    user = User(username=username, password_hash=hash_password(password),
                name=payload.get("name") or username, role=role, status="启用")
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"id": user.id, "username": user.username, "name": user.name, "role": user.role, "status": user.status}


@router.post("/change-password")
def change_password(payload: dict, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    old_pwd = str(payload.get("old_password", ""))
    new_pwd = str(payload.get("new_password", ""))
    if not old_pwd or not new_pwd:
        raise HTTPException(status_code=400, detail="请填写原密码和新密码")
    if len(new_pwd) < 6:
        raise HTTPException(status_code=400, detail="新密码长度不能少于 6 位")
    if not verify_password(old_pwd, actor.password_hash):
        raise HTTPException(status_code=400, detail="原密码不正确")
    actor.password_hash = hash_password(new_pwd)
    db.commit()
    return {"message": "密码已修改"}


@router.put("/users/{user_id}")
def update_user(user_id: int, payload: dict, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可修改账号")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="账号不存在")
    if "name" in payload and payload["name"] is not None:
        user.name = str(payload["name"]).strip() or user.username
    if "role" in payload and payload["role"] is not None:
        role = str(payload["role"])
        if role not in ROLE_PERMISSIONS:
            raise HTTPException(status_code=400, detail="角色无效")
        if user.id == actor.id and role != "管理员":
            raise HTTPException(status_code=400, detail="不能把当前登录管理员改为其它角色")
        user.role = role
    if "status" in payload and payload["status"] is not None:
        st = str(payload["status"])
        if st not in ("启用", "停用"):
            raise HTTPException(status_code=400, detail="状态必须是「启用」或「停用」")
        if user.id == actor.id and st != "启用":
            raise HTTPException(status_code=400, detail="不能停用当前登录账号")
        user.status = st
    if payload.get("password"):
        pwd = str(payload["password"])
        if len(pwd) < 6:
            raise HTTPException(status_code=400, detail="新密码长度不能少于 6 位")
        user.password_hash = hash_password(pwd)
    db.commit()
    db.refresh(user)
    return {"id": user.id, "username": user.username, "name": user.name, "role": user.role, "status": user.status}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, db: Session = Depends(get_db), actor: User = Depends(current_user)):
    if actor.role != "管理员":
        raise HTTPException(status_code=403, detail="仅管理员可删除账号")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="账号不存在")
    if user.id == actor.id:
        raise HTTPException(status_code=400, detail="不能删除当前登录账号")
    db.delete(user)
    db.commit()
    return {"message": "已删除"}
