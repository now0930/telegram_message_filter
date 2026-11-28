import ast
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

source = Path(__file__).parents[1] / 'telegram_message_filter' / 'main.py'
process_message = next(node for node in ast.parse(source.read_text()).body
                       if isinstance(node, ast.AsyncFunctionDef) and node.name == 'process_message')

class HandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Tests must never inherit the running service's real bot credentials.
        environment = patch.dict(os.environ, TELEGRAM_BOT_TOKEN='')
        environment.start()
        self.addCleanup(environment.stop)

    def setup_handler(self):
        client = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=42)))
        async def process(text, source, send, **kwargs):
            await send('요약: ' + text + '\n' + source)
            return '전송 완료'
        editor = SimpleNamespace(process=AsyncMock(side_effect=process))
        namespace = dict(telegram_client=client, news_filter=editor,
                         DESTINATION_CHAT_ID='-123', logger=logging.getLogger('test'))
        exec(compile(ast.Module(body=[process_message], type_ignores=[]), str(source), 'exec'), namespace)
        message = SimpleNamespace(text='뉴스', id=7, entities=[], chat_id=-100123, is_channel=True,
                                  get_chat=AsyncMock(return_value=SimpleNamespace(
                                      title='테스트', username='test_channel', id=123)))
        return namespace['process_message'], message, client, editor

    async def test_plain_summary_with_public_source(self):
        run, message, client, _ = self.setup_handler()
        await run(message, is_fixed=True)
        client.send_message.assert_awaited_once_with(-123, '[고정 채널]\n요약: 뉴스\nhttps://t.me/test_channel/7',
                                                    parse_mode=None, link_preview=False)

    async def test_weekly_managed_summary_has_source_prefix(self):
        run, message, client, _ = self.setup_handler()
        await run(message, is_fixed=False)
        client.send_message.assert_awaited_once_with(
            -123, '[주간 관리 채널]\n요약: 뉴스\nhttps://t.me/test_channel/7',
            parse_mode=None, link_preview=False,
        )

    async def test_hidden_link_is_included_in_analysis(self):
        run, message, client, editor = self.setup_handler()
        message.entities = [SimpleNamespace(url='https://example.com/article')]
        await run(message, is_fixed=True)
        self.assertIn('https://example.com/article', editor.process.call_args.args[0])

    async def test_private_source(self):
        run, message, client, _ = self.setup_handler()
        message.get_chat.return_value.username = None
        await run(message, is_fixed=True)
        self.assertIn('https://t.me/c/123/7', client.send_message.call_args.args[1])

    async def test_empty_message_is_ignored(self):
        run, message, client, editor = self.setup_handler()
        message.text = None
        await run(message, is_fixed=True)
        editor.process.assert_not_awaited()
        client.send_message.assert_not_awaited()

    async def test_error_is_logged(self):
        run, message, client, _ = self.setup_handler()
        client.send_message.side_effect = RuntimeError('no permission')
        with self.assertLogs('test', level='ERROR') as logs:
            await run(message, is_fixed=True)
        self.assertIn('전송 실패', logs.output[0])
