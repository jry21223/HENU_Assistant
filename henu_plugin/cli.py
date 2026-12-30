from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class CliCommandSpec:
    raw: str
    argv: tuple[str, ...]
    resolved_tool: str | None
    params: dict[str, Any]
    action: str
    should_preload_runtime_context: bool
    is_help: bool = False
    help_topic: str = ""
    error: str = ""
    missing_params: tuple[str, ...] = ()


_SENSITIVE_OPTION_NAMES = frozenset(
    {
        "--password",
        "--passwd",
        "--cookie",
        "--data",
        "--token",
        "--authorization",
        "--api-key",
        "--api_key",
        "--x-access-token",
        "--x_access_token",
        "--answers-json",
        "--answers_json",
    }
)

_ACCOUNT_SET_FORMAT = (
    "account set --student-id <统一身份认证学号> "
    "--password '<统一身份认证密码>'"
)


def account_command_format_error(command: Any) -> str:
    """Return a credential-safe correction for common pasted command mistakes."""
    raw = str(command or "").strip()
    normalized = re.sub(r"\s+", " ", raw).lower()
    if not normalized:
        return ""
    if normalized.startswith("count set"):
        return f"命令拼写应为 `account set`。正确格式：`{_ACCOUNT_SET_FORMAT}`。"
    if re.match(r"^account\s+set--", normalized):
        return (
            "`set` 与第一个参数之间缺少空格。"
            f"正确格式：`{_ACCOUNT_SET_FORMAT}`。"
        )
    if re.search(r"--student-id(?![\s=])", normalized):
        return (
            "`--student-id` 与学号之间缺少空格或 `=`。"
            f"正确格式：`{_ACCOUNT_SET_FORMAT}`。"
        )
    if re.search(r"[^\s]--password(?:[\s=]|$)", normalized):
        return (
            "学号与 `--password` 之间缺少空格。"
            f"正确格式：`{_ACCOUNT_SET_FORMAT}`。"
        )
    if normalized.startswith("account set") and "<" in raw and ">" in raw:
        return (
            "尖括号内容是格式说明，不要把 `<`、`>` 一起发送。"
            f"正确格式：`{_ACCOUNT_SET_FORMAT}`。"
        )
    return ""


def is_account_set_intent(command: Any) -> bool:
    """Detect structured or free-form login attempts without exposing values."""
    raw = str(command or "").strip()
    normalized = re.sub(r"\s+", " ", raw).lower()
    if not normalized:
        return False
    if normalized.startswith(("account set", "count set")):
        return True
    has_identifier = any(
        marker in normalized
        for marker in (
            "学号",
            "账号",
            "用户名",
            "username",
            "user name",
            "student-id",
            "student_id",
            "student id",
        )
    )
    has_password = any(
        marker in normalized for marker in ("密码", "password", "passwd")
    )
    return has_identifier and has_password


def redact_cli_command(command: Any) -> str:
    """Mask sensitive option values before a command reaches results or logs."""
    raw = str(command or "")
    if is_account_set_intent(raw):
        return "account set --student-id <redacted> --password <redacted>"
    parse_raw = raw.translate(
        str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"})
    )
    try:
        argv = shlex.split(parse_raw)
    except ValueError:
        return "<invalid command; sensitive values redacted>"

    masked: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        option, separator, value = token.partition("=")
        if option.lower() in _SENSITIVE_OPTION_NAMES:
            masked.append(f"{option}{separator}<redacted>" if separator else option)
            if not separator and index + 1 < len(argv):
                masked.append("<redacted>")
                index += 1
        else:
            masked.append(token)
        index += 1
    return " ".join(shlex.quote(item) if any(char.isspace() for char in item) else item for item in masked)


def redact_cli_params(params: dict[str, Any]) -> dict[str, Any]:
    result = dict(params or {})
    for key in tuple(result):
        normalized = str(key).strip().lower()
        if normalized in {
            "password", "passwd", "cookie", "data", "token",
            "authorization", "api_key", "api-key", "secret", "access_token",
            "x_access_token", "x-access-token", "refresh_token", "ticket",
            "castgc", "tgc", "ssessionid", "deskey",
        }:
            result[key] = "<redacted>"
    return result


def inspect_cli_command(command: Any) -> CliCommandSpec:
    raw = str(command or "").strip()
    if not raw:
        return _error_spec(
            raw,
            "请提供 command，例如 `help`、`account status`、`schedule now`。",
            help_topic="",
        )

    format_error = account_command_format_error(raw)
    if format_error:
        return _error_spec(raw, format_error, help_topic="account set")

    parse_raw = raw.translate(
        str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"})
    )
    try:
        argv = tuple(shlex.split(parse_raw))
    except ValueError as exc:
        return _error_spec(raw, f"命令解析失败: {exc}", help_topic="")

    if not argv:
        return _error_spec(raw, "命令不能为空。", help_topic="")

    if argv[0].lower() == "empty_classroom":
        return _error_spec(
            raw,
            "LangBot 使用空格命令：请改为 `empty classroom ...`。",
            help_topic="empty_classroom",
        )

    if len(argv) >= 2 and argv[0].lower() == "empty" and argv[1].lower() == "classroom":
        argv = ("empty_classroom", *argv[2:])

    head = argv[0].lower()
    if head in {"help", "-h", "--help"}:
        topic = _normalize_topic(argv[1:])
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool=None,
            params={},
            action="help",
            should_preload_runtime_context=False,
            is_help=True,
            help_topic=topic,
        )

    if head in {"status", "whoami"}:
        return _system_status_spec(raw, argv, action=head)

    if head == "system":
        return _parse_system(raw, argv)
    if head == "account":
        return _parse_account(raw, argv)
    if head in {"preferences", "preference", "prefs"}:
        return _parse_preferences(raw, argv)
    if head == "grade":
        return _parse_grade(raw, argv)
    if head == "event":
        # Custom events use plugin Storage directly; no school account preflight.
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="custom_event",
            params={}, action="event", should_preload_runtime_context=False)
    if head == "schedule":
        return _parse_schedule(raw, argv)
    if head in {"course", "courses", "xk"}:
        return _parse_course(raw, argv)
    if head == "library":
        return _parse_library(raw, argv)
    if head == "seminar":
        return _parse_seminar(raw, argv)
    if head in {"calibration", "calibrate"}:
        return _parse_calibration(raw, argv)
    if head in {"yunfz", "hebao"}:
        return _parse_yunfz(raw, argv)
    if head in {"empty_classroom", "空教室", "教室"}:
        return _parse_empty_classroom(raw, argv)
    if head in {"resource", "资源", "registry"}:
        return _parse_resource(raw, argv)
    if head in {"electricity", "电费", "电量"}:
        if len(argv) > 1 and argv[1].lower() in {"help", "-h", "--help"}:
            return CliCommandSpec(raw=raw, argv=argv, resolved_tool=None, params={}, action="help",
                should_preload_runtime_context=False, is_help=True, help_topic="electricity")
        text = " ".join(argv[1:]).strip()
        if not text:
            return _error_spec(raw, "电费命令: electricity <园区楼号 房号>[空调|照明] [--floor 楼层号]，例如 electricity 东苑26 638",
                               help_topic="electricity")
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="electricity_query", params={"text": text},
            action="查电费", should_preload_runtime_context=False)
    if head in {"yuketang", "雨课堂"}:
        return _parse_yuketang(raw, argv)

    return _error_spec(
        raw,
        f"未知命令 `{argv[0]}`。先执行 `help` 查看一级命令。",
        help_topic="",
    )


