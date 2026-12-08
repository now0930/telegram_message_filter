import ast
import asyncio
from datetime import datetime, timezone
import hashlib
import logging
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
import unittest
from unittest.mock import AsyncMock, MagicMock

source = Path(__file__).parents[1] / 'telegram_message_filter' / 'main.py'
function_names = {
    'main', 'parse_channel_entries', 'read_managed_channel_file', 'resolve_channels',
    'set_watched_channels', 'unique_channels', 'watch_managed_channels',
}
functions = [
    node for node in ast.parse(source.read_text()).body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in function_names
]


def load_channel_functions(**dependencies):
    namespace = dict(
        asyncio=asyncio, datetime=datetime, timezone=timezone, hashlib=hashlib,
        Path=Path, re=re, urlsplit=urlsplit, CHANNELS_RELOAD_SECONDS=30,
        logger=logging.getLogger('startup-test'),
        utils=SimpleNamespace(get_peer_id=lambda entity: entity.id),
    )
    namespace.update(dependencies)
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), namespace)
    return namespace


class StartupTests(unittest.IsolatedAsyncioTestCase):
    def setup_main(self, entities):
        client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(),
            is_user_authorized=AsyncMock(return_value=True), get_dialogs=AsyncMock(),
            get_entity=AsyncMock(side_effect=entities),
            get_input_entity=AsyncMock(return_value=SimpleNamespace(id=-99)),
            add_event_handler=MagicMock(), run_until_disconnected=AsyncMock())
        history = MagicMock()
        events = SimpleNamespace(NewMessage=MagicMock())
        namespace = load_channel_functions(
            os=SimpleNamespace(getenv=lambda name, default=None: default),
            History=MagicMock(return_value=history), NewsFilter=MagicMock(),
            PortalVerifier=MagicMock(), create_llm_client=MagicMock(return_value=None),
            get_llm_model=MagicMock(return_value='test-model'), telegram_client=client,
            target_channels=['@a', '@b'], TARGET_CHANNELS_FILE='', DESTINATION_CHAT_ID='-99',
            events=events,
        )
        return namespace['main'], client, history, events

    async def test_invalid_channel_does_not_disable_healthy_channel(self):
        channel = SimpleNamespace(id=1, left=False, broadcast=True)
        run, client, history, events = self.setup_main([ValueError('invalid username'), channel])
        with self.assertLogs('startup-test', level='INFO'):
            await run()
        accepts = events.NewMessage.call_args.kwargs['func']
        self.assertTrue(accepts(SimpleNamespace(chat_id=channel.id)))
        self.assertFalse(accepts(SimpleNamespace(chat_id=2)))
        client.run_until_disconnected.assert_awaited_once()
        client.disconnect.assert_awaited_once()
        history.close.assert_called_once()

    async def test_unjoined_and_bot_are_not_monitored(self):
        run, client, history, _ = self.setup_main([
            SimpleNamespace(id=1, left=True, broadcast=True),
            SimpleNamespace(id=2, bot=True)])
        with self.assertLogs('startup-test', level='ERROR'), self.assertRaises(RuntimeError):
            await run()
        client.add_event_handler.assert_not_called()
        client.disconnect.assert_awaited_once()
        history.close.assert_called_once()


    async def test_unchanged_contents_are_skipped_and_replacement_updates_watch_set(self):
        fixed = SimpleNamespace(id=1, broadcast=True)
        old = SimpleNamespace(id=2, broadcast=True)
        new = SimpleNamespace(id=3, broadcast=True)
        entities = {'@fixed': fixed, '@Newer': new}
        client = SimpleNamespace(get_entity=AsyncMock(side_effect=entities.__getitem__))
        subscribed_ids = {fixed.id, old.id}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'channels.txt'
            path.write_text('# AI\nhttps://t.me/older\n', encoding='utf-8')
            ticks = iter(('touch', 'replace', 'stop'))

            async def advance_file(_interval):
                step = next(ticks)
                if step == 'touch':
                    path.touch()
                elif step == 'replace':
                    client.get_entity.assert_not_awaited()
                    replacement = path.with_suffix('.new')
                    replacement.write_text('# AI\n@fixed\n@Newer\n@newer\n', encoding='utf-8')
                    replacement.replace(path)
                else:
                    raise asyncio.CancelledError

            namespace = load_channel_functions(
                asyncio=SimpleNamespace(sleep=advance_file, CancelledError=asyncio.CancelledError),
                telegram_client=client,
            )
            entries, signature = namespace['read_managed_channel_file'](path)
            self.assertEqual(entries, ['@older'])
            with self.assertLogs('startup-test', level='INFO'), self.assertRaises(asyncio.CancelledError):
                await namespace['watch_managed_channels'](path, [fixed], subscribed_ids, {}, -99, signature)

        self.assertEqual(subscribed_ids, {fixed.id, new.id})
        self.assertEqual([call.args[0] for call in client.get_entity.await_args_list], ['@fixed', '@Newer'])
