import argparse
import asyncio
import hashlib
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import load_dotenv
from telethon import TelegramClient, events, types, utils
from llm_client import create_llm_client, get_llm_model
from news_filter import History, NewsFilter
from portal_verifier import PortalVerifier

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

load_dotenv()

API_ID = os.getenv('TELEGRAM_API_ID')
API_HASH = os.getenv('TELEGRAM_API_HASH')
RAW_CHANNELS = os.getenv('TARGET_CHANNELS', '')
TARGET_CHANNELS_FILE = os.getenv('TARGET_CHANNELS_FILE', '').strip()
CHANNELS_RELOAD_SECONDS = int(os.getenv('CHANNELS_RELOAD_SECONDS', '30'))
DESTINATION_CHAT_ID = os.getenv('DESTINATION_CHAT_ID')


def parse_channel_entries(text, source):
    entries = []
    seen = set()
    for number, raw in enumerate(text.splitlines(), 1):
        value = raw.split('#', 1)[0].strip()
        if not value:
            continue
        if value.lstrip('-').isdigit():
            entry = int(value)
            key = str(entry)
        else:
            if value.startswith('https://'):
                url = urlsplit(value)
                if (url.netloc.lower() != 't.me' or url.query or url.fragment
                        or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', url.path.strip('/'))):
                    raise ValueError(f'{source}:{number}: 공개 채널 URL이 아닙니다: {value}')
                value = url.path.strip('/')
            elif value.startswith('@'):
                value = value[1:]
            if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', value):
                raise ValueError(f'{source}:{number}: 잘못된 채널 handle: {value}')
            entry = '@' + value
            key = entry.casefold()
        if key not in seen:
            entries.append(entry)
            seen.add(key)
    return entries


target_channels = []
for ch in RAW_CHANNELS.split(','):
    ch = ch.strip()
    if not ch:
        continue
    if (ch.startswith('-') and ch[1:].isdigit()) or ch.isdigit():
        target_channels.append(int(ch))
    else:
        target_channels.append(ch)

telegram_client = TelegramClient('telegram_session', API_ID, API_HASH)

news_filter = None


def unique_channels(channels):
    result = []
    seen = set()
    for channel in channels:
        peer_id = utils.get_peer_id(channel)
        if peer_id not in seen:
            seen.add(peer_id)
            result.append(channel)
    return result


async def resolve_channels(configured, source, allow_unjoined=False):
    channels = []
    failed = []
    for item in configured:
        try:
            channel = await telegram_client.get_entity(item)
            if not getattr(channel, 'broadcast', False) and not getattr(channel, 'megagroup', False):
                raise ValueError('채널/슈퍼그룹이 아닙니다.')
            if getattr(channel, 'left', False) and not allow_unjoined:
                raise RuntimeError('감시 계정이 채널에 가입되어 있지 않습니다.')
            channels.append(channel)
            logger.info('%s 채널 확인: %s (id=%s)', source, item, channel.id)
        except Exception:
            logger.exception('%s 채널 제외/확인 실패: %s', source, item)
            failed.append(item)
    return unique_channels(channels), failed


def read_managed_channel_file(path, current_signature=None):
    raw = Path(path).read_bytes()
    signature = hashlib.sha256(raw).digest()
    if signature == current_signature:
        return None, signature
    return parse_channel_entries(raw.decode('utf-8-sig'), str(path)), signature


@dataclass
class PublicChannelCursor:
    channel: types.Channel
    active_since: datetime
    last_message_id: int = 0


def set_watched_channels(channels, subscribed_ids, public_cursors):
    subscribed_ids.clear()
    new_cursors = {}
    active_since = datetime.now(timezone.utc)
    for channel in channels:
        peer_id = utils.get_peer_id(channel)
        if getattr(channel, 'left', False):
            new_cursors[peer_id] = public_cursors.get(peer_id) or PublicChannelCursor(
                channel, active_since
            )
        else:
            subscribed_ids.add(peer_id)
    public_cursors.clear()
    public_cursors.update(new_cursors)
    logger.info('미가입 공개 채널 조회 대상: %s개', len(public_cursors))


async def poll_public_channels(public_cursors):
    while True:
        await asyncio.sleep(CHANNELS_RELOAD_SECONDS)
        for peer_id, cursor in list(public_cursors.items()):
            if public_cursors.get(peer_id) is not cursor:
                continue
            try:
                async for message in telegram_client.iter_messages(
                    cursor.channel, limit=100, reverse=True, min_id=cursor.last_message_id,
                    offset_date=None if cursor.last_message_id else cursor.active_since,
                ):
                    if public_cursors.get(peer_id) is not cursor:
                        break
                    if isinstance(message, types.Message) and message.date >= cursor.active_since:
                        await process_message(message, is_fixed=False)
                    cursor.last_message_id = message.id
            except Exception:
                logger.exception('미가입 공개 채널 조회 실패: %s', peer_id)


async def watch_managed_channels(path, static_channels, subscribed_ids, public_cursors,
                                 destination_peer_id, current_signature):
    while True:
        await asyncio.sleep(CHANNELS_RELOAD_SECONDS)
        try:
            entries, signature = read_managed_channel_file(path, current_signature)
            if entries is None:
                continue
            managed_channels, failed = await resolve_channels(
                entries, '관리 목록', allow_unjoined=True
            )
            if failed:
                raise RuntimeError(
                    f'관리 목록 {len(failed)}개 채널 확인에 실패해 이전 감시 목록을 유지합니다.'
                )
            channels = unique_channels(static_channels + managed_channels)
            if not channels:
                raise RuntimeError('변경된 감시 목록이 비어 있어 이전 목록을 유지합니다.')
            if destination_peer_id in {utils.get_peer_id(ch) for ch in channels}:
                raise ValueError('수신 대상이 관리 감시 목록에 포함되어 변경을 보류합니다.')
            set_watched_channels(channels, subscribed_ids, public_cursors)
            current_signature = signature
            logger.info('관리 채널 목록 갱신: 전체 %s개, 매니저 목록 %s개',
                        len(channels), len(managed_channels))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('관리 채널 목록 재적용 실패; 다음 확인 때 다시 시도합니다.')


async def process_message(message, *, is_fixed):
    text = message.text or ''
    # TextUrl entities carry addresses that are absent from visible message text.
    for entity in message.entities or []:
        url = getattr(entity, 'url', None)
        if isinstance(url, str) and url.startswith(('https://', 'http://')) and url not in text:
            text += '\n' + url
    if not text:
        return
    logger.info("새 메시지 수신: chat=%s id=%s", message.chat_id, message.id)
    try:
        chat = await message.get_chat()
        username = getattr(chat, 'username', None)
        if username:
            source = f"https://t.me/{username}/{message.id}"
        elif message.is_channel:
            source = f"https://t.me/c/{chat.id}/{message.id}"
        else:
            source = f"{getattr(chat, 'title', '채팅')} / 메시지 {message.id}"
        dest = int(DESTINATION_CHAT_ID) if DESTINATION_CHAT_ID.lstrip('-').isdigit() else DESTINATION_CHAT_ID

        async def send(brief):
            from telegram_delivery import send_notification
            prefix = '[고정 채널]' if is_fixed else '[주간 관리 채널]'
            return await send_notification(telegram_client, dest, f'{prefix}\n{brief}')

        outcome = await news_filter.process(text, source, send,
                                            channel_username=username, channel_id=chat.id,
                                            is_fixed=is_fixed)
        logger.info("chat=%s source_id=%s %s", message.chat_id, message.id, outcome)
    except Exception:
        logger.exception("분석/중복 확인/전송 실패: chat=%s source_id=%s", message.chat_id, message.id)


async def main(check_latest=False):
    global news_filter
    if (not target_channels and not TARGET_CHANNELS_FILE) or not DESTINATION_CHAT_ID:
        raise ValueError("TARGET_CHANNELS 또는 TARGET_CHANNELS_FILE, DESTINATION_CHAT_ID를 설정하세요.")
    if TARGET_CHANNELS_FILE and not 5 <= CHANNELS_RELOAD_SECONDS <= 3600:
        raise ValueError('CHANNELS_RELOAD_SECONDS는 5~3600초여야 합니다.')
    history = History(os.getenv('NEWS_DB_PATH', 'news_history.sqlite3'),
                      hours=int(os.getenv('DEDUP_HOURS', '72')))
    llm_client = create_llm_client()
    llm_model = get_llm_model()
    logger.info("LLM 모델 설정: %s", llm_model)
    min_importance = int(os.getenv('MIN_IMPORTANCE', '4'))
    min_depth = int(os.getenv('MIN_DEPTH', '3'))
    min_evidence = int(os.getenv('MIN_EVIDENCE', '4'))
    strict_content = os.getenv('STRICT_CONTENT_FILTER', 'true').strip().lower() == 'true'
    managed_min_raw = os.getenv('MANAGED_MIN_IMPORTANCE', '').strip()
    managed_min_importance = int(managed_min_raw) if managed_min_raw else min_importance
    max_daily_messages = int(os.getenv('MAX_DAILY_MESSAGES', '25'))
    daily_urgent_reserve = int(os.getenv('DAILY_URGENT_RESERVE', '5'))
    max_per_channel_daily = int(os.getenv('MAX_PER_CHANNEL_DAILY', '4'))
    max_per_topic_daily = int(os.getenv('MAX_PER_TOPIC_DAILY', '5'))
    min_article_chars = int(os.getenv('MIN_ARTICLE_CHARS', '20'))
    material_update_cooldown_hours = int(os.getenv('MATERIAL_UPDATE_COOLDOWN_HOURS', '6'))
    strict_channels = os.getenv('STRICT_CHANNELS', '')
    news_filter = NewsFilter(
        llm_client,
        llm_model,
        history,
        min_importance,
        portal_verifier=PortalVerifier(
            max_age_days=int(os.getenv('PORTAL_MAX_AGE_DAYS', '7'))),
        min_depth=min_depth,
        min_evidence=min_evidence,
        strict_content=strict_content,
        managed_min_importance=managed_min_importance,
        max_daily_messages=max_daily_messages,
        daily_urgent_reserve=daily_urgent_reserve,
        max_per_channel_daily=max_per_channel_daily,
        max_per_topic_daily=max_per_topic_daily,
        min_article_chars=min_article_chars,
        material_update_cooldown_hours=material_update_cooldown_hours,
        strict_channels=strict_channels,
    )
    logger.info(
        "필터 기준: 중요도>=%s(관리>=%s) 깊이>=%s 근거>=%s 유형필터=%s | "
        "24h한도 전체=%s(긴급예비=%s) 채널=%s 분야=%s | 중복=%sh 배치=%s 교차분야=%s",
        min_importance, managed_min_importance, min_depth, min_evidence, strict_content,
        max_daily_messages, news_filter.daily_urgent_reserve, max_per_channel_daily,
        max_per_topic_daily, history.hours, os.getenv('DEDUP_BATCH_SIZE', '12'),
        os.getenv('DEDUP_SAME_TOPIC_ONLY', 'false').strip().lower() != 'true',
    )
    deal_bridge = None
    bond_monitor = None
    bond_scheduler = None
    logger.info("@best_article 추가 필터: 네이버·다음 기사 본문 대조 필수 (API 키 불필요)")
    logger.info("Telegram 연결 시작...")
    try:
        await telegram_client.connect()
        if not await telegram_client.is_user_authorized():
            raise RuntimeError("Telegram 로그인이 필요합니다. docker compose run --rm telegram-filter python -u main.py --login 을 실행하세요.")
        # Warm the entity cache, including private numeric channel/destination IDs.
        await telegram_client.get_dialogs()
        static_channels, _ = await resolve_channels(target_channels, '고정 설정')
        managed_channels = []
        managed_signature = None
        if TARGET_CHANNELS_FILE:
            try:
                managed_targets, signature = read_managed_channel_file(TARGET_CHANNELS_FILE)
                managed_channels, failed = await resolve_channels(
                    managed_targets, '관리 목록', allow_unjoined=True
                )
                if not failed:
                    managed_signature = signature
            except (OSError, ValueError):
                logger.exception('관리 목록 초기 읽기 실패; 다음 확인 때 다시 시도합니다.')
        channels = unique_channels(static_channels + managed_channels)
        if not channels:
            raise RuntimeError("접근 가능한 감시 채널이 없습니다.")
        logger.info("감시 활성화: 고정 설정 %s개 + 관리 목록 %s개 → %s개",
                    len(static_channels), len(managed_channels), len(channels))
        dest = int(DESTINATION_CHAT_ID) if DESTINATION_CHAT_ID.lstrip('-').isdigit() else DESTINATION_CHAT_ID
        destination = await telegram_client.get_input_entity(dest)
        if utils.get_peer_id(destination) in {utils.get_peer_id(ch) for ch in channels}:
            raise ValueError("수신 대상은 감시 채널과 달라야 합니다.")
        if check_latest:
            for channel in channels:
                messages = await telegram_client.get_messages(channel, limit=1)
                for message in messages:
                    try:
                        result = await news_filter.analyze(message.raw_text) if message.raw_text else None
                        logger.info("진단: channel=%s message=%s date=%s 판정=%s (전송 안 함)",
                                    channel.id, message.id, message.date, result)
                    except Exception:
                        logger.exception("진단 실패: channel=%s message=%s", channel.id, message.id)
            return
        if os.getenv('DEALS_WEBHOOK_TOKEN'):
            from deal_bridge import DealBridge

            async def send_deal(message):
                from telegram_delivery import send_notification
                return await send_notification(telegram_client, destination, message)

            deal_bridge = DealBridge(os.getenv('DEALS_CONFIG_PATH', 'deal_watchlist.json'),
                                     os.getenv('DEALS_DB_PATH', 'deal_notifications.sqlite3'),
                                     os.environ['DEALS_WEBHOOK_TOKEN'], send_deal)
            await deal_bridge.start(host=os.getenv('DEALS_HOST', '0.0.0.0'),
                                    port=int(os.getenv('DEALS_PORT', '8090')))
        if os.getenv('BOND_MONITOR_ENABLED', 'false').lower() == 'true':
            from bond_monitor import BondMonitor

            async def send_bond(message):
                from telegram_delivery import send_notification
                return await send_notification(telegram_client, destination, message)

            bond_monitor = BondMonitor(send_bond)
            bond_scheduler = bond_monitor.start()
            logger.info('회사채 감시 예약 완료 (Asia/Seoul, 기존 Telethon 연결 공유)')
        subscribed_ids = set()
        public_cursors = {}
        set_watched_channels(channels, subscribed_ids, public_cursors)
        fixed_peer_ids = {utils.get_peer_id(channel) for channel in static_channels}

        async def handler(event):
            await process_message(event.message, is_fixed=event.chat_id in fixed_peer_ids)

        telegram_client.add_event_handler(
            handler, events.NewMessage(func=lambda event: event.chat_id in subscribed_ids)
        )
        channel_tasks = []
        if TARGET_CHANNELS_FILE:
            channel_tasks.append(asyncio.create_task(
                watch_managed_channels(TARGET_CHANNELS_FILE, static_channels,
                                       subscribed_ids, public_cursors,
                                       utils.get_peer_id(destination), managed_signature),
                name='managed-channel-list-reload',
            ))
            channel_tasks.append(asyncio.create_task(
                poll_public_channels(public_cursors), name='public-channel-poll',
            ))
        logger.info("필터 준비 완료. 지금부터 새 메시지를 처리합니다. 이전 글은 --check-latest로 전송 없이 확인할 수 있습니다.")
        try:
            await telegram_client.run_until_disconnected()
        finally:
            for task in channel_tasks:
                task.cancel()
            await asyncio.gather(*channel_tasks, return_exceptions=True)
    finally:
        if bond_scheduler:
            bond_scheduler.shutdown(wait=False)
        if bond_monitor:
            async with bond_monitor.lock:
                await bond_monitor.close()
        if deal_bridge:
            await deal_bridge.close()
        if hasattr(llm_client, 'close'):
            await llm_client.close()
        await telegram_client.disconnect()
        history.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-latest', action='store_true', help='채널별 최신 글을 판정만 하고 종료')
    parser.add_argument('--login', action='store_true', help='대화형 Telegram 최초 로그인')
    args = parser.parse_args()
    if args.login:
        telegram_client.start()
        telegram_client.disconnect()
    else:
        asyncio.run(main(args.check_latest))