def build_help_payload(topic: str) -> dict[str, Any]:
    normalized = _normalize_topic(topic.split())
    if normalized == "empty classroom":
        normalized = "empty_classroom"

    if normalized == "event":
        from henu_plugin.custom_events import HELP
        return {"topic": "event", "summary": HELP, "commands": ["event help", "event list"]}
    if not normalized:
        return {
            "topic": "root",
            "summary": "HENU CLI 采用渐进式披露。先看一级命令，再进入具体主题。",
            "commands": [
                "account status",
                "account set --student-id ... --password ...",
                "preferences get",
                "event help",
                "schedule now",
                "grade list",
                "grade gpa",
                "course status",
                "course plan --candidates-json '<json>'",
                "schedule day --date 2026-03-30",
                "course plan --excel ./courses.xlsx --class 25软工1",
                "library current",
                "seminar rooms --date 2026-03-30 --start 14:00 --end 16:00 --members 4",
                "empty classroom query --period 1",
                "resource search 十号楼101",
                "electricity 东苑26 638",
                "yunfz leave list",
                "yunfz signin list",
                "yuketang status",
                "yuketang courses   # 查询真实课程名、班级标签及班级 ID",
                "yuketang exam list --course <课程名或班级标签>   # 只读查询考试元数据",
                "help yuketang quiz   # 测验取题、保存草稿、独立确认交卷与成绩",
                "yuketang lesson set --auto-answer on --llm on",
                "status",
                "help <topic>",
            ],
            "examples": [
                "help account",
                "help preferences",
                "help schedule",
                "help course",
                "help library",
                "help seminar",
                "help empty classroom",
                "help resource",
                "help electricity",
                "help yunfz",
                "help yuketang",
            ],
            "tips": [
                "写操作只在 `success=true` 时才算完成。",
                "参数值包含空格时要加引号。",
                "不确定参数时，不要一次展开全部，先进入更窄的 help 主题。",
            ],
        }

    if normalized == "electricity":
        return {
            "topic": normalized,
            "summary": "只读查询宿舍空调、照明剩余电量，使用管理员导入的云缴费登录态。",
            "commands": ["electricity <园区楼号 房号>[空调|照明] [--floor 楼层号]"],
            "examples": ["electricity 东苑26 638", "electricity 东苑26638照明", "electricity 顺河15345空调"],
            "tips": ["金明和明伦已确认分表的楼栋默认查双表。龙子湖查官方目录的单项读数，表型待确认。",
                     "已确认分表的楼栋支持楼号接房号，例如 26638。",
                     "查不到或多处匹配时会给出宿舍候选，复制电费命令重查。"],
        }

    if normalized == "account":
        return {
            "topic": normalized,
            "summary": "账号相关命令。",
            "commands": [
                "account status",
                "account set --student-id ... --password ... [--library-location ...] [--library-seat-no ...]",
            ],
            "examples": [
                "account status",
                "account set --student-id 20230001 --password 'secret'",
            ],
            "tips": [
                "登录名必须是河大统一身份认证学号，不是 QQ、手机号或邮箱。",
                "格式：`account set --student-id <学号> --password '<密码>'`；实际发送时不要保留尖括号。",
                "学号和密码必须在同一条结构化私聊命令中发送；不会接收下一条裸密码。",
                "每个 QQ 独立保存绑定；`account status` 会显示最近一次在线登录校验结果，但不保证登录态长期有效，超过 24 小时会标记为可能已过期。",
                "默认会验证登录并自动校准节次。",
                "若只想保存不验证，可追加 `--no-verify-login`。",
            ],
        }

    if normalized == "account set":
        return {
            "topic": normalized,
            "summary": "绑定当前 QQ 对应的河大账号。",
            "commands": [
                "account set --student-id <学号> --password <密码> [--library-location <区域>] [--library-seat-no <座位>]",
            ],
            "examples": [
                "account set --student-id 20230001 --password 'secret'",
                "account set --student-id 20230001 --password 'secret' --library-location 金明馆北区 --library-seat-no 201",
            ],
            "tips": [
                "学号和密码必须与 ids.henu.edu.cn 一致，不要填写 QQ、手机号或邮箱。",
                "若密码含空格，请使用英文单引号或双引号包住；中文弯引号也会被兼容处理。",
                "出现验证码、额外校验或账号锁定时会停止重试；请先用浏览器完成验证或解锁。",
                "默认 `verify_login=true`、`calibrate_period_time=true`。",
                "可用 `--no-verify-login`、`--no-calibrate-period-time` 关闭默认行为。",
            ],
        }

    if normalized == "preferences":
        return {
            "topic": normalized,
            "summary": "管理当前 QQ 独立保存的使用偏好。",
            "commands": [
                "preferences get",
                "preferences set --library-location <区域> --library-seat-no <座位>",
                "preferences clear [--library-location] [--library-seat-no]",
            ],
            "examples": [
                "preferences get",
                "preferences set --library-location 金明七层南自习室 --library-seat-no 001",
                "preferences clear --library-location --library-seat-no",
            ],
            "tips": [
                "不带清空选项执行 `preferences clear` 时，会同时清空区域和座位。",
                "偏好只属于当前 QQ，不会覆盖其他同学的配置。",
            ],
        }

    if normalized == "grade":
        return {
            "topic": "grade", "summary": "仅私聊查询当前绑定账号的入学以来、有效、主修成绩与绩点。",
            "commands": ["grade list", "grade list --page 2", "grade gpa"],
            "tips": ["每页最多8门，所有学期均纳入查询；grade gpa 优先学校全范围汇总。",
                     "缺失字段保留未知，不按挂科或零绩点处理；明细加权参考不等于学校最终汇总。",
                     "需要已验证的校园登录会话；会话失效时只提示重新验证，不自动提交密码或修改教务数据。"],
            "examples": ["grade list", "grade gpa"],
        }

    if normalized == "schedule":
        return {
            "topic": normalized,
            "summary": "课表查询与同步。",
            "commands": [
                "schedule sync [--xn <学年>] [--xq <学期>]",
                "schedule now [--timezone Asia/Shanghai]",
                "schedule day --date YYYY-MM-DD",
                "schedule week",
                "schedule full",
            ],
            "examples": [
                "schedule now",
                "schedule day --date 2026-03-30",
                "schedule sync",
            ],
            "tips": [
                "`schedule now` 默认自动校准节次时间。",
                "需要精确某天时，用 `schedule day --date ...`。",
            ],
        }

    if normalized == "course":
        return {
            "topic": normalized,
            "summary": "选课工具：xk 只读状态查询、通用 JSON 本地规划，以及从 Excel/JSON 课表生成智能选课推荐。",
            "commands": [
                "course status [--xktype 2]",
                "course schema",
                "course filter --excel <课表.xlsx> --class <班级> [--sheet 2026-2027-1学期]",
                "course plan --excel <课表.xlsx> --class <班级> [--like-early8|--avoid-early8] [--compact-days --target-days 3]",
                "course plan --candidates-json '<json>' [--preferences-json '<json>'] [--top-k 10]",
                "course monitor config [--config-json '<json>']",
                "course monitor once [--config-json '<json>'] [--no-notify]",
                "course monitor run [--max-checks 3] [--no-notify]",
                "course monitor notify-test",
                "course submit",
            ],
            "examples": [
                "course status",
                "course schema",
                "course filter --excel ./2026-2027-1.xlsx --class 25软工1",
                "course plan --excel ./2026-2027-1.xlsx --class 25软工1 --like-early8 --compact-days --target-days 3",
                "course plan --candidates-json '[[{\"name\":\"A\",\"meetings\":[{\"weekday\":1,\"periods\":[1,2],\"weeks\":[1,2]}]}]]'",
                "course monitor config --config-json '{\"targets\":[{\"course_id\":\"04500142\",\"course_name\":\"数据结构\",\"keywords\":[\"25网工4\"]}]}'",
                "course monitor once",
            ],
            "tips": [
                "`course status` 只读查询 xk 状态，不执行提交。",
                "`course plan --excel/--source` 输出 henu.smart_course_selection.v1。",
                "`course plan --candidates-json` 使用通用 JSON 做本地轻量规划。",
                "`course monitor` 只检查余量和提醒，不点击选课或提交。",
                "`course submit` 当前只返回未实现提示，不执行真实选课。",
            ],
        }

    if normalized == "library":
        return {
            "topic": normalized,
            "summary": "图书馆查询、预约、签到、取消。",
            "commands": [
                "library locations [--date YYYY-MM-DD]",
                "library seats [--location <区域>|--area-id <ID>] [--date YYYY-MM-DD] [--time HH:MM] [--end-time HH:MM]",
                "library current",
                "library operation-status",
                "library plan --area-id <ID> --seat-no <座位> --date YYYY-MM-DD --time HH:MM",
                "library records [--record-type 1] [--page 1] [--limit 20]",
                "library reserve (--location <区域>|--area-id <ID>) --seat-no <座位> --date YYYY-MM-DD --time HH:MM (--end-time HH:MM|--end-policy server_full_slot) [--retry-until HH:MM] [--max-attempts 30]",
                "library signin [--record-id <ID>]",
                "library cancel --record-id <ID> [--record-type auto]",
            ],
            "examples": [
                "library current",
                "library seats --location 金明馆北区 --date 2026-03-30 --time 08:00",
                "library reserve --area-id 16 --seat-no 001 --date YYYY-MM-DD --time 09:00 --end-policy server_full_slot",
            ],
            "tips": [
                "先查 locations、seats 或 plan；固定分段的实际起止以学校返回值为准。",
                "空位不等于当前允许提交；预约前进行只读预检。",
                "只有日期、时间与结束策略齐全才生成确认；不使用查询默认值。",
                "追问是否成功用 library operation-status；失败原因不能改写成尚未确认。",
                "取消与签到属于真实写操作，只认 `success=true`。",
            ],
        }

    if normalized == "seminar":
        return {
            "topic": normalized,
            "summary": "研讨室分组、查询、预约、签到、取消。",
            "commands": [
                "seminar groups list",
                "seminar groups save --group-name <名称> --member-ids '20230001,20230002'",
                "seminar filters [--date YYYY-MM-DD] [--members 4]",
                "seminar rooms [--date YYYY-MM-DD] [--start HH:MM] [--end HH:MM] [--members 4]",
                "seminar detail --area-id <ID> [--date YYYY-MM-DD]",
                "seminar records [--record-type 1] [--page 1] [--limit 20]",
                "seminar signin-tasks [--status pending]",
                "seminar reserve --area-id <ID> --date YYYY-MM-DD --start HH:MM --end HH:MM ...",
                "seminar signin [--record-id <ID>] [--auto-scan]",
                "seminar cancel --record-id <ID>",
            ],
            "examples": [
                "seminar rooms --date 2026-03-30 --start 14:00 --end 16:00 --members 4",
                "seminar reserve --area-id 12345 --date 2026-03-30 --start 14:00 --end 16:00 --title '组会' --content '课程讨论使用，已征得成员同意' --mobile 13800138000 --group-name 项目组",
            ],
            "tips": [
                "先查 filters/rooms/detail，再做 reserve。",
                "插件版不会启动后台自动签到线程，签到时要显式执行 `seminar signin`。",
            ],
        }

    if normalized == "seminar reserve":
        return {
            "topic": normalized,
            "summary": "预约研讨室。",
            "commands": [
                "seminar reserve --area-id <ID> --date YYYY-MM-DD --start HH:MM --end HH:MM [--end-date YYYY-MM-DD] [--title <标题>] [--title-id <主题ID>] --content <用途说明> [--mobile <手机号>] [--group-name <分组>] [--member-ids <成员学号列表>] [--is-open 0] [--cate-id <分类ID>] [--time-ranges-json <JSON>]",
            ],
            "examples": [
                "seminar reserve --area-id 12345 --date 2026-03-30 --start 14:00 --end 16:00 --title '课程讨论' --content '课程讨论使用，已征得成员同意' --mobile 13800138000 --group-name 项目组",
            ],
            "tips": [
                "`--content` 需要足够具体，避免过短。",
                "预约成功后若需要签到，再执行 `seminar signin --auto-scan` 或指定 `--record-id`。",
            ],
        }

    if normalized == "calibration":
        return {
            "topic": normalized,
            "summary": "节次校准相关命令。",
            "commands": [
                "calibration set --data <抓包data> --cookie <抓包cookie> [--user-agent <UA>]",
            ],
            "examples": [
                "calibration set --data 'i=...' --cookie 'JSESSIONID=...'",
            ],
            "tips": [
                "这是共享配置，通常只在节次校准失准时才需要。",
            ],
        }

    if normalized == "yunfz":
        return {
            "topic": normalized,
            "summary": "河宝社区（云发阵）相关命令：请假、签到、查寝、活动、信息收集。",
            "commands": [
                "yunfz leave list [--page 1] [--page-size 20]",
                "yunfz leave detail --leave-id <ID>",
                "yunfz leave statistics",
                "yunfz signin list [--page 1] [--page-size 20]",
                "yunfz signin statistics",
                "yunfz checksleep list [--page 1] [--page-size 20]",
                "yunfz checksleep statistics",
                "yunfz activity list [--page 1] [--page-size 20]",
                "yunfz activity statistics",
                "yunfz collection list [--page 1] [--page-size 20]",
                "yunfz collection statistics",
            ],
            "examples": [
                "yunfz leave list",
                "yunfz leave detail --leave-id 12345",
                "yunfz signin list",
                "yunfz checksleep list",
            ],
            "tips": [
                "河宝社区使用统一身份认证（ids.henu.edu.cn）登录。",
                "先调用 `status` 获取当前时间，再查询相对时间相关的记录。",
            ],
        }

    if normalized == "empty_classroom":
        return {
            "topic": normalized,
            "summary": "空教室、教室占用、校区楼房与教室类型查询。",
            "commands": [
                "empty classroom query [--view free|day_matrix|occupancy|classrooms|types] [--target-date YYYY-MM-DD] [--period 1] [--campus-code <校区>] [--building-code <楼房>] [--classroom-text <教室>] [--type-code <类型>] [--min-capacity 80] [--keyword <关键词>] [--room-id <ID>] [--ttl-seconds 300] [--max-stale-seconds 86400] [--term-code <指定学期>] [--week <指定查询周>] [--day-of-week <指定星期>]；默认学期、周次与星期由系统计算",
                "empty classroom sync --term-code <学期> --campus-code <校区> --building-code <楼房> [--type-code <类型>] [--force-refresh]",
                "empty classroom campuses",
                "empty classroom buildings --campus-code <校区>",
            ],
            "examples": [
                "empty classroom query --period 1 --building-text 十号楼",
                "empty classroom query --view occupancy --classroom-text 十号楼101",
                "empty classroom sync --term-code 2025,1 --campus-code 01 --building-code 0013",
            ],
            "tips": [
                "学期省略时自动核实学校当前学期；显式学期优先，星期省略时查询今天。",
                "学期、当前教学周和星期由系统按已核实校历计算；可用 --target-date 指定查询日期。未指定大节时可用 day_matrix 查询全天五个大节。",
                "空教室数据来自教务系统缓存，真实使用前建议先 sync。",
                "公共教室缓存可共享，不会保存账号或 Cookie。",
            ],
        }

    if normalized == "resource":
        return {
            "topic": normalized,
            "summary": "查询统一资源编号映射，用于教室、图书馆座位、研讨室等资源解析。",
            "commands": [
                "resource search <关键词> [--resource-type <类型>] [--campus-code <校区>] [--building-code <楼房>] [--limit 20]",
                "resource resolve <自然语言> [--resource-type <类型>] [--campus-code <校区>] [--building-code <楼房>]",
                "resource sync [--scope classrooms|library|seminar|all] [--force-refresh]",
                "resource stats",
            ],
            "examples": [
                "resource search 十号楼101",
                "resource resolve 金明馆北区201 --resource-type library_seat",
                "resource sync --scope classrooms",
            ],
            "tips": [
                "资源编号可用于后续精确查询或预约。",
            ],
        }

    if normalized == "yuketang":
        return {
            "topic": normalized,
            "summary": "雨课堂监听配置：总开关、域名、课堂/考试开关与名单、进班延时、邀请码。",
            "commands": [
                "yuketang status",
                "yuketang courses",
                "yuketang exam list --course <课程名或班级标签>",
                "help yuketang quiz   # 测验直接取题与保存；交卷单独确认",
                "yuketang login [--force]   # cookie 仍有效时提示跳过；--force 强制重登",
                "yuketang logout   # 退出登录：清守护进程侧 cookie 并停用监听（保留绑定）",
                "yuketang account set --account <手机号> --password '<密码>'   # 敏感，仅私聊",
                "yuketang config show [lesson|exam|other]",
                "yuketang enable / yuketang disable",
                "yuketang domain set --domain <www|pro|changjiang|huanghe>",
                "yuketang lesson set --auto-enter <on|off> [--auto-answer <on|off>] [--llm <on|off>] [--subjective <on|off>] [--enter-delay <0-600>]",
                "yuketang lesson whitelist|blacklist add|remove|clear <课程名>...",
                "yuketang lesson start-time set --course <课程名> --slots \"1=08:00,2=13:30\"",
                "yuketang lesson start-time clear --course <课程名>",
                "yuketang exam set --auto-answer <on|off> [--llm <on|off>] [--subjective <on|off>] [--master <on|off>] [--slave <on|off>]",
                "yuketang exam whitelist add <课程名或班级标签>... / remove <已保存的班级标签>... / clear",
                "yuketang codes add|remove|clear <邀请码>...",
                "yuketang exam set --x-access-token '<token>'   # 敏感，仅私聊单独发送",
            ],
            "examples": [
                "yuketang status",
                "yuketang lesson set --auto-answer on --llm on --subjective off --enter-delay 30",
                "yuketang exam list --course 数据结构",
                'yuketang exam whitelist add "010 班"',
                "yuketang lesson start-time set --course 未央.机器学习 --slots \"1=08:00,2=13:30\"",
            ],
            "tips": [
                "开关是总闸（对该 QQ 的全部课程生效），黑白名单决定范围；黑名单优先于白名单。考试白名单后台按班级标签匹配。",
                "--auto-enter 关闭后开课不再进班/答题，考试监听不受影响；自动进班/自动答题/大模型默认开。",
                "exam 白名单为空等于考试功能整体关闭（与 lesson 相反）。",
                "考试白名单新增会查询课程列表并保存唯一匹配的班级标签；同名多班需明确班级，含空格标签加引号。未登录或无法核验时不新增；移除使用已保存标签。",
                "考试流程：本人在官方页面开始考试，后台接管并保存答案，再由本人检查并交卷。接管可能使页面提示其他设备登录；后台作答时避免反复重登。",
                "同一雨课堂账号请只启用一个聊天身份监听，避免重复作答覆盖。status 核验配置、当前身份注册和心跳，不证明答题完成或交卷成功。",
                "课件 PDF / PPT 进度 / 试卷文件推送已整体停用，ppt/si/paper 不可配置。",
                "--enter-delay 是“开班后等多久进班”（秒）；start-time 是“钟表几点前不进”，两者独立。",
                "--x-access-token 属敏感值，必须由用户在私聊中直接发送整条命令，模型不得构造或复述。",
                "请先在雨课堂设置密码，使用雨课堂绑定手机号和该密码，而不是学校 IDS 密码。再私聊 `yuketang account set` 并按提示确认，插件将后台验证并回复结果；已有绑定可私聊 `yuketang login`。群聊凭据会被拒绝，密码不会交给模型。",
            ],
        }

    if normalized == "yuketang lesson":
        return {
            "topic": normalized,
            "summary": "雨课堂课堂（lesson）配置。",
            "commands": [
                "yuketang lesson set --auto-enter <on|off> --auto-answer <on|off> --llm <on|off> --subjective <on|off> --enter-delay <0-600>",
                "yuketang lesson whitelist add|remove|clear <课程名>...",
                "yuketang lesson blacklist add|remove|clear <课程名>...",
                "yuketang lesson start-time set --course <课程名> --slots \"1=08:00,2=13:30\"",
                "yuketang lesson start-time clear --course <课程名>",
            ],
            "examples": [
                "yuketang lesson set --auto-answer on --llm on",
                "yuketang lesson blacklist add 未央.深度学习",
                "yuketang lesson start-time set --course 未央.机器学习 --slots \"1=08:00\"",
            ],
            "tips": [
                "自动进班/自动答题/大模型默认开；主观题默认关。",
                "--auto-enter 关：开课后不进班（不签到/不监听/不答题）。",
                "--auto-answer 开而 --llm 关时，无答案会提交默认答案。",
                "--subjective 默认关：主观题只打印不作答；开启后交由大模型生成并提交。",
                "课程名与雨课堂首页课程标签完全匹配（含“未央.”等前缀）。",
            ],
        }

    if normalized == "yuketang quiz":
        return {
            "topic": normalized,
            "summary": "测验默认只保存草稿，交卷必须另行发起并由本人下一条私聊确认。",
            "commands": [
                "yuketang exam list --course <课程名或班级标签>",
                "yuketang quiz show --course <课程或班级> --quiz-id <测验编号>",
                "yuketang quiz start --course <课程或班级> --quiz-id <测验编号>",
                "yuketang quiz question --course <课程或班级> --quiz-id <测验编号> --index <题号>",
                "yuketang quiz save --course <课程或班级> --quiz-id <测验编号> --revision <取题返回的paper_revision> --answers-json '<答案对象>'",
                "yuketang quiz submit --course <课程或班级> --quiz-id <测验编号>",
                "yuketang quiz result --course <课程或班级> --quiz-id <测验编号> [--index <题号>]",
            ],
            "examples": ["yuketang quiz show --course 合成课程 --quiz-id 9001"],
            "tips": [
                "仅私聊使用。先关闭并核对当前身份的远端监听，避免与直接测验操作同时写入。",
                "start 和 save 沿用写操作确认；submit 必须创建新的交卷确认，保存确认不能复用。",
                '答案对象以问题编号为键，例如 {"601":["A"],"603":{"1":"文本答案"}}；填空题需该题全部空位。',
                "调用方 Agent 负责实际读取题面图片并求解；代码不内置模型或标准答案。无法看图时不能猜测。",
                "保存后官方缓存回读匹配且仍为正在作答，才报告已保存、未交卷。已有不同答案不会被覆盖。",
                "题面、登录主体或已保存答案变化会使旧确认失效；结果不确定时只读核对，不自动重试写入。",
                "成绩只读当前登录主体的已公布结果；result --index 查看单题判分。",
            ],
        }

    if normalized == "yuketang exam":
        return {
            "topic": normalized,
            "summary": "雨课堂考试（exam）配置。",
            "commands": [
                "yuketang courses",
                "yuketang exam list --course <课程名或班级标签>",
                "yuketang exam set --auto-answer <on|off> [--llm <on|off>] [--subjective <on|off>] [--master <on|off>] [--slave <on|off>]",
                "yuketang exam whitelist add <课程名或班级标签>... / remove <已保存的班级标签>... / clear",
                "yuketang exam set --x-access-token '<token>'   # 敏感，仅私聊单独发送",
            ],
            "examples": [
                "yuketang exam set --auto-answer on --llm on",
                "yuketang exam list --course 数据结构",
                'yuketang exam whitelist add "010 班"',
            ],
            "tips": [
                "白名单为空等于考试功能整体关闭。",
                "后台白名单匹配班级标签；新增可输入课程名，由插件实时解析。多个班级、重复标签或查询失败不会保存。含空格标签需引号，移除使用配置中已保存的班级标签。",
                "exam list 区分测验与考试，只读查询元数据；目标关联不明时停止，不生成令牌、不开始考试、不读题目、不提交答案。",
                "考试需本人从官方页面开始；后台接管登录时可能提示其他设备登录，作答期间避免反复重登。后台保存答案后，本人重新进入检查并正式交卷；插件没有自动交卷命令。",
                "同一雨课堂账号只启用一个聊天身份监听。配置已同步、身份已注册、心跳有效均不代表题目已答完；以官方已答数量和交卷结果为准。",
                "未知、重复、缺值或多余参数会整条拒绝，不会只保存其中一部分。",
                "--master 与 --slave 互斥，不能同时开启。",
                "--x-access-token 必须私聊直发、单独成条，不得与其他配置混在同一条命令。",
            ],
        }

    return {
        "topic": normalized,
        "summary": f"未找到 `help {normalized}` 的专用说明，可先退回上一级主题。",
        "commands": ["help", "help account", "help schedule", "help library", "help seminar"],
        "examples": ["help seminar", "help account set"],
        "tips": ["按“一级主题 -> 二级主题 -> 精确命令”的顺序查看帮助。"],
    }


