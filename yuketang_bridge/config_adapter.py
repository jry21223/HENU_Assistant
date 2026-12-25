"""Translate henu_plugin.yuketang_config format to thuhollow2/yuketang config.json.

Activates upstream non-locked features:
- lesson: autoLocationCheckin, autoReadAnnouncements, useAI,
  autoOnlineLearning, autoSubmitAnswers, notifySlideChanges
- exam: useAI, autoSubmitAnswers, isMaster, isSlave, classroomWhiteList
- other: classroomCodeList
- optional send.services (wechat / dingtalk / feishu) and llm.models loaded
  from operator-owned local JSON (never committed or logged).

Always emits complete top-level sections required by thuhollow2/yuketang
(yuketang, send, llm, util). Repository policy keeps sendSlides (ppt) and
sendPaper (paper) strictly False.
"""
from __future__ import annotations

from typing import Any

SECRET_KEYS = {"apiKey", "apiToken", "secret", "appSecret", "accessToken", "token"}


def upstream_user_name(openid: str) -> str:
    return f"henu-{openid[-8:]}" if openid else "henu-user"


def to_upstream_user(
    openid: str,
    plugin_config: dict[str, Any],
    *,
    service_names: list[str] | None = None,
    enable_online_learning: bool = True,
    enable_read_announcements: bool = True,
    enable_notify_slide_changes: bool = True,
) -> dict[str, Any]:
    """Map one sanitized plugin user config to one upstream yuketang.users[] entry."""
    lesson = plugin_config.get("lesson") if isinstance(plugin_config.get("lesson"), dict) else {}
    exam = plugin_config.get("exam") if isinstance(plugin_config.get("exam"), dict) else {}
    other = plugin_config.get("other") if isinstance(plugin_config.get("other"), dict) else {}
    credentials = plugin_config.get("credentials") if isinstance(plugin_config.get("credentials"), dict) else {}

    def _flag(mapping: dict[str, Any], key: str, default: bool) -> bool:
        val = mapping.get(key)
        return val if type(val) is bool else default

    return {
        "name": upstream_user_name(openid),
        "enabled": bool(plugin_config.get("enabled", False)),
        "domain": str(plugin_config.get("domain") or "www.yuketang.cn"),
        "lesson": {
            "classroomWhiteList": list(lesson.get("classroomWhiteList") or []),
            "classroomBlackList": list(lesson.get("classroomBlackList") or []),
            "classroomStartTimeDict": dict(lesson.get("classroomStartTimeDict") or {}),
            "autoLocationCheckin": _flag(lesson, "autoEnter", True),
            "autoReadAnnouncements": _flag(lesson, "autoReadAnnouncements", enable_read_announcements),
            "useAI": _flag(lesson, "llm", True),
            "autoOnlineLearning": _flag(lesson, "autoOnlineLearning", enable_online_learning),
            "autoSubmitAnswers": _flag(lesson, "an", True),
            # Locked by repository policy (ppt / paper stay False).
            "sendSlides": False,
            "notifySlideChanges": _flag(lesson, "notifySlideChanges", enable_notify_slide_changes),
        },
        "exam": {
            "classroomWhiteList": list(exam.get("classroomWhiteList") or []),
            "useAI": _flag(exam, "llm", False),
            "autoSubmitAnswers": _flag(exam, "an", False),
            "sendPaper": False,
            "isMaster": _flag(exam, "isMaster", False),
            "isSlave": _flag(exam, "isSlave", False),
            "x_access_token": str(credentials.get("x_access_token") or ""),
        },
        "other": {
            "classroomCodeList": list(other.get("classroomCodeList") or []),
        },
        "services": list(service_names) if service_names else [],
    }


def build_upstream_config(
    configs_by_openid: dict[str, dict[str, Any]],
    *,
    timeout: int = 30,
    extras: dict[str, Any] | None = None,
) -> dict[str, Any]:
    extras = extras if isinstance(extras, dict) else {}
    send_cfg = extras.get("send") if isinstance(extras.get("send"), dict) else {}
    services = send_cfg.get("services") if isinstance(send_cfg.get("services"), list) else []
    enabled_service_names = [
        str(svc["name"])
        for svc in services
        if isinstance(svc, dict) and svc.get("enabled") is True and svc.get("name")
    ]
    llm_cfg = extras.get("llm") if isinstance(extras.get("llm"), dict) else {}
    models = llm_cfg.get("models") if isinstance(llm_cfg.get("models"), list) else []
    util_cfg = extras.get("util") if isinstance(extras.get("util"), dict) else {}
    features = extras.get("features") if isinstance(extras.get("features"), dict) else {}
    enable_online_learning = bool(features.get("autoOnlineLearning", True))
    enable_read_announcements = bool(features.get("autoReadAnnouncements", True))
    enable_notify_slide_changes = bool(features.get("notifySlideChanges", True))

    users = [
        to_upstream_user(
            openid,
            cfg,
            service_names=enabled_service_names,
            enable_online_learning=enable_online_learning,
            enable_read_announcements=enable_read_announcements,
            enable_notify_slide_changes=enable_notify_slide_changes,
        )
        for openid, cfg in sorted(configs_by_openid.items())
        if isinstance(cfg, dict)
    ]

    return {
        "yuketang": {
            "users": users,
            "timeout": timeout,
        },
        "send": {
            "services": services,
            "threads": int(send_cfg.get("threads") or 5),
            "timeout": int(send_cfg.get("timeout") or 30),
        },
        "llm": {
            "models": models,
            "threads": int(llm_cfg.get("threads") or 5),
            "timeout": int(llm_cfg.get("timeout") or 180),
        },
        "util": {
            "timezone": str(util_cfg.get("timezone") or "Asia/Shanghai"),
            "threads": int(util_cfg.get("threads") or 10),
            "timeout": int(util_cfg.get("timeout") or 30),
        },
    }


def redact_extras(extras: dict[str, Any]) -> dict[str, Any]:
    """Return a secret-free summary suitable for /v1/extras/get and status."""
    extras = extras if isinstance(extras, dict) else {}
    send_cfg = extras.get("send") if isinstance(extras.get("send"), dict) else {}
    llm_cfg = extras.get("llm") if isinstance(extras.get("llm"), dict) else {}
    features = extras.get("features") if isinstance(extras.get("features"), dict) else {}

    def _clean(items: Any) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        if not isinstance(items, list):
            return cleaned
        for entry in items:
            if not isinstance(entry, dict):
                continue
            row = {}
            for key, value in entry.items():
                if key in SECRET_KEYS:
                    row[key + "_set"] = bool(value)
                else:
                    row[key] = value
            cleaned.append(row)
        return cleaned

    return {
        "features": {
            "autoOnlineLearning": bool(features.get("autoOnlineLearning", True)),
            "autoReadAnnouncements": bool(features.get("autoReadAnnouncements", True)),
            "notifySlideChanges": bool(features.get("notifySlideChanges", True)),
        },
        "send": {
            "services": _clean(send_cfg.get("services")),
            "threads": int(send_cfg.get("threads") or 5),
            "timeout": int(send_cfg.get("timeout") or 30),
        },
        "llm": {
            "models": _clean(llm_cfg.get("models")),
            "threads": int(llm_cfg.get("threads") or 5),
            "timeout": int(llm_cfg.get("timeout") or 180),
        },
    }
