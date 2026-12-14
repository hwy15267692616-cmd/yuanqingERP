"""统一时间源：本机时间。

工厂在国内本地单机使用，所有单据默认时间用本机时间，
避免 datetime.utcnow() 导致显示比实际早 8 小时、早上 8 点前日期跳到前一天。
"""
from datetime import datetime


def now() -> datetime:
    return datetime.now()