def build_next_commands(spec: CliCommandSpec, result: dict[str, Any] | None = None) -> list[str]:
    if spec.is_help:
        topic = spec.help_topic
        if not topic:
            return ["help account", "help schedule", "help course", "help library", "help seminar", "help empty classroom", "help resource", "help electricity", "help yunfz"]
        if topic == "account":
            return ["account status", "help account set"]
        if topic == "preferences":
            return ["preferences get", "preferences set", "preferences clear"]
        if topic == "schedule":
            return ["schedule now", "schedule sync"]
        if topic == "grade":
            return ["grade list", "grade gpa"]
        if topic == "course":
            return [
                "course status",
                "course schema",
                "course plan --excel ./courses.xlsx --class 25软工1 --compact-days --target-days 3",
                "course plan --candidates-json '<json>'",
                "course monitor once",
            ]
        if topic == "library":
            return ["library current", "library locations", "library seats --location <区域> --date YYYY-MM-DD"]
        if topic == "seminar":
            return ["seminar filters", "seminar rooms --date 2026-03-30 --start 14:00 --end 16:00 --members 4"]
        if topic == "empty_classroom":
            return ["empty classroom query --period 1", "empty classroom campuses"]
        if topic == "resource":
            return ["resource search 十号楼101", "resource stats"]
        if topic == "electricity":
            return ["electricity 东苑26 638"]
        if topic == "yunfz":
            return ["yunfz leave list", "yunfz signin list", "yunfz checksleep list"]
        if topic == "yuketang":
            return ["yuketang status", "yuketang lesson set --auto-answer on", "help yuketang lesson"]
        if topic == "yuketang lesson":
            return ["yuketang lesson set --auto-answer on --llm on", "yuketang lesson whitelist add <课程名>", "yuketang lesson start-time set --course <课程名> --slots \"1=08:00\""]
        if topic == "yuketang exam":
            return ["yuketang courses", "yuketang exam list --course <课程名或班级标签>", "yuketang exam whitelist add <课程名或班级标签>"]
        return ["help"]

    resolved_tool = spec.resolved_tool or ""
    success = bool(result.get("success")) if isinstance(result, dict) else False
    if resolved_tool == "electricity_query":
        return ["electricity 东苑26 638", "help electricity"] if success else ["help electricity"]
    if resolved_tool == "grade_query":
        commands = ["grade list", "grade gpa"]
        if isinstance(result, dict) and result.get("has_next"):
            commands.insert(0, f"grade list --page {result['page'] + 1}")
        return commands if success else ["account status", "help grade"]

    if resolved_tool == "setup_account":
        return ["account status", "schedule sync", "schedule now"]
    if resolved_tool == "preferences":
        return ["preferences get", "library current", "help library"]
    if resolved_tool == "smart_course_selection":
        return ["help course", "course plan --excel ./courses.xlsx --class 25软工1 --compact-days --target-days 3"]
    if resolved_tool == "sync_schedule":
        return ["schedule now", "schedule week"]
    if resolved_tool == "schedule_query":
        return ["schedule day --date 2026-03-30", "schedule week"]
    if resolved_tool == "course_selection_query":
        return ["course plan --candidates-json '<json>'", "course submit"]
    if resolved_tool == "course_selection_plan":
        return ["course status", "course submit"]
    if resolved_tool == "course_selection_submit":
        return ["course status"]
    if resolved_tool.startswith("course_monitor_"):
        return ["course monitor once", "course monitor config", "course status"]
    if resolved_tool == "library_query":
        if spec.params.get("view") == "locations":
            if not success:
                return ["library locations --date YYYY-MM-DD"]
            return ["library seats --location <区域> --date YYYY-MM-DD", "library reserve --location <区域> --seat-no <座位> --date YYYY-MM-DD"]
        if spec.params.get("view") == "seats":
            if not success:
                return ["library locations --date YYYY-MM-DD"]
            return ["library reserve --location <区域> --seat-no <座位> --date YYYY-MM-DD", "library current"]
        return ["library current", "library records"]
    if resolved_tool == "library_reserve":
        return ["library current", "library signin"] if success else ["library locations", "library current"]
    if resolved_tool == "library_auto_signin":
        return ["library current", "library records"]
    if resolved_tool == "library_cancel":
        return ["library current", "library records"]
    if resolved_tool == "seminar_group":
        return ["seminar groups list", "seminar rooms --date 2026-03-30 --start 14:00 --end 16:00 --members 4"]
    if resolved_tool == "seminar_query":
        view = str(spec.params.get("view") or "")
        if view in {"filters", "rooms"}:
            return ["seminar detail --area-id <ID> --date YYYY-MM-DD", "seminar reserve --area-id <ID> --date YYYY-MM-DD --start HH:MM --end HH:MM --title '<标题>' --content '<用途说明>'"]
        if view == "detail":
            return ["seminar reserve --area-id <ID> --date YYYY-MM-DD --start HH:MM --end HH:MM --title '<标题>' --content '<用途说明>'"]
        if view == "records":
            return ["seminar signin-tasks", "seminar signin --auto-scan"]
        return ["seminar rooms", "seminar records"]
    if resolved_tool == "seminar_reserve":
        return ["seminar signin-tasks", "seminar signin --auto-scan"]
    if resolved_tool == "seminar_signin":
        return ["seminar signin-tasks", "seminar records"]
    if resolved_tool == "seminar_cancel":
        return ["seminar records", "seminar signin-tasks"]
    if resolved_tool == "system_status":
        return ["account status", "schedule now", "library current"]
    if resolved_tool == "set_calibration_source":
        return ["schedule now", "schedule sync"]
    if resolved_tool == "yunfz_leave_query":
        view = str(spec.params.get("view") or "list")
        if view == "detail":
            return ["yunfz leave list", "yunfz leave statistics"]
        return ["yunfz leave detail --leave-id <ID>", "yunfz leave statistics"]
    if resolved_tool in {"yunfz_signin_query", "yunfz_checksleep_query", "yunfz_activity_query", "yunfz_collection_query"}:
        return ["yunfz leave list", "yunfz signin list", "yunfz checksleep list", "yunfz activity list"]
    if resolved_tool == "yuketang_status":
        return ["yuketang config show", "yuketang lesson set --auto-answer on", "help yuketang"]
    if str(resolved_tool).startswith("yuketang_quiz_"):
        target = "--course " + shlex.quote(str(spec.params.get("course", ""))) + " --quiz-id " + str(spec.params.get("quiz_id", ""))
        if resolved_tool == "yuketang_quiz_question":
            return [f"yuketang quiz show {target}", "help yuketang quiz"]
        status = (result.get("quiz") or {}).get("status")
        if status == 2:
            return [f"yuketang quiz result {target}"]
        if status == 0:
            return [f"yuketang quiz start {target}"]
        return [f"yuketang quiz show {target}", "help yuketang quiz"]
    if resolved_tool == "yuketang_config_show":
        return ["yuketang status", "yuketang courses", "yuketang exam whitelist add <课程名或班级标签>"]
    if resolved_tool == "yuketang_set_enabled":
        return ["yuketang status"] if success else ["yuketang status", "help yuketang"]
    if resolved_tool == "yuketang_domain_set":
        return ["yuketang status", "yuketang enable"]
    if resolved_tool == "yuketang_lesson_set":
        return ["yuketang config show lesson", "yuketang lesson whitelist add <课程名>"] if success else ["help yuketang lesson"]
    if resolved_tool == "yuketang_exam_set":
        return ["yuketang config show exam", "yuketang exam whitelist add <课程名或班级标签>"] if success else ["help yuketang exam"]
    if resolved_tool == "yuketang_list_update":
        return ["yuketang status", "yuketang config show"]
    if resolved_tool == "yuketang_start_time":
        return ["yuketang config show lesson", "yuketang lesson set --enter-delay 30"] if success else ["help yuketang lesson"]
    if resolved_tool == "yuketang_set_token":
        return ["yuketang status", "yuketang config show exam"]
    return ["help"]


