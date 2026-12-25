"""Translate henu_plugin.yuketang_config format to thuhollow2/yuketang config.json.

Activates upstream non-locked features:
- lesson: autoLocationCheckin, autoReadAnnouncements, useAI,
  autoOnlineLearning, autoSubmitAnswers, notifySlideChanges
- exam: useAI, autoSubmitAnswers, isMaster, isSlave, classroomWhiteList
- other: classroomCodeList
- optional send.services (wechat / dingtalk / feishu) and llm.models loaded
  from operator-owned local JSON (never committed or logged).

Repository policy keeps sendSlides (ppt) and sendPaper (paper) strictly False.
"""
from __future__ import annotations

from typing import Any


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
        "name": f"henu-{openid[-8:]}" if openid else "henu-user",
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

    result: dict[str, Any] = {
        "yuketang": {
            "users": users,
            "timeout": timeout,
        },
        "send": {
            "services": services,
            "threads": int(send_cfg.get("threads") or 5),
            "timeout": int(send_cfg.get("timeout") or 30),
        },
    }
    if isinstance(extras.get("llm"), dict):
        result["llm"] = extras["llm"]
    return result
