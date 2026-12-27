"""站内直出页（挑战页 / 拦截页 / 限流页 / 下线页）的公共小工具。"""
from __future__ import annotations


def format_duration(seconds) -> str:
    """把秒数写成「X 秒 / X 分 Y 秒 / X 小时 Y 分钟」（与前端 gate/format.ts 同口径）。"""
    total = max(0, int(seconds or 0))
    if total < 60:
        return f"{total} 秒"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒" if sec else f"{minutes} 分钟"
    hours, rest_min = divmod(minutes, 60)
    return f"{hours} 小时 {rest_min} 分钟" if rest_min else f"{hours} 小时"


def wait_text(seconds) -> str:
    """无 JS 时的倒计时兜底文案（例如「约 3 分 20 秒后」）。"""
    if not seconds:
        return "请稍后再试"
    return f"约 {format_duration(seconds)}后"