def _parse_system(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool=None,
            params={},
            action="help system",
            should_preload_runtime_context=False,
            is_help=True,
            help_topic="",
        )

    sub = argv[1].lower()
    if sub == "status":
        return _system_status_spec(raw, argv, action="system status")

    return _error_spec(raw, f"未知命令 `system {argv[1]}`。", help_topic="")


def _parse_account(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return _help_spec(raw, argv, "account")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "account")
    if sub in {"status", "show", "whoami"}:
        return _system_status_spec(raw, argv, action=f"account {sub}")
    if sub in {"set", "bind"}:
        options, positionals, error = _parse_options(argv[2:])
        if error:
            return _error_spec(raw, error, help_topic="account set")
        allowed_options = {
            "student_id",
            "password",
            "library_location",
            "library_seat_no",
            "no_verify_login",
            "no_calibrate_period_time",
        }
        if positionals or any(key not in allowed_options for key in options):
            return _error_spec(
                raw,
                "账号命令含未识别参数，可能是密码含空格但未加引号。"
                "本次未执行登录；请按帮助格式重新发送。",
                help_topic="account set",
            )
        missing = _missing_required(options, "student_id", "password")
        if missing:
            return _error_spec(raw, missing, help_topic="account set")
        params = {
            "student_id": _string_option(options, "student_id"),
            "password": _string_option(options, "password", strip=False),
            "library_location": _string_option(options, "library_location"),
            "library_seat_no": _string_option(options, "library_seat_no"),
            "verify_login": not _flag(options, "no_verify_login"),
            "calibrate_period_time": not _flag(options, "no_calibrate_period_time"),
        }
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="setup_account",
            params=params,
            action="account set",
            should_preload_runtime_context=False,
        )

    return _error_spec(raw, f"未知命令 `account {argv[1]}`。", help_topic="account")


def _parse_preferences(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return _help_spec(raw, argv, "preferences")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "preferences")
    if sub in {"get", "show", "status"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="preferences",
            params={"action": "get"},
            action="preferences get",
            should_preload_runtime_context=False,
        )

    options, _, error = _parse_options(argv[2:])
    if error:
        return _error_spec(raw, error, help_topic="preferences")

    if sub == "set":
        params = {
            "action": "set",
            "library_location": _string_option(options, "library_location"),
            "library_seat_no": _string_option(options, "library_seat_no"),
        }
        if not params["library_location"] and not params["library_seat_no"]:
            return _error_spec(
                raw,
                "请至少提供 `--library-location` 或 `--library-seat-no`。",
                help_topic="preferences",
            )
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="preferences",
            params=params,
            action="preferences set",
            should_preload_runtime_context=False,
        )

    if sub == "clear":
        clear_location = _flag(options, "library_location")
        clear_seat_no = _flag(options, "library_seat_no")
        if not clear_location and not clear_seat_no:
            clear_location = True
            clear_seat_no = True
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="preferences",
            params={
                "action": "clear",
                "clear_library_location": clear_location,
                "clear_library_seat_no": clear_seat_no,
            },
            action="preferences clear",
            should_preload_runtime_context=False,
        )

    return _error_spec(
        raw,
        f"未知命令 `preferences {argv[1]}`。",
        help_topic="preferences",
    )


def _parse_grade(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) < 2 or argv[1] not in {"list", "gpa"}:
        return _error_spec(raw, "使用 grade list 或 grade gpa。", help_topic="grade")
    options, extra, error = _parse_options(argv[2:], reject_duplicates=True)
    if error or extra or set(options) - ({"page"} if argv[1] == "list" else set()):
        return _error_spec(raw, error or "成绩命令包含不支持的参数。", help_topic="grade")
    page = options.get("page", "1")
    if isinstance(page, bool) or not re.fullmatch(r"[1-9]\d{0,3}", str(page)):
        return _error_spec(raw, "--page 需要 1 到 9999 的整数。", help_topic="grade")
    return CliCommandSpec(raw, argv, "grade_query", {"view": argv[1], "page": int(page)},
                          f"grade {argv[1]}", False)

def _parse_schedule(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return _help_spec(raw, argv, "schedule")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "schedule")

    options, _, error = _parse_options(argv[2:])
    if error:
        return _error_spec(raw, error, help_topic="schedule")

    if sub == "sync":
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="sync_schedule",
            params={
                "xn": _string_option(options, "xn"),
                "xq": _string_option(options, "xq"),
                "auto_calibrate": not _flag(options, "no_auto_calibrate"),
            },
            action="schedule sync",
            should_preload_runtime_context=True,
        )

    if sub in {"now", "current"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="schedule_query",
            params={
                "view": "current",
                "timezone": _string_option(options, "timezone") or "Asia/Shanghai",
                "auto_calibrate": not _flag(options, "no_auto_calibrate"),
            },
            action=f"schedule {sub}",
            should_preload_runtime_context=True,
        )

    if sub == "day":
        date = _string_option(options, "date") or _string_option(options, "target_date")
        if not date:
            return _error_spec(raw, "缺少参数 `--date YYYY-MM-DD`。", help_topic="schedule")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="schedule_query",
            params={
                "view": "day",
                "target_date": date,
                "timezone": _string_option(options, "timezone") or "Asia/Shanghai",
                "auto_calibrate": not _flag(options, "no_auto_calibrate"),
            },
            action="schedule day",
            should_preload_runtime_context=True,
        )

    if sub in {"week", "full"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="schedule_query",
            params={
                "view": sub,
                "timezone": _string_option(options, "timezone") or "Asia/Shanghai",
                "auto_calibrate": not _flag(options, "no_auto_calibrate"),
            },
            action=f"schedule {sub}",
            should_preload_runtime_context=True,
        )

    return _error_spec(raw, f"未知命令 `schedule {argv[1]}`。", help_topic="schedule")


