"""Read-only classroom queries with a campus- and clock-verified current period."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from henu_plugin.qq_cards import Card, card_chain, escape

# Official Kaifeng timetable: https://kfxq.henu.edu.cn/info/1931/2401.htm
# Applies only to Minglun/Jinming and the matching saved thirteen-period clock.
KAIFENG_CLOCK = dict(zip((str(n) for n in range(1, 14)), (
    {'start': start, 'end': end} for start, end in (
        ('08:00', '08:45'), ('08:55', '09:40'), ('10:00', '10:45'),
        ('10:55', '11:40'), ('11:45', '12:30'), ('14:05', '14:50'),
        ('15:00', '15:45'), ('15:55', '16:40'), ('17:00', '17:45'),
        ('17:55', '18:40'), ('19:10', '19:55'), ('20:05', '20:50'), ('20:55', '21:40')))))
_SHANGHAI_TZ = ZoneInfo('Asia/Shanghai')
_SELF_STUDY_NUM_RE = re.compile(r'[1-9][0-9]?')
_SELF_STUDY_LOC_RE = re.compile(r'(?:(金明|明伦|龙子湖)(?:校区)?)?([\u4e00-\u9fffA-Za-z0-9]{1,30}楼(?:[1-9]\d?)?)?(?:第([1-5])大节)?')


def campus_now():
    return datetime.now(_SHANGHAI_TZ)


async def _saved_clock_matches(plugin):
    try:
        clock = json.loads(await plugin.get_plugin_storage('shared:period_time') or b'{}')
    except Exception:
        return False
    return clock == KAIFENG_CLOCK


def _may_have_current_cache(campus, period, now):
    """Reject empty/stale/other-slot caches before the CLI's login preamble."""
    from itertools import islice
    from campus_core.storage_paths import get_empty_classroom_cache_dir
    from henu_mcp.core.teaching_calendar import teaching_week
    calendar = teaching_week(now)
    if not calendar.get('available'):
        return False
    try:
        folder = get_empty_classroom_cache_dir() / 'query_cache'
        for file in islice(folder.glob('*.json'), 128):
            try:
                stat = file.stat()
                age = time.time() - stat.st_mtime
                if not 0 <= age <= 300 or stat.st_size > 1_000_000:
                    continue
                data = json.loads(file.read_text())
                query = data.get('query', {})
                if (isinstance(query, dict) and query.get('week') == calendar['week']
                        and query.get('dayOfWeek') == now.isoweekday()
                        and query.get('period') == int(period)
                        and query.get('campusName') == campus + '校区'
                        and query.get('buildingCode') == '' and query.get('minCapacity') == 0):
                    return True
            except (OSError, ValueError, TypeError, AttributeError):
                continue
    except OSError:
        pass
    return False


async def _reply(ctx, status, lines, next_step=''):
    for page in Card('找自习室', status, tuple(lines), next_step).pages():
        await ctx.reply(card_chain(page))


def _campus_building_choices(campus, word='综合'):
    """Use actual registry names; never reuse a similarly named other campus."""
    from campus_core.resource_registry.registry import search_resources
    from campus_core.resource_registry import preload_seed_if_needed
    preload_seed_if_needed()
    campuses = [r for r in search_resources(query=campus, resource_type='campus', limit=20)
                if campus in r.display_name and r.location.get('campusCode')]
    codes = {r.location['campusCode'] for r in campuses}
    if len(codes) != 1:
        return []
    code = codes.pop()
    return [{'name': r.location.get('buildingName') or r.display_name,
             'campus_code': code, 'building_code': r.location['buildingCode']}
            for r in search_resources(query=word, resource_type='building', campus_code=code, limit=30)
            if r.resource_type == 'building' and r.location.get('campusCode') == code
            and r.location.get('buildingCode')]


