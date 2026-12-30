"""QQ confirmation and save-only worker lifecycle for a selected formal exam."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import secrets
import time

from henu_plugin.background import create_background_task
from henu_plugin.qq_buttons import envelope, scoped_actions
from henu_plugin.qq_cards import Card, card_chain
from henu_plugin.rain_ui import activity_lines


class ExamCoordinator:
    def __init__(self, plugin, profile, make_client, solve, check_solver=None):
        self.plugin = plugin
        self.profile = profile
        self.make_client = make_client
        self.solve = solve
        self.check_solver = check_solver
        self.locks = defaultdict(asyncio.Lock)
        self.tasks = set()

    def allows(self, owner, row):
        return (bool(owner) and owner[0] == self.profile['bot_uuid'] and owner[1] == 'person'
                and owner[2] == owner[3] == self.profile['sender']
                and row.get('assessment_type') == 'exam'
                and row.get('classroom_id') == self.profile['classroom_id']
                and row.get('assessment_id', row.get('exam_id')) == self.profile['exam_id'])

    @staticmethod
    def key(owner):
        subject = hashlib.sha256(json.dumps(owner).encode()).hexdigest()
        return f'exam_job:{subject}'

    async def load(self, owner):
        key = self.key(owner)
        if key not in await self.plugin.get_plugin_storage_keys():
            return {}
        return json.loads(await self.plugin.get_plugin_storage(key))

    async def store(self, owner, record):
        await self.plugin.set_plugin_storage(self.key(owner), json.dumps(record, ensure_ascii=False).encode())

    async def prepare(self, ctx, owner, row, account_revision):
        if not self.allows(owner, row):
            return
        async with self.locks[owner]:
            previous = await self.load(owner)
            if previous.get('phase') in {'starting', 'active', 'saving', 'ready', 'submitting', 'verification'}:
                await self.tell(ctx, '考试已开始或有待处理操作。')
                return
            try:
                if self.check_solver:
                    await asyncio.to_thread(self.check_solver)
                client = await self.make_client(owner)
                cover = await asyncio.to_thread(client.inspect)
            except Exception as exc:
                await self.tell(ctx, error_text(exc))
                return
            if (cover['status'] != 0 or cover['not_yet_open'] or cover['expired']
                    or not self.allows(owner, cover) or not self.valid_account(cover, account_revision)):
                await self.tell(ctx, '考试状态已变化，请重新查看。')
                return
            nonce = secrets.token_urlsafe(18)
            record = {'phase': 'start_preview', 'nonce': nonce, 'expires': time.time() + 300,
                      'metadata_revision': cover['metadata_revision'], 'account_revision': account_revision}
            card = Card('雨课堂 · 开始考试', '', activity_lines({**cover['classroom'], **cover}),
                        '确认后开始计时，后台接管答题。')
            wire = scoped_actions(self.plugin, owner, ctx.query_id, [
                ('确认开始', {'kind': 'exam_start', 'nonce': nonce}),
            ])
            if not wire:
                await self.tell(ctx, '无法核实当前私聊。')
                return
            await ctx.reply(card_chain(envelope(card.pages()[0], wire)))
            await self.store(owner, record)

    async def confirm(self, ctx, owner, payload):
        if not self.allows(owner, {'assessment_type': 'exam', 'classroom_id': self.profile['classroom_id'],
                                   'exam_id': self.profile['exam_id']}):
            return
        expected = 'start_preview' if payload['kind'] == 'exam_start' else 'ready'
        async with self.locks[owner]:
            record = await self.load(owner)
            if (record.get('phase') != expected or record.get('nonce') != payload.get('nonce')
                    or record.get('expires', 0) <= time.time()):
                await self.tell(ctx, '确认已失效。')
                return
            if expected == 'start_preview':
                await self.store(owner, {**record, 'phase': 'starting'})
                task = create_background_task(self.plugin, self.run(owner, record, ctx.query_id))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            else:
                # Consume before the formal write. An uncertain result is never retried.
                await self.store(owner, {**record, 'phase': 'submitting'})
                try:
                    client = await self.make_client(owner)
                    cover = await asyncio.to_thread(client.inspect)
                    if not self.valid_account(cover, record['account_revision']):
                        raise RuntimeError('exam login subject changed')
                    await asyncio.to_thread(client.open_session, cover['metadata_revision'])
                    finished = await asyncio.to_thread(client.submit, record['submission_revision'])
                    if finished['status'] != 3:
                        raise RuntimeError('unverified exam submission')
                except Exception as exc:
                    await self.store(owner, {**record, 'phase': 'verification', 'error': failure_code(exc)})
                    await self.tell(ctx, error_text(exc))
                    return
                await self.store(owner, {**record, 'phase': 'submitted'})
                await self.tell(ctx, '已交卷。')

    async def run(self, owner, record, query_id):
        ready = None
        try:
            if self.check_solver:
                await asyncio.to_thread(self.check_solver)
            client = await self.make_client(owner)
            revision = record['metadata_revision']
            cover = await asyncio.to_thread(client.inspect)
            if not self.valid_account(cover, record['account_revision']):
                raise RuntimeError('exam login subject changed')
            await asyncio.to_thread(client.open_session, revision)
            active = await asyncio.to_thread(client.start, revision)
            if active['status'] != 1:
                raise RuntimeError('unverified exam start')
            await self.store(owner, {**record, 'phase': 'active'})
            initial = await asyncio.to_thread(client.snapshot)
            answers = await asyncio.to_thread(solve_missing, initial, self.solve)
            current = await self.make_client(owner)
            metadata = await asyncio.to_thread(current.inspect)
            if metadata['metadata_revision'] != revision or not self.valid_account(metadata, record['account_revision']):
                raise RuntimeError('exam login subject changed')
            await self.store(owner, {**record, 'phase': 'saving'})
            if answers:
                saved = await asyncio.to_thread(client.save, initial.exam['paper_revision'], answers)
            else:
                saved = initial
            independent = await asyncio.to_thread(client.snapshot)
            facts = independent.exam
            if (facts['status'] != 1 or facts['saved_count'] != facts['question_count']
                    or facts['cache_revision'] != saved.exam['cache_revision']
                    or facts['paper_revision'] != initial.exam['paper_revision']):
                raise RuntimeError('exam draft readback incomplete')
            nonce = secrets.token_urlsafe(18)
            ready = {**record, 'phase': 'ready', 'nonce': nonce, 'expires': time.time() + 300,
                     'submission_revision': facts['submission_revision']}
            card = self.submit_card(facts)
            wire = scoped_actions(self.plugin, owner, query_id, [('确认交卷', {'kind': 'exam_submit', 'nonce': nonce})])
            async with self.locks[owner]:
                await self.store(owner, ready)
                await self.plugin.send_message(owner[0], 'person', owner[3], card_chain(envelope(card.pages()[0], wire)))
        except Exception as exc:
            async with self.locks[owner]:
                await self.store(owner, {**(ready or {**record, 'phase': 'verification'}), 'error': failure_code(exc)})
            await self.plugin.send_message(owner[0], 'person', owner[3], card_chain(Card('雨课堂', '',
                (error_text(exc),)).pages()[0]))

    def valid_account(self, cover, account_revision):
        return (cover['user_id'] == self.profile['user_id'] and cover['domain'] == self.profile['domain']
                and hashlib.sha256(json.dumps([cover['domain'], cover['user_id']], separators=(',', ':')).encode()
                                   ).hexdigest() == account_revision)

    @staticmethod
    def submit_card(facts):
        return Card('雨课堂 · 交卷预览', '', (*activity_lines({**facts['classroom'], **facts}),
            f"已保存 {facts['saved_count']}/{facts['question_count']} 题。"), '交卷后不可修改。')

    async def refresh_submit(self, ctx, owner):
        async with self.locks[owner]:
            record = await self.load(owner)
            if record.get('phase') != 'ready':
                await self.tell(ctx, '暂无可确认的交卷预览。')
                return
            try:
                client = await self.make_client(owner)
                cover = await asyncio.to_thread(client.inspect)
                if not self.valid_account(cover, record['account_revision']):
                    raise RuntimeError('exam login subject changed')
                await asyncio.to_thread(client.open_session, cover['metadata_revision'])
                snapshot = await asyncio.to_thread(client.snapshot)
                facts = snapshot.exam
                if facts['submission_revision'] != record['submission_revision']:
                    raise RuntimeError('exam draft changed')
            except Exception as exc:
                await self.tell(ctx, error_text(exc))
                return
            nonce = secrets.token_urlsafe(18)
            wire = scoped_actions(self.plugin, owner, ctx.query_id, [
                ('确认交卷', {'kind': 'exam_submit', 'nonce': nonce}),
            ])
            await ctx.reply(card_chain(envelope(self.submit_card(facts).pages()[0], wire)))
            await self.store(owner, {**record, 'nonce': nonce, 'expires': time.time() + 300})

    @staticmethod
    async def tell(ctx, text):
        await ctx.reply(card_chain(Card('雨课堂', '', (text,)).pages()[0]))


def error_text(exc):
    if getattr(exc, 'code', '') in {'exam_verification_required', 'exam_manual_verification'}:
        return '雨课堂要求本人验证。请打开官方考试页面。'
    return '本次操作未完成，请核对雨课堂状态。'


def failure_code(exc):
    value = getattr(exc, 'code', '')
    return value if value.startswith('exam_') and value.isascii() else type(exc).__name__


def solve_missing(snapshot, solve):
    missing = [q for q in snapshot.questions if not snapshot.cache.get(q['problem_id'])]
    if any(not q['supported'] for q in missing):
        raise RuntimeError('unsupported question')
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip((q['problem_id'] for q in missing), pool.map(solve, missing), strict=True))


def from_profile(plugin, root):
    config = Path(root) / '.qq_exam_pilot.json'
    if not config.is_file():
        return None
    profile = json.loads(config.read_text())
    from henu_plugin.exam_solver import check_relay, solve
    return ExamCoordinator(plugin, profile, lambda owner: load_client(plugin, profile, owner),
                           lambda question: solve(profile['solver_socket'], question),
                           lambda: check_relay(profile['solver_socket']))


async def load_client(plugin, profile, owner):
    from henu_plugin import bridge_client
    from henu_plugin.storage_adapter import PluginStorageAdapter
    from henu_plugin.yuketang_catalog import RainCatalog
    from henu_plugin.yuketang_config import load_config
    from henu_plugin.yuketang_exam import RainExam

    identity = owner[3]
    adapter = PluginStorageAdapter(plugin, identity, read_only=True)
    try:
        paths = await adapter.load_all()
        config = load_config(paths.yuketang_config_file)
    finally:
        await adapter.abort()
    live = await asyncio.to_thread(bridge_client.fetch_status, identity, 10)
    daemon = live.get('daemon') or {}
    registered = daemon.get('openids')
    age = daemon.get('age_s')
    cookie = (live.get('cookie') or {}).get('cookie')
    if (config['enabled'] or config['domain'] != profile['domain'] or live.get('config_present') is not True
            or live.get('config_hash') != bridge_client.canonical_hash(config)
            or live.get('ok') is not True or not isinstance(registered, list)
            or any(not isinstance(subject, str) for subject in registered) or identity in registered
            or type(age) not in {int, float} or not 0 <= age <= 75 or not cookie):
        raise RuntimeError('exam session or exclusive access unavailable')

    def resolve():
        catalog = RainCatalog(config['domain'], cookie)
        classroom, = [row for row in catalog.courses() if row['classroom_id'] == profile['classroom_id']]
        activity, = [row for row in catalog.exams(classroom) if row['assessment_type'] == 'exam'
                     and row['assessment_id'] == profile['exam_id']]
        return RainExam(catalog.domain, cookie, classroom, activity)

    return await asyncio.to_thread(resolve)