def _parse_course(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return _help_spec(raw, argv, "course")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "course")

    options, _, error = _parse_options(argv[2:])
    if error:
        return _error_spec(raw, error, help_topic="course")

    if sub in {"status", "query"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="course_selection_query",
            params={
                "view": "status",
                "xktype": _string_option(options, "xktype") or "2",
            },
            action="course status",
            should_preload_runtime_context=True,
        )

    if sub == "submit":
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="course_selection_submit",
            params={"payload_json": _string_option(options, "payload_json")},
            action="course submit",
            should_preload_runtime_context=False,
        )

    if sub == "monitor":
        if len(argv) == 2:
            return _error_spec(raw, "缺少 monitor 子命令：config/once/run/notify-test。", help_topic="course")
        monitor_sub = argv[2].lower()
        monitor_options, _, monitor_error = _parse_options(argv[3:])
        if monitor_error:
            return _error_spec(raw, monitor_error, help_topic="course")
        if monitor_sub == "config":
            return CliCommandSpec(
                raw=raw,
                argv=argv,
                resolved_tool="course_monitor_config",
                params={
                    "config_json": _string_option(monitor_options, "config_json"),
                    "merge": not _flag(monitor_options, "replace"),
                },
                action="course monitor config",
                should_preload_runtime_context=False,
            )
        if monitor_sub in {"once", "check"}:
            return CliCommandSpec(
                raw=raw,
                argv=argv,
                resolved_tool="course_monitor_once",
                params={
                    "config_json": _string_option(monitor_options, "config_json"),
                    "send_notifications": not _flag(monitor_options, "no_notify"),
                },
                action="course monitor once",
                should_preload_runtime_context=True,
            )
        if monitor_sub == "run":
            max_checks, error = _int_option(monitor_options, "max_checks", 1)
            if error:
                return _error_spec(raw, error, help_topic="course")
            duration_seconds, error = _int_option(monitor_options, "duration_seconds", 0)
            if error:
                return _error_spec(raw, error, help_topic="course")
            return CliCommandSpec(
                raw=raw,
                argv=argv,
                resolved_tool="course_monitor_run",
                params={
                    "config_json": _string_option(monitor_options, "config_json"),
                    "max_checks": max_checks,
                    "duration_seconds": duration_seconds,
                    "send_notifications": not _flag(monitor_options, "no_notify"),
                },
                action="course monitor run",
                should_preload_runtime_context=True,
            )
        if monitor_sub in {"notify-test", "notify_test", "test-notify", "test"}:
            return CliCommandSpec(
                raw=raw,
                argv=argv,
                resolved_tool="course_monitor_notify_test",
                params={"config_json": _string_option(monitor_options, "config_json")},
                action="course monitor notify-test",
                should_preload_runtime_context=False,
            )
        return _error_spec(raw, "monitor 子命令仅支持 config/once/run/notify-test。", help_topic="course")

    if sub in {"schema", "contract"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="smart_course_selection",
            params={"mode": "schema"},
            action=f"course {sub}",
            should_preload_runtime_context=False,
        )

    if sub in {"filter", "options", "select", "plan", "smart", "recommend"}:
        candidates_json = _string_option(options, "candidates_json")
        if candidates_json:
            top_k, error = _int_option(options, "top_k", 10)
            if error:
                return _error_spec(raw, error, help_topic="course")
            return CliCommandSpec(
                raw=raw,
                argv=argv,
                resolved_tool="course_selection_plan",
                params={
                    "candidates_json": candidates_json,
                    "existing_schedule_json": _string_option(options, "existing_schedule_json"),
                    "preferences_json": _string_option(options, "preferences_json"),
                    "top_k": top_k,
                },
                action="course plan",
                should_preload_runtime_context=False,
            )

        source_path = (
            _string_option(options, "source")
            or _string_option(options, "source_path")
            or _string_option(options, "excel")
            or _string_option(options, "excel_path")
            or _string_option(options, "json")
            or _string_option(options, "json_path")
            or _string_option(options, "file")
        )
        user_class = _string_option(options, "class") or _string_option(options, "user_class")
        if not source_path:
            return _error_spec(raw, "缺少参数 `--excel <Excel文件路径>` 或 `--source <文件路径>`。", help_topic="course")
        if not user_class:
            return _error_spec(raw, "缺少参数 `--class <班级>`，例如 `--class 25软工1`。", help_topic="course")

        target_days, error = _int_option(options, "target_days", 3)
        if error:
            return _error_spec(raw, error, help_topic="course")
        top_k, error = _int_option(options, "top_k", 3)
        if error:
            return _error_spec(raw, error, help_topic="course")
        max_combinations, error = _int_option(options, "max_combinations", 200000)
        if error:
            return _error_spec(raw, error, help_topic="course")

        mode = "filter" if sub in {"filter", "options"} else "plan"
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="smart_course_selection",
            params={
                "source_path": source_path,
                "user_class": user_class,
                "sheet_name": _string_option(options, "sheet") or _string_option(options, "sheet_name") or "2026-2027-1学期",
                "semester": _string_option(options, "semester"),
                "mode": mode,
                "like_early8": _flag(options, "like_early8"),
                "avoid_early8": _flag(options, "avoid_early8"),
                "compact_days": _flag(options, "compact_days"),
                "target_days": target_days,
                "avoid_evening": _flag(options, "avoid_evening"),
                "allow_unscheduled": not _flag(options, "no_unscheduled"),
                "include_common": not _flag(options, "no_common"),
                "include_course_options": _flag(options, "include_options") or mode == "filter",
                "top_k": top_k,
                "max_combinations": max_combinations,
            },
            action=f"course {sub}",
            should_preload_runtime_context=False,
        )

    return _error_spec(raw, f"未知命令 `course {argv[1]}`。", help_topic="course")


def _parse_library(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return _help_spec(raw, argv, "library")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "library")

    options, positionals, error = _parse_options(argv[2:])
    if error:
        return _error_spec(raw, error, help_topic="library")

    common = {
        "location",
        "area_id",
        "date",
        "target_date",
        "time",
        "preferred_time",
        "end_time",
        "preferred_end_time",
    }
    allowed_by_action = {
        "locations": {"date", "target_date"},
        "areas": {"date", "target_date"},
        **{name: common for name in ("seats", "seat", "available", "free")},
        "plan": common | {"seat_no"},
        **{
            name: common
            | {
                "seat_no",
                "end_policy",
                "retry_until",
                "retry_interval_seconds",
                "max_attempts",
            }
            for name in ("reserve", "book")
        },
        "current": set(),
        "now": set(),
        "operation-status": set(),
        "records": {"record_type", "page", "limit"},
        "history": {"record_type", "page", "limit"},
        "signin": {"record_id"},
        "checkin": {"record_id"},
        "cancel": {"record_id", "record_type"},
    }
    unknown = set(options) - allowed_by_action.get(sub, set())
    if unknown or positionals:
        return _error_spec(
            raw,
            "不支持的图书馆参数：" + ", ".join(sorted(unknown) + positionals),
            help_topic="library",
        )
    for key, value in options.items():
        if value is True or not str(value).strip():
            return _error_spec(
                raw, f"--{key.replace('_', '-')} 缺少值。", help_topic="library"
            )
    if sub == "operation-status":
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool=None,
            params={},
            action="library operation-status",
            should_preload_runtime_context=False,
        )
    for short, long in (
        ("date", "target_date"),
        ("time", "preferred_time"),
        ("end_time", "preferred_end_time"),
    ):
        if short in options and long in options and options[short] != options[long]:
            return _error_spec(
                raw, f"--{short} 与 --{long} 冲突。", help_topic="library"
            )
    if "location" in options and "area_id" in options:
        return _error_spec(
            raw, "--location 与 --area-id 请选择一个。", help_topic="library"
        )
    for key in ("time", "preferred_time", "end_time", "preferred_end_time"):
        if key in options:
            if key in {"end_time", "preferred_end_time"} and options[key] == "到最晚":
                if options.get("end_policy") not in (None, "server_full_slot"):
                    return _error_spec(
                        raw,
                        "到最晚需要 --end-policy server_full_slot。",
                        help_topic="library",
                    )
                options.pop(key)
                options["end_policy"] = "server_full_slot"
                continue
            from campus_core.seat_reservation import SeatReservationMixin

            try:
                options[key] = SeatReservationMixin._reservation_time(options[key])
            except RuntimeError as exc:
                return _error_spec(raw, str(exc), help_topic="library")
    date_text = _string_option(options, "date") or _string_option(
        options, "target_date"
    )
    if date_text:
        from datetime import date

        try:
            if date.fromisoformat(date_text).isoformat() != date_text:
                raise ValueError
        except ValueError:
            return _error_spec(raw, "日期必须为 YYYY-MM-DD。", help_topic="library")
    end_time = _string_option(options, "end_time") or _string_option(
        options, "preferred_end_time"
    )
    policy = _string_option(options, "end_policy") or (
        "explicit_end" if end_time else ""
    )
    if policy and policy not in {"ask", "explicit_end", "server_full_slot"}:
        return _error_spec(
            raw,
            "end-policy 仅支持 ask、explicit_end、server_full_slot。",
            help_topic="library",
        )
    if policy == "server_full_slot" and end_time:
        return _error_spec(
            raw,
            "完整时段与 --end-time 冲突，请选择一种结束策略。",
            help_topic="library",
        )

    if sub in {"locations", "areas"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="library_query",
            params={
                "view": "locations",
                "target_date": _string_option(options, "date") or _string_option(options, "target_date"),
            },
            action="library locations",
            should_preload_runtime_context=True,
        )
    if sub in {"seats", "seat", "available", "free", "plan"}:
        target_date = _string_option(options, "date") or _string_option(options, "target_date")
        preferred_time = _string_option(options, "time") or _string_option(options, "preferred_time")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="library_query",
            params={
                "view": "plan" if sub == "plan" else "seats",
                "seat_no": _string_option(options, "seat_no"),
                "location": _string_option(options, "location"),
                "area_id": _string_option(options, "area_id"),
                "target_date": target_date,
                "preferred_time": preferred_time or "08:00",
                "preferred_end_time": _string_option(options, "end_time") or _string_option(options, "preferred_end_time"),
                "defaulted_fields": [
                    field
                    for field, defaulted in (("date", not target_date), ("start_time", not preferred_time))
                    if defaulted
                ],
            },
            action=f"library {sub}",
            should_preload_runtime_context=True,
        )
    if sub in {"current", "now"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="library_query",
            params={"view": "current"},
            action=f"library {sub}",
            should_preload_runtime_context=True,
        )
    if sub in {"records", "history"}:
        page, error = _int_option(options, "page", 1)
        if error:
            return _error_spec(raw, error, help_topic="library")
        limit, error = _int_option(options, "limit", 20)
        if error:
            return _error_spec(raw, error, help_topic="library")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="library_query",
            params={
                "view": "records",
                "record_type": _string_option(options, "record_type") or "1",
                "page": page,
                "limit": limit,
            },
            action=f"library {sub}",
            should_preload_runtime_context=True,
        )
    if sub in {"reserve", "book"}:
        retry_interval, error = _int_option(options, "retry_interval_seconds", 2)
        if error:
            return _error_spec(raw, error, help_topic="library")
        max_attempts, error = _int_option(options, "max_attempts", 1)
        if error:
            return _error_spec(raw, error, help_topic="library")
        preferred_end_time = _string_option(options, "end_time") or _string_option(
            options, "preferred_end_time"
        )
        end_policy = _string_option(options, "end_policy")
        if preferred_end_time and not end_policy:
            end_policy = "explicit_end"
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="library_reserve",
            params={
                "location": _string_option(options, "location")
                or _string_option(options, "area_id"),
                "seat_no": _string_option(options, "seat_no"),
                "target_date": _string_option(options, "date")
                or _string_option(options, "target_date"),
                "preferred_time": _string_option(options, "time")
                or _string_option(options, "preferred_time"),
                "preferred_end_time": preferred_end_time,
                "end_policy": end_policy,
                "retry_until": _string_option(options, "retry_until"),
                "retry_interval_seconds": retry_interval,
                "max_attempts": max_attempts,
            },
            action=f"library {sub}",
            should_preload_runtime_context=True,
        )
    if sub in {"signin", "checkin"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="library_auto_signin",
            params={"record_id": _string_option(options, "record_id")},
            action=f"library {sub}",
            should_preload_runtime_context=True,
        )
    if sub == "cancel":
        record_id = _string_option(options, "record_id")
        if not record_id:
            return _error_spec(raw, "缺少参数 `--record-id`。", help_topic="library")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="library_cancel",
            params={
                "record_id": record_id,
                "record_type": _string_option(options, "record_type") or "auto",
            },
            action="library cancel",
            should_preload_runtime_context=True,
        )

    return _error_spec(raw, f"未知命令 `library {argv[1]}`。", help_topic="library")