async def handle_self_study(plugin, ctx, text):
    from langbot_plugin.api.entities.builtin.provider.session import Session, LauncherTypes
    from components.cli_tools.henu_cli_safe import HenuCliSafe

    initial = text in {'找自习室', '空教室查询'}
    number_choice = _SELF_STUDY_NUM_RE.fullmatch(text)
    location = _SELF_STUDY_LOC_RE.fullmatch(text)
    if not initial and not number_choice and (not location or not any(location.groups())):
        return False
    pending = getattr(plugin, '_self_study_pending', None) or {}
    if not initial and not pending:
        return False
    if getattr(ctx, 'is_prevent_postorder', False):
        return True
    kind = getattr(ctx.event.launcher_type, 'value', ctx.event.launcher_type)
    sender = str(getattr(ctx.event, 'sender_id', '') or '').strip()
    launcher = str(getattr(ctx.event, 'launcher_id', '') or '').strip()
    if kind not in {'person', 'group'} or not sender or not launcher:
        return False
    if not initial and not any(k[3] == sender for k in pending):
        return False
    bot = str(await ctx.get_bot_uuid() or '')
    if not bot:
        return False
    key = (bot, kind, launcher, sender)
    pending = {k: v for k, v in pending.items() if v['expires'] > time.monotonic()}
    plugin._self_study_pending = pending
    previous = pending.get(key)
    if not initial and not previous:
        return False
    if not initial and number_choice and not 1 <= int(text) <= len(previous.get('building_choices', [])):
        return False
    ctx.prevent_default()
    ctx.prevent_postorder()
    state = {} if initial else dict(previous)
    if initial and previous:
        state['campus'] = previous.get('campus', '')
    if not initial and number_choice:
        choices = state.get('building_choices', [])
        selected = choices[int(text) - 1]
        state.update(building=selected['name'], campus_code=selected['campus_code'],
                     building_code=selected['building_code'])
        state.pop('building_choices', None)
    elif not initial:
        for field, value in zip(('campus', 'building', 'period'), location.groups()):
            if value:
                if field == 'campus' and state.get('campus') != value:
                    state.pop('building', None)
                    state.pop('building_choices', None)
                    state.pop('campus_code', None)
                    state.pop('building_code', None)
                if field == 'building':
                    state.pop('campus_code', None)
                    state.pop('building_code', None)
                    state.pop('building_choices', None)
                state[field] = value
    state['expires'] = time.monotonic() + 300
    if len(pending) >= 256 and key not in pending:
        pending.pop(next(iter(pending)))
    pending[key] = state
    now = campus_now()
    session = Session(launcher_type=LauncherTypes.GROUP if kind == 'group' else LauncherTypes.PERSON,
                      launcher_id=launcher, sender_id=sender)
    tool = HenuCliSafe()
    tool.plugin = plugin
    if not state.get('campus'):
        await _reply(ctx, '确认校区', ['在哪个校区？'], '请回复“金明”“明伦”或“龙子湖”。')
        return True
    period = state.get('period')
    from henu_plugin.classroom_floorplans import period_label, period_ranges
    automatic = not period
    if automatic and state['campus'] in {'金明', '明伦'} and await _saved_clock_matches(plugin):
        current = now.strftime('%H:%M')
        period = next((str(n) for n, (start, end) in enumerate(period_ranges(state['campus']), 1)
                       if start <= current < end), None)
        if not period:
            await _reply(ctx, '当前不在教学时段', [now.strftime('%m月%d日 %H:%M'),
                '当前不在该校区教学时段内，不能据此认定所有教室空闲或开放。'],
                f'如需查询课程占用，可回复指定大节，例如“{period_label(2, campus=state["campus"])}”。')
            return True
    if not period:
        await _reply(ctx, '需确认当前大节', [
            '暂时无法确定当前查询时段，请选择第几大节（1–5）。',
            f'可直接回复“{period_label(2, campus=state["campus"])}”，并补充所选校区的具体楼名。'])
        return True
    period_text = period_label(period, campus=state.get('campus'))
    if state.get('building') and not state.get('campus'):
        await _reply(ctx, '补充校区', ['请回复校区，例如“金明校区”。'])
        return True
    campus, building = state.get('campus', ''), state.get('building', '')
    if building in {'综合楼', '综合教学楼', '金明综合楼', '明伦综合楼'}:
        choices = _campus_building_choices(campus)
        if len(choices) != 1:
            state['building_choices'] = choices
            state['period'] = period
            lines = [f'{campus}有这几栋综合楼，你想查哪一栋？'] if choices else [f'没找到{campus}的“{building}”。请换一个具体楼名。']
            lines.extend(f'{i}. {escape(row["name"])}' for i, row in enumerate(choices, 1))
            await _reply(ctx, '', lines, '回复序号或楼名即可。' if choices else '')
            return True
        selected = choices[0]
        state.update(building=selected['name'], campus_code=selected['campus_code'], building_code=selected['building_code'])
        building = state['building']
    if not building and not _may_have_current_cache(campus, period, now):
        choices = _campus_building_choices(campus, word='')
        state['building_choices'] = choices
        if period:
            state['period'] = period
        lines = [f'请选择{campus}校区的教学楼：' if choices else f'请提供{campus}校区的具体教学楼名称。']
        lines.extend(f'{i}. {escape(row["name"])}' for i, row in enumerate(choices, 1))
        await _reply(ctx, '需要查询地点', lines,
                     '回复序号或具体楼名即可。' if choices else '')
        return True
    command = f"empty classroom query --view free --period {period}"
    if campus:
        command += f' --campus-text {campus}'
    if state.get('campus_code') and state.get('building_code'):
        command += f" --campus-code {state['campus_code']} --building-code {state['building_code']}"
    elif building:
        command += f' --building-text {building}'
    else:
        command += ' --freshness cache_only'
    await _reply(ctx, '正在查询', [
        f'正在查{building}{period_text}的空教室。' if building else f'正在查{period_text}的空教室。'])
    staged_page = None
    try:
        result = await tool.call({'command': command}, session, ctx.query_id)
        try:
            variables = await ctx.get_query_vars()
            staged = variables.get('_henu_card') if isinstance(variables, dict) else None
            from henu_plugin.qq_cards import PREFIX
            if (isinstance(staged, dict) and staged.get('owner') == list(key)
                    and isinstance(staged.get('page'), str) and staged['page'].startswith(PREFIX)):
                staged_page = staged['page']
        except Exception:
            pass  # The structured result remains usable when the card API is unavailable.
    except Exception:
        await _reply(ctx, '查询未完成', ['校园服务暂时无法读取，请稍后重试；没有提交预约。'])
        return True
    finally:
        await ctx.set_query_var('_henu_card', None)
    if staged_page:
        await ctx.reply(card_chain(staged_page))
        return True
    if not result.get('success'):
        message = str(result.get('msg') or result.get('reply_text') or '校园服务未能完成查询。')
        auth = result.get('error_code') in {'auth_required', 'account_not_bound', 'login_required'} or any(
            word in message for word in ('登录', '账号', '密码', 'setup_account'))
        await _reply(ctx, '查询未完成', [escape(message, 600)],
            ('请在私聊发送“绑定账号”，按提示绑定校园账号。' if result.get('error_code') == 'account_not_bound' else '请在私聊检查“我的状态”，恢复校园登录后重试。') if auth else '请核对查询条件；校历或学期无法核验时请联系维护者，稍后重试。')
        return True
    if 'rooms' not in result and type(result.get('total')) is int and result['total'] > 0:
        await _reply(ctx, '清单暂未读取完整', [
            f"学校返回了{result['total']}间教室，但本次清单暂时无法读取；这不代表没有空教室。"],
            '请重新查询该教学楼。')
        return True
    rooms = result.get('rooms') or []
    freshness = result.get('freshness') or {}
    lines = [now.strftime('%m月%d日') + (f' · 当前{period_text}' if automatic else f' · 本人指定{period_text}')]
    cached = not building or not freshness.get('liveChecked')
    stale = freshness.get('stale') is True
    if stale:
        lines.append('缓存已过期，需重新核验，不能作为当前可用教室。')
        rooms = []
    if not rooms:
        lines.append('没有可核验的该时段教室结果；不能据此判断无空教室。')
        if not building:
            lines.append('请回复教学楼的具体名称，范围为所选校区。')
    else:
        for room in rooms[:10]:
            name = room.get('roomName') or room.get('room_name') or '教室未标名'
            place = ' · '.join(str(room.get(k) or '') for k in ('campusName', 'buildingName') if room.get(k))
            lines.append(escape(name, 100) + (' · ' + escape(place, 100) if place else ''))
        if len(rooms) > 10:
            lines.append('仅展示前10间，请补充校区和教学楼缩小范围。')
    await _reply(ctx, '过期缓存 · 待核验' if stale else '缓存参考' if cached else '该大节课程占用查询', lines,
        '可回复所选校区的具体教学楼名称继续查询。')
    return True
