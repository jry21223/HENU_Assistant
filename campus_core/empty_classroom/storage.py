"""空教室缓存存储模块。

管理 data/shared/empty_classroom_cache/ 下的缓存文件读写。

目录结构：
    schedule_html/<term>/<campus>/<building>.html
    parsed_schedule/<term>/<campus>/<building>.json
    query_cache/<hash>.json
    locks/<term>_<campus>_<building>.lock

安全约束：缓存内容不得包含 Cookie、JSESSIONID、CASTGC、密码等敏感字段。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..storage_paths import ensure_dir, get_empty_classroom_cache_dir

# 敏感字段黑名单（写入前检查并剔除）
_SENSITIVE_KEYWORDS = tuple(s.upper() for s in ("CASTGC", "JSESSIONID", "cookie", "password", "token", "TGC", "bearer"))
_VALUE_SENSITIVE = ("castgc", "jsessionid", "bearer")
_PARSED_CACHE_LOCK = threading.Lock()
_PARSED_CACHE_MAX = 64
_PARSED_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}


def _cache_dir(*, create: bool = True) -> Path:
    path = get_empty_classroom_cache_dir()
    return ensure_dir(path) if create else path


def _schedule_html_dir(*, create: bool = True) -> Path:
    path = _cache_dir(create=create) / "schedule_html"
    return ensure_dir(path) if create else path


def _parsed_schedule_dir(*, create: bool = True) -> Path:
    path = _cache_dir(create=create) / "parsed_schedule"
    return ensure_dir(path) if create else path


def _query_cache_dir(*, create: bool = True) -> Path:
    path = _cache_dir(create=create) / "query_cache"
    return ensure_dir(path) if create else path


def _locks_dir() -> Path:
    return ensure_dir(_cache_dir(create=True) / "locks")


def _sanitize(data: dict[str, Any]) -> dict[str, Any]:
    """剔除敏感字段。递归检查 dict 的 key，剔除含敏感关键词的字段。"""

    def _clean(d: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for k, v in d.items():
            # 检查 key 是否敏感
            key_upper = k.upper()
            if any(s in key_upper for s in _SENSITIVE_KEYWORDS):
                continue
            if isinstance(v, dict):
                result[k] = _clean(v)
            elif isinstance(v, list):
                result[k] = [
                    _clean(item) if isinstance(item, dict) else item for item in v
                ]
            else:
                # 检查字符串值是否像 Cookie
                if isinstance(v, str):
                    val_lower = v.lower()
                    if any(s in val_lower for s in _VALUE_SENSITIVE):
                        continue
                result[k] = v
        return result

    return _clean(data)


def _term_path_segment(term_code: str) -> str:
    """将学期代码转为安全的路径段。"""
    return term_code.replace("/", "_").replace("\\", "_").replace(",", "_")


def _schedule_html_path(term_code: str, campus_code: str, building_code: str, *, create: bool = True) -> Path:
    return (
        _schedule_html_dir(create=create)
        / _term_path_segment(term_code)
        / campus_code
        / f"{building_code}.html"
    )


def _parsed_schedule_path(term_code: str, campus_code: str, building_code: str, *, create: bool = True) -> Path:
    return (
        _parsed_schedule_dir(create=create)
        / _term_path_segment(term_code)
        / campus_code
        / f"{building_code}.json"
    )


def _query_cache_path(query_hash: str, *, create: bool = True) -> Path:
    return _query_cache_dir(create=create) / f"{query_hash}.json"


def _compute_query_hash(**params: Any) -> str:
    """计算查询参数的哈希值作为缓存键。"""
    raw = json.dumps(params, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ── HTML 缓存 ──────────────────────────────────────────────


def save_schedule_html(
    html_text: str,
    term_code: str,
    campus_code: str,
    building_code: str,
) -> Path:
    """保存原始 HTML 到缓存。"""
    path = _schedule_html_path(term_code, campus_code, building_code)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html_text, encoding="utf-8")
    return path


def load_schedule_html(
    term_code: str,
    campus_code: str,
    building_code: str,
) -> str:
    """读取缓存的原始 HTML。"""
    path = _schedule_html_path(term_code, campus_code, building_code, create=False)
    if path.exists():
        return path.read_text(encoding="utf-8")
    return ""


def get_schedule_html_age(
    term_code: str,
    campus_code: str,
    building_code: str,
) -> float:
    """获取 HTML 缓存文件的年龄（秒）。不存在返回无限大。"""
    path = _schedule_html_path(term_code, campus_code, building_code, create=False)
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return float("inf")


# ── 解析后课表缓存 ─────────────────────────────────────────


def save_parsed_schedule(
    data: dict[str, Any],
    term_code: str,
    campus_code: str,
    building_code: str,
) -> Path:
    """保存解析后的课表 JSON 到缓存（自动脱敏）。"""
    path = _parsed_schedule_path(term_code, campus_code, building_code, create=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = _sanitize(data)
    with _PARSED_CACHE_LOCK:
        _PARSED_CACHE.pop(str(path.resolve()), None)
    path.write_text(json.dumps(clean, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return path


def load_parsed_schedule(
    term_code: str,
    campus_code: str,
    building_code: str,
) -> dict[str, Any]:
    """读取缓存的解析后课表。"""
    path = _parsed_schedule_path(term_code, campus_code, building_code, create=False)
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = str(path.resolve())
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _PARSED_CACHE_LOCK:
        cached = _PARSED_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    with _PARSED_CACHE_LOCK:
        if len(_PARSED_CACHE) >= _PARSED_CACHE_MAX and key not in _PARSED_CACHE:
            _PARSED_CACHE.pop(next(iter(_PARSED_CACHE)), None)
        _PARSED_CACHE[key] = (sig, data)
    return data


def get_parsed_schedule_age(
    term_code: str,
    campus_code: str,
    building_code: str,
) -> float:
    """获取解析后课表缓存的年龄（秒）。"""
    path = _parsed_schedule_path(term_code, campus_code, building_code, create=False)
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return float("inf")


# ── 查询结果缓存 ───────────────────────────────────────────


def save_query_cache(query_hash: str, data: dict[str, Any]) -> Path:
    """保存查询结果到缓存。"""
    path = _query_cache_path(query_hash, create=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = _sanitize(data)
    clean["_cached_at"] = datetime.now().isoformat()
    path.write_text(json.dumps(clean, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return path


def load_query_cache(query_hash: str, ttl_seconds: int = 300) -> dict[str, Any] | None:
    """读取查询结果缓存。TTL 过期返回 None。"""
    path = _query_cache_path(query_hash, create=False)
    try:
        st = os.stat(path)
    except OSError:
        return None

    age = time.time() - st.st_mtime
    if age > ttl_seconds:
        return None

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def get_query_cache_age(query_hash: str) -> float:
    """获取查询缓存年龄（秒）。"""
    path = _query_cache_path(query_hash, create=False)
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return float("inf")


# ── 锁目录 ─────────────────────────────────────────────────


def get_locks_dir() -> Path:
    """获取锁文件目录。"""
    return _locks_dir()


# ── 工具函数 ───────────────────────────────────────────────


def compute_query_hash(
    term_code: str,
    week: int,
    day_of_week: int,
    period: int,
    campus_code: str = "",
    building_code: str = "",
    type_code: str = "",
    min_capacity: int = 0,
    keyword: str = "",
) -> str:
    """计算查询参数的哈希值。"""
    return _compute_query_hash(
        term_code=term_code,
        week=week,
        day_of_week=day_of_week,
        period=period,
        campus_code=campus_code,
        building_code=building_code,
        type_code=type_code,
        min_capacity=min_capacity,
        keyword=keyword,
    )


def format_iso(ts: float | None = None) -> str:
    """格式化为 ISO 时间字符串。"""
    if ts is None:
        ts = time.time()
    return datetime.fromtimestamp(ts).isoformat()