def _parse_seminar(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return _help_spec(raw, argv, "seminar")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "seminar")

    if sub == "groups":
        return _parse_seminar_groups(raw, argv)

    options, _, error = _parse_options(argv[2:])
    if error:
        return _error_spec(raw, error, help_topic="seminar")

    if sub == "filters":
        members, error = _int_option(options, "members", 0)
        if error:
            return _error_spec(raw, error, help_topic="seminar")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="seminar_query",
            params={
                "view": "filters",
                "target_date": _string_option(options, "date") or _string_option(options, "target_date"),
                "members": members,
            },
            action="seminar filters",
            should_preload_runtime_context=True,
        )

    if sub in {"rooms", "detail", "records", "signin-tasks", "signin_tasks"}:
        params: dict[str, Any] = {
            "view": "rooms",
            "target_date": _string_option(options, "date") or _string_option(options, "target_date"),
            "members": 0,
            "name": _string_option(options, "name"),
            "room": _string_option(options, "room"),
            "start_time": _string_option(options, "start") or _string_option(options, "start_time"),
            "end_time": _string_option(options, "end") or _string_option(options, "end_time"),
            "library_ids": _string_option(options, "library_ids"),
            "library_names": _string_option(options, "library_names"),
            "floor_ids": _string_option(options, "floor_ids"),
            "floor_names": _string_option(options, "floor_names"),
            "category_ids": _string_option(options, "category_ids"),
            "category_names": _string_option(options, "category_names"),
            "boutique_ids": _string_option(options, "boutique_ids"),
            "boutique_names": _string_option(options, "boutique_names"),
            "page": 1,
            "area_id": _string_option(options, "area_id"),
            "record_type": _string_option(options, "record_type") or "1",
            "limit": 20,
            "mode": _string_option(options, "mode") or "books",
            "status": _string_option(options, "status"),
        }
        members, error = _int_option(options, "members", 0)
        if error:
            return _error_spec(raw, error, help_topic="seminar")
        params["members"] = members
        page, error = _int_option(options, "page", 1)
        if error:
            return _error_spec(raw, error, help_topic="seminar")
        params["page"] = page
        limit, error = _int_option(options, "limit", 20)
        if error:
            return _error_spec(raw, error, help_topic="seminar")
        params["limit"] = limit

        if sub == "detail":
            if not params["area_id"]:
                return _error_spec(raw, "缺少参数 `--area-id`。", help_topic="seminar")
            params["view"] = "detail"
        elif sub == "records":
            params["view"] = "records"
        elif sub in {"signin-tasks", "signin_tasks"}:
            params["view"] = "signin_tasks"
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="seminar_query",
            params=params,
            action=f"seminar {sub}",
            should_preload_runtime_context=True,
        )

    if sub == "reserve":
        if not (_string_option(options, "area_id")):
            return _error_spec(raw, "缺少参数 `--area-id`。", help_topic="seminar reserve")
        is_open, error = _int_option(options, "is_open", 0)
        if error:
            return _error_spec(raw, error, help_topic="seminar reserve")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="seminar_reserve",
            params={
                "area_id": _string_option(options, "area_id"),
                "target_date": _string_option(options, "date") or _string_option(options, "target_date"),
                "start_time": _string_option(options, "start") or _string_option(options, "start_time"),
                "end_time": _string_option(options, "end") or _string_option(options, "end_time"),
                "end_date": _string_option(options, "end_date"),
                "title": _string_option(options, "title"),
                "title_id": _string_option(options, "title_id"),
                "content": _string_option(options, "content", strip=False),
                "mobile": _string_option(options, "mobile"),
                "group_name": _string_option(options, "group_name"),
                "member_ids": _string_option(options, "member_ids"),
                "is_open": is_open,
                "cate_id": _string_option(options, "cate_id"),
                "time_ranges_json": _string_option(options, "time_ranges_json", strip=False),
            },
            action="seminar reserve",
            should_preload_runtime_context=True,
        )

    if sub in {"signin", "checkin"}:
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="seminar_signin",
            params={
                "record_id": _string_option(options, "record_id"),
                "auto_scan": _flag(options, "auto_scan"),
            },
            action=f"seminar {sub}",
            should_preload_runtime_context=True,
        )

    if sub == "cancel":
        record_id = _string_option(options, "record_id")
        if not record_id:
            return _error_spec(raw, "缺少参数 `--record-id`。", help_topic="seminar")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="seminar_cancel",
            params={"record_id": record_id},
            action="seminar cancel",
            should_preload_runtime_context=True,
        )

    return _error_spec(raw, f"未知命令 `seminar {argv[1]}`。", help_topic="seminar")


def _parse_seminar_groups(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 2:
        return _help_spec(raw, argv, "seminar")

    action = argv[2].lower()
    options, _, error = _parse_options(argv[3:])
    if error:
        return _error_spec(raw, error, help_topic="seminar")

    if action == "list":
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="seminar_group",
            params={"action": "list"},
            action="seminar groups list",
            should_preload_runtime_context=True,
        )

    if action == "save":
        group_name = _string_option(options, "group_name")
        if not group_name:
            return _error_spec(raw, "缺少参数 `--group-name`。", help_topic="seminar")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="seminar_group",
            params={
                "action": "save",
                "group_name": group_name,
                "member_ids": _string_option(options, "member_ids"),
                "note": _string_option(options, "note", strip=False),
            },
            action="seminar groups save",
            should_preload_runtime_context=True,
        )

    if action == "delete":
        group_name = _string_option(options, "group_name")
        if not group_name:
            return _error_spec(raw, "缺少参数 `--group-name`。", help_topic="seminar")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="seminar_group",
            params={"action": "delete", "group_name": group_name},
            action="seminar groups delete",
            should_preload_runtime_context=True,
        )

    return _error_spec(raw, f"未知命令 `seminar groups {argv[2]}`。", help_topic="seminar")


def _parse_calibration(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return _help_spec(raw, argv, "calibration")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "calibration")
    if sub != "set":
        return _error_spec(raw, f"未知命令 `calibration {argv[1]}`。", help_topic="calibration")

    options, _, error = _parse_options(argv[2:])
    if error:
        return _error_spec(raw, error, help_topic="calibration")
    missing = _missing_required(options, "data", "cookie")
    if missing:
        return _error_spec(raw, missing, help_topic="calibration")

    return CliCommandSpec(
        raw=raw,
        argv=argv,
        resolved_tool="set_calibration_source",
        params={
            "data": _string_option(options, "data", strip=False),
            "cookie": _string_option(options, "cookie", strip=False),
            "user_agent": _string_option(options, "user_agent", strip=False),
        },
        action="calibration set",
        should_preload_runtime_context=False,
    )


def _parse_yunfz(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    """Parse yunfz (河宝社区) commands."""
    if len(argv) == 1:
        return _help_spec(raw, argv, "yunfz")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "yunfz")

    options, _, error = _parse_options(argv[2:])
    if error:
        return _error_spec(raw, error, help_topic="yunfz")

    page, error = _int_option(options, "page", 1)
    if error:
        return _error_spec(raw, error, help_topic="yunfz")
    page_size, error = _int_option(options, "page_size", 20)
    if error:
        return _error_spec(raw, error, help_topic="yunfz")

    if sub in {"leave", "请假"}:
        view = _string_option(options, "view") or "list"
        leave_id = _string_option(options, "leave_id") or _string_option(options, "id")
        if view == "detail" and not leave_id:
            return _error_spec(raw, "view=detail 时需要参数 `--leave-id`。", help_topic="yunfz")
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="yunfz_leave_query",
            params={
                "view": view,
                "leave_id": leave_id,
                "page": page,
                "page_size": page_size,
            },
            action=f"yunfz leave {view}",
            should_preload_runtime_context=True,
        )

    if sub in {"signin", "签到"}:
        view = _string_option(options, "view") or "list"
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="yunfz_signin_query",
            params={
                "view": view,
                "page": page,
                "page_size": page_size,
            },
            action=f"yunfz signin {view}",
            should_preload_runtime_context=True,
        )

    if sub in {"checksleep", "查寝"}:
        view = _string_option(options, "view") or "list"
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="yunfz_checksleep_query",
            params={
                "view": view,
                "page": page,
                "page_size": page_size,
            },
            action=f"yunfz checksleep {view}",
            should_preload_runtime_context=True,
        )

    if sub in {"activity", "活动"}:
        view = _string_option(options, "view") or "list"
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="yunfz_activity_query",
            params={
                "view": view,
                "page": page,
                "page_size": page_size,
            },
            action=f"yunfz activity {view}",
            should_preload_runtime_context=True,
        )

    if sub in {"collection", "收集", "info"}:
        view = _string_option(options, "view") or "list"
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="yunfz_collection_query",
            params={
                "view": view,
                "page": page,
                "page_size": page_size,
            },
            action=f"yunfz collection {view}",
            should_preload_runtime_context=True,
        )

    return _error_spec(raw, f"未知命令 `yunfz {argv[1]}`。", help_topic="yunfz")


def _help_spec(raw: str, argv: tuple[str, ...], topic: str) -> CliCommandSpec:
    return CliCommandSpec(
        raw=raw,
        argv=argv,
        resolved_tool=None,
        params={},
        action=f"help {topic}".strip(),
        should_preload_runtime_context=False,
        is_help=True,
        help_topic=topic,
    )


def _system_status_spec(raw: str, argv: tuple[str, ...], action: str) -> CliCommandSpec:
    return CliCommandSpec(
        raw=raw,
        argv=argv,
        resolved_tool="system_status",
        params={},
        action=action,
        should_preload_runtime_context=False,
    )


def _parse_empty_classroom(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    """空教室 <查询|同步|校区|楼房>"""
    if len(argv) < 2:
        return _error_spec(raw, "空教室命令: 空教室 <查询|同步|校区|楼房> ...", help_topic="empty_classroom")
    sub = argv[1].lower() if len(argv) > 1 else ""
    options, _, _ = _parse_options(argv[2:])

    if sub in ("查询", "query", "free"):
        params = {"view": options.get("view", "free"),
                "target_date": options.get("target_date", ""),
                "saved_session_only": _bool_opt(options, "saved_session_only"),
                "term_code": options.get("term_code", options.get("学期", "")),
                "week": _int_opt(options, "week", "周", 0),
                "day_of_week": _int_opt(options, "day_of_week", "星期", 0),
                "period": _int_opt(options, "period", "大节", 0),
                "campus_code": options.get("campus_code", options.get("校区", "")),
                "building_code": options.get("building_code", options.get("楼房", "")),
                "campus_text": options.get("campus_text", ""),
                "building_text": options.get("building_text", ""),
                "classroom_text": options.get("classroom_text", ""),
                "type_code": options.get("type_code", ""),
                "min_capacity": _int_opt(options, "min_capacity", default=0),
                "keyword": options.get("keyword", ""),
                "room_id": options.get("room_id", ""),
                "freshness": options.get("freshness", "cache_first"),
                "force_refresh": _bool_opt(options, "force_refresh", "强制刷新"),
                "ttl_seconds": _int_opt(options, "ttl_seconds", default=300),
                "max_stale_seconds": _int_opt(options, "max_stale_seconds", default=86400),
            }
        return CliCommandSpec(
            raw=raw,
            argv=argv,
            resolved_tool="empty_classroom_query",
            params=params,
            action="查询空教室",
            should_preload_runtime_context=True,
        )

    if sub in ("同步", "sync"):
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="empty_classroom_sync",
            params={"term_code": options.get("term_code", options.get("学期", "")),
                "campus_code": options.get("campus_code", options.get("校区", "")),
                "building_code": options.get("building_code", options.get("楼房", "")),
                "type_code": options.get("type_code", ""),
                "force_refresh": _bool_opt(options, "force_refresh", "强制刷新"),
            }, action="同步教室课表", should_preload_runtime_context=True)

    if sub in ("校区", "campuses"):
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="empty_classroom_query",
            params={"view": "campuses"}, action="查看校区", should_preload_runtime_context=True)

    if sub in ("楼房", "buildings"):
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="empty_classroom_query",
            params={"view": "buildings", "campus_code": options.get("campus_code", options.get("校区", "")),
                "campus_text": options.get("campus_text", "")},
            action="查看楼房", should_preload_runtime_context=True)

    return _error_spec(raw, f"不支持: {sub}，支持 查询/同步/校区/楼房", help_topic="empty_classroom")


