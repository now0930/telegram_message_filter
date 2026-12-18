import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parents[1] / 'telegram_message_filter'))
from news_filter import (
    History,
    NewsFilter,
    extract_channel_key,
    extract_dedup_tokens,
    fingerprint,
    parse_strict_channels,
    qualifies,
    render_brief,
    select_dedup_candidates,
    substantive_text_length,
    validate_analysis,
)


SAMPLE_ARTICLE = '삼성전자와 주요 메모리 제조사들이 2027년 HBM 공급량을 30% 확대한다고 공식 발표했다.'


def analysis(**changes):
    value = dict(
        topic='AI반도체·HBM·HBF',
        content_type='official_action',
        impact_scope='macro_or_industry',
        importance=4,
        depth=3,
        evidence=4,
        promotional=False,
        title='AI 반도체 공급 확대',
        facts=['회사가 공급량을 30% 확대한다고 발표했다.'],
        why_it_matters='공급 제약 완화 가능성.',
        uncertainty='실제 출하량은 확인 필요.',
        reason='공식 공급계획과 전년 대비 수치가 있다.',
    )
    value.update(changes)
    return value


class SelectionTests(unittest.TestCase):
    def test_shared_channel_topics_use_the_same_selection_rules(self):
        for topic in ('부동산', '재테크', 'AI', '전력·에너지', '미·중 정치·지정학'):
            with self.subTest(topic=topic):
                candidate = validate_analysis(json.dumps(analysis(topic=topic)))
                self.assertTrue(qualifies(candidate))
                self.assertFalse(qualifies(candidate | {'promotional': True}))
                self.assertFalse(qualifies(candidate | {'evidence': 2}))

    def test_thresholds(self):
        self.assertTrue(qualifies(analysis()))
        for changes in (
            {'topic': '기타'},
            {'promotional': True},
            {'importance': 3},
            {'depth': 2},
            {'evidence': 3},
            {'facts': []},
        ):
            self.assertFalse(qualifies(analysis(**changes), 4))
        self.assertTrue(qualifies(analysis(importance=5, depth=2, evidence=4)))
        self.assertFalse(qualifies(analysis(importance=5, depth=1, evidence=4)))
        self.assertFalse(qualifies(analysis(), 5))

    def test_strict_content_type_and_impact_scope_guards(self):
        for ct in ('routine_news', 'forecast_opinion', 'market_roundup', 'flash_snippet', 'rumor_or_pr'):
            with self.subTest(content_type=ct):
                self.assertFalse(qualifies(analysis(content_type=ct, importance=5, depth=4, evidence=4)))
        for scope in ('small_or_local', 'none'):
            with self.subTest(impact_scope=scope):
                self.assertFalse(qualifies(analysis(impact_scope=scope, importance=5, depth=4, evidence=4)))
        self.assertTrue(qualifies(analysis(content_type='structural_analysis', impact_scope='major_company')))

    def test_relaxed_thresholds_when_explicitly_configured(self):
        self.assertTrue(
            qualifies(analysis(importance=3, depth=2, evidence=3), 3, min_depth=2, min_evidence=3)
        )
        for change in ({'importance': 2}, {'depth': 1}, {'evidence': 2},
                       {'promotional': True}, {'topic': '기타'}, {'facts': []}):
            self.assertFalse(
                qualifies(analysis(importance=3, depth=2, evidence=3) | change, 3, min_depth=2, min_evidence=3)
            )
        self.assertFalse(qualifies(analysis(importance=3, depth=2, evidence=3), 4))

    def test_invalid_json_scores_and_fields_fail_closed(self):
        for value in (
            '합격',
            '{}',
            json.dumps(analysis(importance=True)),
            json.dumps(analysis(depth=6)),
            json.dumps(analysis(facts='거짓')),
            json.dumps(analysis(content_type='unknown')),
            json.dumps(analysis(impact_scope='global')),
        ):
            with self.assertRaises((ValueError, TypeError)):
                validate_analysis(value)
        self.assertEqual(validate_analysis(json.dumps(analysis())), analysis())

    def test_advertisement_may_have_no_summary(self):
        value = analysis(promotional=True, title='', facts=[], why_it_matters='', uncertainty='')
        self.assertEqual(validate_analysis(json.dumps(value)), value)
        self.assertFalse(qualifies(value))

    def test_existing_history_database_migrates_without_losing_rows(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'legacy.sqlite3')
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE delivered (id INTEGER PRIMARY KEY, fingerprint TEXT, created REAL, analysis TEXT, source TEXT, destination_id INTEGER)')
            db.execute('INSERT INTO delivered VALUES (1, ?, ?, ?, ?, ?)',
                       (fingerprint('원문'), time.time(), json.dumps(analysis()), 'a/1', 12))
            db.commit(); db.close()
            history = History(path)
            row = history.recent()[0]
            self.assertEqual(row['destination_id'], 12)
            self.assertIsNone(row['portal_verification'])
            history.close()

    def test_fingerprint_preserves_material_numbers(self):
        self.assertEqual(fingerprint('AI  공급\n확대'), fingerprint('ai 공급 확대'))
        self.assertNotEqual(fingerprint('30% 확대'), fingerprint('40% 확대'))

    def test_brief_contains_context_and_source(self):
        brief = render_brief(analysis(), 'https://t.me/test/1', update=True)
        for text in ('중요 후속', '왜 중요한가', '확인할 점', 'https://t.me/test/1'):
            self.assertIn(text, brief)
        self.assertLess(len(brief.encode('utf-16-le')) // 2, 4096)

    def test_channel_key_and_strict_channel_parsing(self):
        self.assertEqual(extract_channel_key('https://t.me/HANAchina/74205'), '@hanachina')
        self.assertEqual(extract_channel_key('https://t.me/c/1066938528/99'), 'c:1066938528')
        self.assertEqual(extract_channel_key('x', channel_id=-1001066938528), 'c:1066938528')
        parsed = parse_strict_channels('darthacking, -1001066938528, @HANAchina')
        self.assertIn('@darthacking', parsed)
        self.assertIn('c:1066938528', parsed)
        self.assertIn('@hanachina', parsed)

    def test_substantive_text_length(self):
        self.assertEqual(substantive_text_length('https://t.me/foo/1 #속보 @chan'), 0)
        self.assertGreaterEqual(substantive_text_length('ECB, 기준금리 25bp 인상 공식 결정 (2.75%)'), 20)

    def test_multilingual_cross_topic_dedup_ranking(self):
        now = time.time()
        rows = [
            {
                'id': 1,
                'created': now - 3600,
                'analysis': json.dumps(analysis(
                    topic='자율주행·SDV',
                    title='미국 상원, 중국산 커넥티드카 2042년까지 판매 금지법 만장일치 가결',
                    facts=['미국 상원이 중국산 커넥티드카 판매 금지법을 가결했다.'],
                ), ensure_ascii=False),
            },
            {
                'id': 2,
                'created': now - 7200,
                'analysis': json.dumps(analysis(
                    topic='AI반도체·HBM·HBF',
                    title='마이크론, 2027년 HBM 전량 완판 및 250억달러 패키징 투자',
                    facts=['마이크론이 2027년 HBM 완판을 공식 발표했다.'],
                ), ensure_ascii=False),
            },
            {
                'id': 3,
                'created': now - 1800,
                'analysis': json.dumps(analysis(
                    topic='전력·에너지',
                    title='마이크로소프트, 텍사스 2.67GW 가스발전소 인허가 통과',
                    facts=['텍사스 환경품질위원회가 가스발전소 허가를 승인했다.'],
                ), ensure_ascii=False),
            },
        ]
        senate_new = analysis(
            topic='미·중 정치·지정학',
            title='미국 상원, 중국 자동차 판매 금지법 가결',
            facts=['미국 상원이 중국 관련 자동차 판매 금지 법안을 통과시켰다.'],
        )
        cands = select_dedup_candidates(rows, senate_new, same_topic_only=False, now=now)
        self.assertEqual(cands[0][0]['id'], 1)

        micron_new = analysis(
            topic='AI반도체·HBM·HBF',
            title='美光科技 Micron 2027 HBM supply sold out',
            facts=['Micron confirmed HBM capacity is sold out.'],
        )
        self.assertIn('micron', extract_dedup_tokens(micron_new))
        cands_micron = select_dedup_candidates(rows, micron_new, same_topic_only=False, now=now)
        self.assertEqual(cands_micron[0][0]['id'], 2)


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / 'history.sqlite3')
        self.history = History(self.path)
        self.ai = SimpleNamespace(chat=AsyncMock())
        self.filter = NewsFilter(
            self.ai,
            'test-model',
            self.history,
            max_daily_messages=0,
            max_per_channel_daily=0,
            max_per_topic_daily=0,
        )
        self.sender = AsyncMock(return_value=SimpleNamespace(id=12))
        os.environ['DEDUP_SAME_TOPIC_ONLY'] = 'false'
        os.environ['DEDUP_BATCH_SIZE'] = '12'

    async def asyncTearDown(self):
        self.history.close()
        self.temp.cleanup()

    def replies(self, *values):
        self.ai.chat.side_effect = [{'message': {'content': json.dumps(v)}} for v in values]

    async def test_pre_llm_short_text_rejected(self):
        outcome = await self.filter.process('속보 https://example.com #news', 'channel/1', self.sender)
        self.assertIn('내용 부족 단문 제외', outcome)
        self.ai.chat.assert_not_awaited()
        self.sender.assert_not_awaited()

    async def test_send_and_persist_only_after_success(self):
        self.replies(analysis())
        self.assertIn('전송 완료', await self.filter.process(SAMPLE_ARTICLE, 'channel/1', self.sender))
        self.sender.assert_awaited_once()
        self.history.close()
        self.history = History(self.path)
        self.filter.history = self.history
        spaced = SAMPLE_ARTICLE.replace('공식 ', '공 식 ')
        self.assertIn('중복', await self.filter.process(spaced, 'other/1', self.sender))
        self.assertEqual(self.sender.await_count, 1)

    async def test_rejection_is_not_stored(self):
        self.replies(analysis(importance=2))
        self.assertIn('선별 제외', await self.filter.process(SAMPLE_ARTICLE, 'channel/1', self.sender))
        self.sender.assert_not_awaited()
        self.assertEqual(len(self.history.recent()), 0)

    async def test_paraphrase_duplicate_across_channels(self):
        self.history.remember('기존 글 본문입니다. 충분히 긴 내용입니다.', analysis(), 'first/1', 1)
        self.replies(analysis(), dict(duplicate_id=1, material_update=False, reason='동일 발표'))
        self.assertIn('같은 사건', await self.filter.process(SAMPLE_ARTICLE, 'second/2', self.sender))
        self.sender.assert_not_awaited()

    async def test_material_update_requires_high_bar_and_cooldown(self):
        self.history.remember('기존 글 본문입니다. 충분히 긴 내용입니다.', analysis(importance=5, depth=4, evidence=4), 'first/1', 1)
        old_id = self.history.recent()[0]['id']
        # Within 6h cooldown -> blocked even for importance=5
        self.replies(analysis(importance=5, depth=4, evidence=4), dict(duplicate_id=old_id, material_update=True, reason='세부 수치 추가'))
        out_cool = await self.filter.process(SAMPLE_ARTICLE, 'second/2', self.sender)
        self.assertIn('단기 후속 제외', out_cool)
        self.sender.assert_not_awaited()

        # After cooldown, non-level-5 follow-up is blocked
        self.history.db.execute('UPDATE delivered SET created = ? WHERE id = ?', (time.time() - 10 * 3600, old_id))
        self.history.db.commit()
        self.replies(analysis(importance=4, depth=4, evidence=4), dict(duplicate_id=old_id, material_update=True, reason='보충 설명'))
        out_minor = await self.filter.process(SAMPLE_ARTICLE + ' 추가', 'second/3', self.sender)
        self.assertIn('경미한 후속 제외', out_minor)
        self.sender.assert_not_awaited()

        # After cooldown, level-5 official reversal is delivered as [중요 후속]
        self.replies(analysis(importance=5, depth=4, evidence=4), dict(duplicate_id=old_id, material_update=True, reason='계약 취소 확정'))
        await self.filter.process(SAMPLE_ARTICLE + ' 취소', 'second/4', self.sender)
        self.assertIn('중요 후속', self.sender.call_args.args[0])
        self.assertEqual(len(self.history.recent()), 2)

    async def test_different_event_is_not_suppressed(self):
        self.history.remember('지난 분기 공식 실적 발표 내용입니다.', analysis(), 'first/1', 1)
        self.replies(analysis(), dict(duplicate_id=0, material_update=False, reason='다른 실적기간'))
        await self.filter.process(SAMPLE_ARTICLE, 'second/2', self.sender)
        self.sender.assert_awaited_once()

    async def test_bad_duplicate_id_fails_closed(self):
        self.history.remember('기존 글 본문입니다. 충분히 긴 내용입니다.', analysis(), 'first/1', 1)
        self.replies(analysis(), dict(duplicate_id=999, material_update=False, reason='오류'))
        with self.assertRaises(ValueError):
            await self.filter.process(SAMPLE_ARTICLE, 'second/2', self.sender)
        self.sender.assert_not_awaited()

    async def test_failed_delivery_can_retry(self):
        self.replies(analysis(), analysis())
        self.sender.side_effect = RuntimeError('전송 실패')
        with self.assertRaises(RuntimeError):
            await self.filter.process(SAMPLE_ARTICLE, 'channel/1', self.sender)
        self.assertEqual(len(self.history.recent()), 0)
        self.sender.side_effect = None
        await self.filter.process(SAMPLE_ARTICLE, 'channel/1', self.sender)
        self.assertEqual(len(self.history.recent()), 1)

    async def test_concurrent_identical_posts_send_once(self):
        self.replies(analysis())
        await asyncio.gather(self.filter.process(SAMPLE_ARTICLE, 'a/1', self.sender),
                             self.filter.process(SAMPLE_ARTICLE, 'b/2', self.sender))
        self.sender.assert_awaited_once()

    async def test_link_body_used_and_source_preserved(self):
        self.replies(analysis())
        url = 'https://v.daum.net/v/20260927093939078'
        self.filter.portal_verifier = SimpleNamespace(
            linked_articles=AsyncMock(return_value=[dict(url=url, title='기사', body='실제 기사 본문')]),
            requires=lambda *args: False)
        await self.filter.process(url, 'telegram/1', self.sender)
        payload = self.filter.ai.chat.call_args.kwargs['messages'][1]['content']
        self.assertIn('실제 기사 본문', payload)
        self.assertIn(url, self.sender.call_args.args[0])
        self.assertEqual(self.history.recent()[0]['source'], 'telegram/1')
        self.assertEqual(self.filter.ai.chat.call_args.kwargs['options']['num_ctx'], 16384)

    async def test_target_portal_mismatch_prevents_send_and_history(self):
        self.replies(analysis())
        self.filter.portal_verifier = SimpleNamespace(linked_articles=AsyncMock(return_value=[]), requires=lambda *args: True,
            verify=AsyncMock(return_value=(None, '불일치')))
        outcome = await self.filter.process(SAMPLE_ARTICLE, 'a/1', self.sender, channel_username='best_article')
        self.assertIn('포털 대조 제외', outcome)
        self.sender.assert_not_awaited()
        self.assertEqual(len(self.history.recent()), 0)

    async def test_darthacking_rejects_non_major_or_shallow_disclosures(self):
        for overrides in (
            {'importance': 4, 'depth': 4, 'evidence': 4},
            {'importance': 5, 'depth': 3, 'evidence': 4},
            {'importance': 5, 'depth': 4, 'evidence': 3},
            {'importance': 5, 'depth': 4, 'evidence': 4, 'content_type': 'structural_analysis'},
        ):
            self.replies(analysis(**overrides))
            outcome = await self.filter.process(SAMPLE_ARTICLE, 'a/1', self.sender,
                                                channel_id=1066938528)
            self.assertIn('채널 엄격 기준 제외', outcome)
        self.sender.assert_not_awaited()
        self.assertEqual(len(self.history.recent()), 0)

    async def test_darthacking_accepts_top_level_official_disclosure(self):
        self.replies(analysis(importance=5, depth=4, evidence=4, content_type='official_action'))
        await self.filter.process(SAMPLE_ARTICLE, 'a/1', self.sender,
                                  channel_username='@Darthacking')
        self.sender.assert_awaited_once()

    async def test_managed_channel_respects_higher_threshold(self):
        nf = NewsFilter(self.ai, 'test-model', self.history, minimum_importance=4, managed_min_importance=5)
        self.replies(analysis(importance=4, depth=4, evidence=4))
        outcome = await nf.process(SAMPLE_ARTICLE, 'https://t.me/HANAchina/1', self.sender,
                                   channel_username='HANAchina', is_fixed=False)
        self.assertIn('선별 제외', outcome)
        self.sender.assert_not_awaited()

    async def test_daily_quota_urgent_reserve_and_channel_cap(self):
        self.history.remember('m1', analysis(topic='태양광'), 'https://t.me/HANAchina/1', 1)
        self.history.remember('m2', analysis(topic='풍력'), 'https://t.me/HANAchina/2', 2)

        nf = NewsFilter(
            self.ai, 'test-model', self.history,
            max_daily_messages=4, daily_urgent_reserve=1,
            max_per_channel_daily=2, max_per_topic_daily=5,
        )
        self.replies(analysis(topic='조선', importance=4, depth=4, evidence=4))
        out_ch = await nf.process(SAMPLE_ARTICLE, 'https://t.me/HANAchina/3', self.sender,
                                  channel_username='HANAchina')
        self.assertIn('채널 일일 한도 초과 제외', out_ch)

        self.history.remember('m3', analysis(topic='방산'), 'https://t.me/other/3', 3)
        nf2 = NewsFilter(
            self.ai, 'test-model', self.history,
            max_daily_messages=4, daily_urgent_reserve=1,
            max_per_channel_daily=4, max_per_topic_daily=5,
        )
        self.replies(
            analysis(topic='전력·에너지', importance=4, depth=4, evidence=4),
            analysis(topic='금리·국채금리', importance=5, depth=4, evidence=4),
            dict(duplicate_id=0, material_update=False, reason='새 사건'),
        )
        out_normal = await nf2.process(SAMPLE_ARTICLE, 'https://t.me/energy_ch/1', self.sender,
                                       channel_username='energy_ch')
        self.assertIn('일일 일반 한도 도달 제외', out_normal)

        out_urgent = await nf2.process(SAMPLE_ARTICLE + ' 금리 인상', 'https://t.me/macro_ch/1', self.sender,
                                       channel_username='macro_ch')
        self.assertIn('전송 완료', out_urgent)
        self.sender.assert_awaited_once()

        # Hard 24h cap skips LLM call altogether
        self.ai.chat.reset_mock()
        out_hard = await nf2.process(SAMPLE_ARTICLE + ' 추가 속보', 'https://t.me/macro_ch/2', self.sender,
                                     channel_username='macro_ch')
        self.assertIn('일일 전송 한도 초과 제외', out_hard)
        self.ai.chat.assert_not_awaited()

    async def test_portal_exception_cannot_send(self):
        self.replies(analysis())
        self.filter.portal_verifier = SimpleNamespace(linked_articles=AsyncMock(return_value=[]), requires=lambda *args: True,
            verify=AsyncMock(side_effect=TimeoutError()))
        with self.assertRaises(TimeoutError):
            await self.filter.process(SAMPLE_ARTICLE, 'a/1', self.sender, channel_id=1030607534)
        self.sender.assert_not_awaited()

    async def test_other_channels_do_not_require_portal_search(self):
        self.replies(analysis())
        verifier = SimpleNamespace(linked_articles=AsyncMock(return_value=[]), requires=lambda *args: False, verify=AsyncMock())
        self.filter.portal_verifier = verifier
        await self.filter.process(SAMPLE_ARTICLE, 'a/1', self.sender, channel_username='other')
        verifier.verify.assert_not_awaited()
        self.sender.assert_awaited_once()

    async def test_verified_source_is_linked_and_persisted(self):
        self.replies(analysis())
        evidence = dict(url='https://v.daum.net/v/20260927093939078', title='포털 보도', reason='일치')
        self.filter.portal_verifier = SimpleNamespace(linked_articles=AsyncMock(return_value=[]), requires=lambda *args: True,
            verify=AsyncMock(return_value=(evidence, '일치')))
        await self.filter.process(SAMPLE_ARTICLE, 'a/1', self.sender, channel_username='best_article')
        self.assertIn(evidence['url'], self.sender.call_args.args[0])
        self.assertEqual(json.loads(self.history.recent()[0]['portal_verification']), evidence)

    async def test_expired_records_are_removed(self):
        self.history.remember(SAMPLE_ARTICLE, analysis(), 'a/1', 1)
        self.history.db.execute('UPDATE delivered SET created = 0')
        self.history.db.commit()
        self.replies(analysis())
        await self.filter.process(SAMPLE_ARTICLE, 'b/1', self.sender)
        self.sender.assert_awaited_once()

    async def test_older_batches_are_checked(self):
        for i in range(16):
            self.history.remember(f'article-{i}', analysis(), f'a/{i}', i)
        self.replies(analysis(), dict(duplicate_id=0, material_update=False, reason='다른 사건'),
                     dict(duplicate_id=1, material_update=False, reason='동일 사건'))
        self.assertIn('같은 사건', await self.filter.process(SAMPLE_ARTICLE, 'b/1', self.sender))
        self.sender.assert_not_awaited()
