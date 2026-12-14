import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

# 默认沿用开发路径；一键安装包通过 ERP_DATA_DIR 指向包内 data 目录。
_data_dir = os.environ.get("ERP_DATA_DIR")
if _data_dir:
    _dir_path = Path(_data_dir).resolve()
    _dir_path.mkdir(parents=True, exist_ok=True)
    DATA_FILE = _dir_path / "erp.db"
    # 安装包 data 目录的上一级是安装包根目录；.selfcheck 测试目录则在自身内部隔离备份
    BACKUP_DIR = (_dir_path.parent / "backups") if _dir_path.name.lower() == "data" else (_dir_path / "backups")
    DATABASE_URL = "sqlite:///" + str(DATA_FILE).replace("\\", "/")
else:
    _project_root = Path(__file__).resolve().parents[3]
    DATA_FILE = _project_root / "erp.db"
    BACKUP_DIR = _project_root / "backups"
    DATABASE_URL = "sqlite:///" + str(DATA_FILE).replace("\\", "/")

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def ensure_schema_upgrades():
    """平滑升级旧版 SQLite 表结构：仅增量补充缺失列，绝不清空或改动历史数据。"""
    from sqlalchemy import text
    alter_specs = [
        ("routing_steps", "piece_rate", "FLOAT DEFAULT 0.0"),
        ("work_logs", "piece_rate", "FLOAT DEFAULT 0.0"),
        ("work_logs", "piece_amount", "FLOAT DEFAULT 0.0"),
    ]
    with engine.begin() as conn:
        for table, col, col_def in alter_specs:
            rows = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
            if not rows:
                continue
            existing_cols = {r[1] for r in rows}
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