def _parse_resource(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    """资源 <搜索|解析|同步|统计>"""
    if len(argv) < 2:
        return _error_spec(raw, "资源命令: 资源 <搜索|解析|同步|统计> ...", help_topic="resource")
    sub = argv[1].lower() if len(argv) > 1 else ""
    options, _, _ = _parse_options(argv[2:])

    if sub in ("搜索", "search"):
        q = " ".join(argv[2:]) if len(argv) > 2 else options.get("query", "")
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="resource_registry_query",
            params={"view": "search", "query": q, "resource_type": options.get("resource_type", ""),
                "campus_code": options.get("campus_code", ""), "building_code": options.get("building_code", ""),
                "limit": _int_opt(options, "limit", "", 20)},
            action="搜索资源", should_preload_runtime_context=False)

    if sub in ("解析", "resolve"):
        q = " ".join(argv[2:]) if len(argv) > 2 else options.get("query", "")
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="resource_registry_query",
            params={"view": "resolve", "query": q, "resource_type": options.get("resource_type", ""),
                "campus_code": options.get("campus_code", ""), "building_code": options.get("building_code", "")},
            action="解析资源", should_preload_runtime_context=False)

    if sub in ("同步", "sync"):
        scope = options.get("scope", "all")
        scope_map = {"教室": "classrooms", "图书馆": "library", "研讨室": "seminar", "全部": "all"}
        if len(argv) > 2:
            scope = scope_map.get(argv[2], scope)
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="resource_registry_sync",
            params={"scope": scope, "force_refresh": _bool_opt(options, "force_refresh", "强制刷新")},
            action="同步资源", should_preload_runtime_context=True)

    if sub in ("统计", "stats"):
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="resource_registry_query",
            params={"view": "stats"}, action="查看统计", should_preload_runtime_context=False)

    return _error_spec(raw, f"不支持: {sub}，支持 搜索/解析/同步/统计", help_topic="resource")


_YUKETANG_LESSON_FORBIDDEN = {
    "ppt": "ppt",
    "si": "si",
    "progress": "si",
    "paper": "paper",
}
_YUKETANG_LESSON_MISPLACED = {
    "x_access_token": "--x-access-token 属于 exam 配置，且必须私聊单独发送",
    "master": "--master 属于 exam 配置",
    "slave": "--slave 属于 exam 配置",
}
_YUKETANG_EXAM_FORBIDDEN = {
    "ppt": "ppt",
    "paper": "paper",
    "si": "si",
    "progress": "si",
}
_YUKETANG_LIST_SCOPES = {
    "whitelist": "lesson_whitelist",
    "白名单": "lesson_whitelist",
    "blacklist": "lesson_blacklist",
    "黑名单": "lesson_blacklist",
}


def _yuketang_forbidden_error(raw: str, options: dict[str, Any], forbidden: dict[str, str]) -> str | None:
    for key, _ in forbidden.items():
        if key in options:
            return (
                "课件 PDF、PPT 进度、试卷文件推送已整体停用，不可配置"
                f"（`--{key.replace('_', '-')}` 已冻结为关闭）。"
            )
    return None


def _parse_yuketang(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 1:
        return _help_spec(raw, argv, "yuketang")

    sub = argv[1].lower()
    if sub in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "yuketang")

    if sub in {"status", "状态", "enable", "disable", "启用", "停用", "logout", "退出登录"} and len(argv) != 2:
        return _error_spec(raw, "该命令不接受额外参数。", help_topic="yuketang")

    if sub in {"status", "状态"}:
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_status", params={},
            action="yuketang status", should_preload_runtime_context=False,
        )

    if sub in {"courses", "课程"}:
        if len(argv) != 2:
            return _error_spec(raw, "用法: yuketang courses。", help_topic="yuketang")
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="yuketang_courses", params={},
                              action="yuketang courses", should_preload_runtime_context=False)

    if sub == "browse":
        options, _, error = _parse_yuketang_options(argv[2:], {"course", "page", "view", "query"})
        page = _string_option(options, "page") or "1"
        view = _string_option(options, "view") or "available"
        query = _string_option(options, 'query')
        if error or len(query) > 128 or any(ord(c) < 32 for c in query) or not re.fullmatch(r"[1-9][0-9]{0,3}", page) or view not in {"available", "all"}:
            return _error_spec(raw, error or "用法: yuketang browse [--course 名称] [--page 正整数] [--view available|all]。", help_topic="yuketang")
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="yuketang_browse",
                              params={"course": _string_option(options, "course"), "page": int(page), "view": view, "query": query},
                              action="yuketang browse", should_preload_runtime_context=False)

    if sub == "activity":
        options, _, error = _parse_yuketang_options(argv[3:], {"classroom_id", "type", "id"})
        if (len(argv) < 3 or argv[2] != "show" or error or set(options) != {"classroom_id", "type", "id"}
                or options.get("type") not in {"quiz", "exam"}
                or any(not re.fullmatch(r"[1-9][0-9]{0,17}", _string_option(options, key)) for key in ("classroom_id", "id"))):
            return _error_spec(raw, error or "活动详情需要准确班级、quiz/exam类型及活动编号；可先发送“开始考试”选择。", help_topic="yuketang")
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="yuketang_activity_show", params=options,
                              action="yuketang activity show", should_preload_runtime_context=False)

    if sub in {"login", "登录"}:
        options, _, error = _parse_yuketang_options(argv[2:], {"force"}, flags=frozenset({"force"}))
        if error:
            return _error_spec(raw, error, help_topic="yuketang")
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_login",
            params={"force": _flag(options, "force")},
            action="yuketang login", should_preload_runtime_context=False,
        )

    if sub in {"account", "账号"}:
        if len(argv) < 3 or argv[2].lower() not in {"set", "bind", "绑定", "设置"}:
            return _error_spec(
                raw,
                "用法: yuketang account set --account <手机号> --password '<密码>'（仅私聊）。",
                help_topic="yuketang",
            )
        options, _, error = _parse_yuketang_options(argv[3:], {"account", "password"})
        if error:
            return _error_spec(raw, error, help_topic="yuketang")
        missing = _missing_required(options, "account", "password")
        if missing:
            return _error_spec(raw, missing, help_topic="yuketang")
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_account_set",
            params={
                "account": _string_option(options, "account"),
                "password": _string_option(options, "password", strip=False),
            },
            action="yuketang account set", should_preload_runtime_context=False,
        )

    if sub in {"enable", "disable", "启用", "停用"}:
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_set_enabled",
            params={"enabled": "on" if sub in {"enable", "启用"} else "off"},
            action=f"yuketang {sub}", should_preload_runtime_context=False,
        )

    if sub in {"logout", "退出登录"}:
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_logout", params={},
            action="yuketang logout", should_preload_runtime_context=False,
        )

    if sub in {"config", "配置"}:
        topic = argv[3].lower() if len(argv) > 3 else ""
        if (len(argv) not in {3, 4} or argv[2].lower() not in {"show", "查看"}
                or topic not in {"", "all", "全部", "lesson", "课堂", "exam", "考试", "other", "其他"}):
            return _error_spec(raw, "用法: yuketang config show [lesson|exam|other]。", help_topic="yuketang")
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_config_show",
            params={"topic": topic}, action="yuketang config show",
            should_preload_runtime_context=False,
        )

    if sub in {"domain", "域名"}:
        if len(argv) < 3 or argv[2].lower() not in {"set", "设置"}:
            return _error_spec(raw, "用法: yuketang domain set --domain <www|pro|changjiang|huanghe>。", help_topic="yuketang")
        options, _, error = _parse_yuketang_options(argv[3:], {"domain"})
        if error:
            return _error_spec(raw, error, help_topic="yuketang")
        domain = _string_option(options, "domain")
        if not domain:
            return _error_spec(raw, "缺少参数 `--domain <www|pro|changjiang|huanghe>`。", help_topic="yuketang")
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_domain_set",
            params={"domain": domain}, action="yuketang domain set",
            should_preload_runtime_context=False,
        )

    if sub in {"lesson", "课堂"}:
        return _parse_yuketang_lesson(raw, argv)
    if sub in {"exam", "考试"}:
        return _parse_yuketang_exam(raw, argv)
    if sub == "quiz":
        return _parse_yuketang_quiz(raw, argv)
    if sub in {"codes", "code", "邀请码"}:
        return _parse_yuketang_listop(raw, argv, scope="codes", help_topic="yuketang")

    return _error_spec(raw, f"未知命令 `yuketang {argv[1]}`。", help_topic="yuketang")


def _parse_yuketang_lesson(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 2:
        return _help_spec(raw, argv, "yuketang lesson")

    verb = argv[2].lower()
    if verb in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "yuketang lesson")

    if verb in {"set", "设置"}:
        options, _, error = _parse_yuketang_options(
            argv[3:], {"auto_enter", "auto_answer", "llm", "subjective", "enter_delay"}
            | set(_YUKETANG_LESSON_FORBIDDEN) | set(_YUKETANG_LESSON_MISPLACED),
        )
        if error:
            return _error_spec(raw, error, help_topic="yuketang lesson")
        forbidden = _yuketang_forbidden_error(raw, options, _YUKETANG_LESSON_FORBIDDEN)
        if forbidden:
            return _error_spec(raw, forbidden, help_topic="yuketang lesson")
        for key, message in _YUKETANG_LESSON_MISPLACED.items():
            if key in options:
                return _error_spec(raw, f"{message}。", help_topic="yuketang lesson")
        known = {"auto_enter", "auto_answer", "llm", "subjective", "enter_delay"}
        if not (known & options.keys()):
            return _error_spec(
                raw,
                "没有可配置项。支持 --auto-enter/--auto-answer/--llm/--subjective/--enter-delay。",
                help_topic="yuketang lesson",
            )
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_lesson_set",
            params={
                "auto_enter": _string_option(options, "auto_enter"),
                "auto_answer": _string_option(options, "auto_answer"),
                "llm": _string_option(options, "llm"),
                "subjective": _string_option(options, "subjective"),
                "enter_delay": _string_option(options, "enter_delay"),
            },
            action="yuketang lesson set", should_preload_runtime_context=False,
        )

    if verb in _YUKETANG_LIST_SCOPES:
        return _parse_yuketang_listop(raw, argv, scope=_YUKETANG_LIST_SCOPES[verb], help_topic="yuketang lesson")

    if verb in {"start-time", "starttime", "进班时间"}:
        if len(argv) < 4 or argv[3].lower() not in {"set", "clear", "设置", "清除"}:
            return _error_spec(
                raw,
                "用法: yuketang lesson start-time set --course <课程名> --slots \"1=08:00,2=13:30\" "
                "或 yuketang lesson start-time clear --course <课程名>。",
                help_topic="yuketang lesson",
            )
        op = "set" if argv[3].lower() in {"set", "设置"} else "clear"
        options, _, error = _parse_yuketang_options(argv[4:], {"course", "slots"} if op == "set" else {"course"})
        if error:
            return _error_spec(raw, error, help_topic="yuketang lesson")
        course = _string_option(options, "course")
        slots = _string_option(options, "slots")
        if not course:
            return _error_spec(raw, "缺少参数 `--course <课程名>`。", help_topic="yuketang lesson")
        if op == "set" and not slots:
            return _error_spec(raw, "缺少参数 `--slots \"1=08:00,2=13:30\"`。", help_topic="yuketang lesson")
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_start_time",
            params={"op": op, "course": course, "slots": slots},
            action="yuketang lesson start-time", should_preload_runtime_context=False,
        )

    return _error_spec(raw, f"未知命令 `yuketang lesson {argv[2]}`。", help_topic="yuketang lesson")


def _parse_yuketang_quiz(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 2 or len(argv) == 3 and argv[2] in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "yuketang quiz")
    if len(argv) < 3 or argv[2] not in {"show", "question", "start", "save", "submit", "result", "preview"}:
        return _error_spec(raw, "请用 help yuketang quiz 查看测验查询、保存与独立确认交卷用法。", help_topic="yuketang quiz")
    verb = argv[2]
    allowed = {"course", "quiz_id", "classroom_id"} | ({"index"} if verb in {"question", "result"} else set())
    if verb in {"start", "save", "submit", "preview"}:
        allowed.add("revision")
    if verb == "preview":
        allowed.add("operation")
        preliminary, _, _ = _parse_options(argv[3:], reject_duplicates=True)
        if preliminary.get("operation") == "save":
            allowed.add("answers_json")
    if verb == "save":
        allowed.add("answers_json")
    options, _, error = _parse_yuketang_options(argv[3:], allowed)
    if len(str(options.get("answers_json", ""))) > 100000:
        return _error_spec(raw, "答案对象过大，未进行查询或保存。", help_topic="yuketang quiz")
    required = allowed - {"revision", "classroom_id"}
    if verb == "result":
        required.discard("index")
    if verb == "save" or verb == "preview" and options.get("operation") == "save":
        required.add("revision")
    if error or not required <= set(options) or not re.fullmatch(r"[1-9][0-9]{0,17}", _string_option(options, "quiz_id")):
        return _error_spec(raw, error or "请提供准确课程、数字 quiz 编号及所需题号。", help_topic="yuketang")
    if "revision" in options and not re.fullmatch(r"[0-9a-f]{64}", _string_option(options, "revision")):
        return _error_spec(raw, "测验版本标识无效，请重新查询。", help_topic="yuketang")
    if "classroom_id" in options and not re.fullmatch(r"[1-9][0-9]{0,17}", _string_option(options, "classroom_id")):
        return _error_spec(raw, "班级标识无效，请重新选择测评。", help_topic="yuketang")
    if verb == "preview" and options["operation"] not in {"start", "save", "submit"}:
        return _error_spec(raw, "测验预览操作无效。", help_topic="yuketang")
    if "index" in options and not re.fullmatch(r"[1-9][0-9]{0,2}", _string_option(options, "index")):
        return _error_spec(raw, "--index 必须为有效题号。", help_topic="yuketang")
    return CliCommandSpec(raw=raw, argv=argv, resolved_tool="yuketang_quiz_" + verb,
                          params={**options, "operation": options["operation"] if verb == "preview" else verb,
                                  "preview": verb == "preview"}, action="yuketang quiz " + verb,
                          should_preload_runtime_context=False)


def _parse_yuketang_exam(raw: str, argv: tuple[str, ...]) -> CliCommandSpec:
    if len(argv) == 2:
        return _help_spec(raw, argv, "yuketang exam")

    verb = argv[2].lower()
    if verb in {"help", "-h", "--help"}:
        return _help_spec(raw, argv, "yuketang exam")

    if verb in {"list", "列表"}:
        options, positional, error = _parse_yuketang_options(argv[3:], {"course"})
        if error or positional or set(options) != {"course"} or not _string_option(options, "course"):
            return _error_spec(raw, "用法: yuketang exam list --course '<课程名或班级标签>'。", help_topic="yuketang exam")
        return CliCommandSpec(raw=raw, argv=argv, resolved_tool="yuketang_exam_list",
                              params={"course": _string_option(options, "course")},
                              action="yuketang exam list", should_preload_runtime_context=False)

    if verb in {"set", "设置"}:
        options, _, error = _parse_yuketang_options(
            argv[3:], {"auto_answer", "llm", "subjective", "master", "slave", "x_access_token"}
            | set(_YUKETANG_EXAM_FORBIDDEN),
        )
        if error:
            return _error_spec(raw, error, help_topic="yuketang exam")
        forbidden = _yuketang_forbidden_error(raw, options, _YUKETANG_EXAM_FORBIDDEN)
        if forbidden:
            return _error_spec(raw, forbidden, help_topic="yuketang exam")
        has_token = "x_access_token" in options
        normal_flags = {"auto_answer", "llm", "subjective", "master", "slave"} & options.keys()
        if has_token and normal_flags:
            return _error_spec(
                raw,
                "`--x-access-token` 必须单独发送：yuketang exam set --x-access-token '<token>'，"
                "不要与其他配置项混在一条命令里。",
                help_topic="yuketang exam",
            )
        if has_token:
            token = _string_option(options, "x_access_token", strip=False)
            if not token:
                return _error_spec(raw, "缺少令牌值: yuketang exam set --x-access-token '<token>'。", help_topic="yuketang exam")
            return CliCommandSpec(
                raw=raw, argv=argv, resolved_tool="yuketang_set_token",
                params={"x_access_token": token},
                action="yuketang exam set token", should_preload_runtime_context=False,
            )
        if not normal_flags:
            return _error_spec(
                raw,
                "没有可配置项。支持 --auto-answer/--llm/--subjective/--master/--slave"
                "（--x-access-token 需单独私聊发送）。",
                help_topic="yuketang exam",
            )
        return CliCommandSpec(
            raw=raw, argv=argv, resolved_tool="yuketang_exam_set",
            params={
                "auto_answer": _string_option(options, "auto_answer"),
                "llm": _string_option(options, "llm"),
                "subjective": _string_option(options, "subjective"),
                "master": _string_option(options, "master"),
                "slave": _string_option(options, "slave"),
            },
            action="yuketang exam set", should_preload_runtime_context=False,
        )

    if verb in {"whitelist", "白名单"}:
        return _parse_yuketang_listop(raw, argv, scope="exam_whitelist", help_topic="yuketang exam")

    return _error_spec(raw, f"未知命令 `yuketang exam {argv[2]}`。", help_topic="yuketang exam")


def _parse_yuketang_listop(
    raw: str, argv: tuple[str, ...], scope: str, help_topic: str
) -> CliCommandSpec:
    base = 3 if scope in {"lesson_whitelist", "lesson_blacklist", "exam_whitelist"} else 2
    if len(argv) <= base:
        return _error_spec(raw, "缺少 add/remove/clear 子操作。", help_topic=help_topic)

    op = argv[base].lower()
    if op not in {"add", "remove", "clear", "新增", "移除", "清空"}:
        return _error_spec(raw, f"未知操作 `{argv[base]}`，支持 add/remove/clear。", help_topic=help_topic)
    op = {"新增": "add", "移除": "remove", "清空": "clear"}.get(op, op)
    items = [str(item) for item in argv[base + 1:]]
    if any(item.startswith("--") for item in items):
        return _error_spec(raw, "名单操作不支持选项参数；名称含空格时请加引号。", help_topic=help_topic)
    if op == "clear" and items:
        return _error_spec(raw, "`clear` 不接受额外名称参数。", help_topic=help_topic)
    if op in {"add", "remove"} and not items:
        return _error_spec(raw, "缺少名称参数。", help_topic=help_topic)

    return CliCommandSpec(
        raw=raw, argv=argv, resolved_tool="yuketang_list_update",
        params={"scope": scope, "op": op, "items": items},
        action=f"yuketang list {scope} {op}", should_preload_runtime_context=False,
    )


def _int_opt(options: dict, *keys: str, default: int = 0) -> int:
    for k in keys:
        if k in options:
            try:
                return int(options[k])
            except (ValueError, TypeError):
                pass
    return default


def _bool_opt(options: dict, *keys: str) -> bool:
    for k in keys:
        if k in options:
            v = str(options[k]).lower()
            return v in {"1", "true", "yes", "on", ""}
    return False


def _error_spec(
    raw: str,
    message: str,
    *,
    help_topic: str,
    missing_params: tuple[str, ...] = (),
) -> CliCommandSpec:
    return CliCommandSpec(
        raw=raw,
        argv=(),
        resolved_tool=None,
        params={},
        action="error",
        should_preload_runtime_context=False,
        help_topic=help_topic,
        error=message,
        missing_params=missing_params,
    )


def _normalize_topic(parts: Sequence[str]) -> str:
    return " ".join(str(part).strip().lower() for part in parts if str(part).strip())


def _parse_yuketang_options(
    tokens: Sequence[str], allowed: set[str], *, flags: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], list[str], str | None]:
    options, positionals, error = _parse_options(tokens, reject_duplicates=True)
    if error:
        return {}, [], error
    if set(options) - allowed:
        return {}, [], "没有可配置项或包含不支持的雨课堂参数；请查看对应 help。"
    if positionals:
        return {}, [], "不接受额外位置参数；参数值含空格时请加引号。"
    for key, value in options.items():
        if key in flags:
            if value is not True and str(value).lower() not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
                return {}, [], "--force 只接受无值开关或明确的 on/off 值。"
        elif value is True or not str(value).strip():
            if key == "x_access_token":
                return {}, [], "缺少令牌值: yuketang exam set --x-access-token '<token>'。"
            return {}, [], f"缺少参数值：--{key.replace('_', '-')}。"
    return options, positionals, error


def _parse_options(
    tokens: Sequence[str], *, reject_duplicates: bool = False,
) -> tuple[dict[str, Any], list[str], str | None]:
    options: dict[str, Any] = {}
    positionals: list[str] = []
    index = 0

    while index < len(tokens):
        token = str(tokens[index])
        if not token.startswith("--"):
            positionals.append(token)
            index += 1
            continue

        name, has_equals, value = token[2:].partition("=")
        key = name.replace("-", "_").strip()
        if not key:
            return {}, [], "参数格式错误：`--` 后缺少参数名。"
        if reject_duplicates and key in options:
            return {}, [], "重复参数不被接受；请每项只传一次。"

        if has_equals:
            options[key] = value
            index += 1
            continue

        if index + 1 < len(tokens) and not str(tokens[index + 1]).startswith("--"):
            options[key] = tokens[index + 1]
            index += 2
            continue

        options[key] = True
        index += 1

    return options, positionals, None


def _missing_required(options: dict[str, Any], *keys: str) -> str:
    missing = [f"--{key.replace('_', '-')}" for key in keys if not _string_option(options, key)]
    if not missing:
        return ""
    return f"缺少必填参数：{', '.join(missing)}。"


def _string_option(options: dict[str, Any], key: str, *, strip: bool = True) -> str:
    value = options.get(key)
    if value in (None, False, True):
        return ""
    text = str(value)
    return text.strip() if strip else text


def _flag(options: dict[str, Any], key: str) -> bool:
    value = options.get(key)
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    text = str(value).strip().lower()
    return text not in {"0", "false", "no", "off"}


def _int_option(options: dict[str, Any], key: str, default: int) -> tuple[int, str]:
    value = options.get(key)
    if value in (None, "", False, True):
        return default, ""
    try:
        return int(value), ""
    except (TypeError, ValueError):
        return default, f"参数 `--{key.replace('_', '-')}` 必须是整数。"
