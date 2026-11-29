"""HowMuch Support on Telegram (@howmuchsupportbot): quick answers for anyone, and a relay to the developers.

- /start or /help shows the support page's questions as buttons; tapping one answers it.
- Anything else someone sends (text, a screenshot, a file) is copied to the developers with a line saying who sent
  it. A developer answers by replying to that message, and the bot sends the reply back to the person.
- For the developers the same chat carries the error alerts and the morning summary (monitor.py); /summary sends
  the summary now.

Telegram delivers updates to /v1/support/telegram. The webhook is registered at start-up with a secret derived
from the bot token, so no second secret is needed. The server doesn't keep the messages: only which relayed copy
belongs to which chat (support_threads, 90 days), so replies find their way back.
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import logging
import os
import sqlite3
import time

from fastapi import APIRouter, Header, HTTPException, Request

from . import monitor, site

log = logging.getLogger('howmuch.support')
router = APIRouter()
API_URL = os.environ.get('HOWMUCH_API_URL', 'https://howmuch-ios.fly.dev')
KEEP_SECONDS = 90 * 24 * 3600
ACK_EVERY = 6 * 3600
# Per person: at most this many messages relayed in ten minutes. More are dropped (with one note to the sender).
LIMIT, WINDOW = 20, 600
FAQ = site.faq_items(site.SUPPORT_BODY)

SCHEMA = """
CREATE TABLE IF NOT EXISTS support_threads (
 dev_chat INTEGER NOT NULL, dev_message INTEGER NOT NULL, user_chat INTEGER NOT NULL, created INTEGER NOT NULL,
 PRIMARY KEY(dev_chat, dev_message)
);
CREATE INDEX IF NOT EXISTS support_threads_user ON support_threads(user_chat, created);
"""

WELCOME = ("Hi! This is HowMuch Support.\n\n"
           "Tap a question below for a quick answer, or just type your question here and we'll reply in this chat, "
           "usually within a day.\n\n"
           "It helps to include the app version (at the bottom of Settings), your iPhone model and what you tapped. "
           "A screenshot helps too. Please never send passwords or bank statements.")
RECEIVED = "Thanks, we've got your message and will reply here, usually within a day."
STILL_STUCK = "\n\nStill stuck? Type your question here and we'll reply."
UNAVAILABLE = f"Sorry, support on Telegram isn't available right now. Please email {site.CONTACT}."
SLOW_DOWN = "That's a lot of messages at once. We've got the earlier ones and will reply soon."
DEVELOPER_HELP = ("This is HowMuch Support. Error alerts and the 9am summary arrive here, and so do people's support "
                  "messages. Reply to one of their messages to answer them. /summary sends the summary now.")

_recent: dict[int, collections.deque] = {}
_warned: dict[int, float] = {}


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def webhook_secret() -> str:
    return hmac.new(monitor.token().encode(), b'howmuch-support-webhook', hashlib.sha256).hexdigest()


def keyboard() -> dict:
    return {'inline_keyboard': [[{'text': question, 'callback_data': f'faq:{n}'}] for n, (question, _) in enumerate(FAQ)]}


async def register() -> None:
    """Points Telegram at this server and sets the bot's commands and description. Safe to repeat."""
    if not monitor.token():
        return
    await monitor.call('setWebhook', url=f'{API_URL}/v1/support/telegram', secret_token=webhook_secret(),
                       allowed_updates=['message', 'callback_query'])
    await monitor.call('setMyCommands', commands=[{'command': 'start', 'description': 'Common questions and how to reach us'}])
    await monitor.call('setMyShortDescription', short_description='Help with HowMuch: Work & Pay. Quick answers, or message us.')
    await monitor.call('setMyDescription', description=(
        'Help with HowMuch: Work & Pay. Tap Start for answers to common questions, or type your question and we '
        "will reply here."))


@router.post('/support/telegram')
async def webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    if not monitor.token() or not x_telegram_bot_api_secret_token or not hmac.compare_digest(x_telegram_bot_api_secret_token, webhook_secret()):
        raise HTTPException(401)
    update = await request.json()
    db = request.app.state.storage._conn
    try:
        await handle(db, update)
    except Exception:  # logged as an error, so the developers hear about it; Telegram still gets 200 and moves on
        log.exception('support update failed')
    return {'ok': True}


async def handle(db: sqlite3.Connection, update: dict, now: float | None = None) -> None:
    now = now or time.time()
    ensure_schema(db)
    if 'callback_query' in update:
        return await answer_button(update['callback_query'])
    message = update.get('message')
    if not message or message.get('chat', {}).get('type') != 'private':
        return
    chat = message['chat']['id']
    developers = monitor.developer_chats(db)
    if chat in developers:
        return await from_developer(db, message, chat)
    text = (message.get('text') or '').strip()
    if text.split('@')[0] in ('/start', '/help'):
        await monitor.call('sendMessage', chat_id=chat, text=WELCOME, reply_markup=keyboard())
        return
    await from_user(db, message, chat, developers, now)


async def answer_button(query: dict) -> None:
    await monitor.call('answerCallbackQuery', callback_query_id=query['id'])
    data, chat = query.get('data', ''), query.get('message', {}).get('chat', {}).get('id')
    if chat is None or not data.startswith('faq:') or not data[4:].isdigit() or int(data[4:]) >= len(FAQ):
        return
    question, answer = FAQ[int(data[4:])]
    await monitor.call('sendMessage', chat_id=chat, text=f'{question}\n\n{answer}{STILL_STUCK}', disable_web_page_preview=True)


def _over_limit(chat: int, now: float) -> bool:
    hits = _recent.setdefault(chat, collections.deque())
    while hits and hits[0] <= now - WINDOW:
        hits.popleft()
    hits.append(now)
    if len(_recent) > 10_000:
        for key in [k for k, v in _recent.items() if not v or v[-1] <= now - WINDOW]:
            _recent.pop(key, None)
    return len(hits) > LIMIT


def _sender(message: dict) -> str:
    person = message.get('from') or {}
    name = ' '.join(part for part in (person.get('first_name'), person.get('last_name')) if part) or 'Someone'
    return name + (f" (@{person['username']})" if person.get('username') else '')


async def from_user(db: sqlite3.Connection, message: dict, chat: int, developers: list[int], now: float) -> None:
    if not developers:
        await monitor.call('sendMessage', chat_id=chat, text=UNAVAILABLE)
        return
    if _over_limit(chat, now):
        if now - _warned.get(chat, 0) > WINDOW:
            _warned[chat] = now
            await monitor.call('sendMessage', chat_id=chat, text=SLOW_DOWN)
        return
    recent = db.execute('SELECT 1 FROM support_threads WHERE user_chat=? AND created>? LIMIT 1', (chat, int(now - ACK_EVERY))).fetchone()
    delivered = 0
    for developer in developers:
        header = await monitor.call('sendMessage', chat_id=developer, text=f'💬 Support message from {_sender(message)}. Reply to answer.')
        copy = await monitor.call('copyMessage', chat_id=developer, from_chat_id=chat, message_id=message['message_id'])
        sent = [result['message_id'] for result in (header, copy) if isinstance(result, dict) and 'message_id' in result]
        with db:
            db.execute('DELETE FROM support_threads WHERE created<?', (int(now - KEEP_SECONDS),))
            db.executemany('INSERT OR REPLACE INTO support_threads VALUES(?,?,?,?)', [(developer, m, chat, int(now)) for m in sent])
        delivered += 1 if isinstance(copy, dict) else 0
    if not delivered:
        await monitor.call('sendMessage', chat_id=chat, text=UNAVAILABLE)
    elif recent is None:
        await monitor.call('sendMessage', chat_id=chat, text=RECEIVED)


async def from_developer(db: sqlite3.Connection, message: dict, chat: int) -> None:
    reply_to = (message.get('reply_to_message') or {}).get('message_id')
    if reply_to is not None:
        row = db.execute('SELECT user_chat FROM support_threads WHERE dev_chat=? AND dev_message=?', (chat, reply_to)).fetchone()
        if row is None:
            await monitor.call('sendMessage', chat_id=chat, text="That message isn't from someone asking for help (or it's over 90 days old), so there's no one to send this to.")
            return
        copied = await monitor.call('copyMessage', chat_id=row[0], from_chat_id=chat, message_id=message['message_id'])
        if isinstance(copied, dict):
            await monitor.call('setMessageReaction', chat_id=chat, message_id=message['message_id'], reaction=[{'type': 'emoji', 'emoji': '👍'}])
        else:
            await monitor.call('sendMessage', chat_id=chat, text="Couldn't deliver that: they may have blocked the bot or deleted the chat.")
        return
    text = (message.get('text') or '').strip()
    if text.split('@')[0] == '/summary':
        monitor.flush_timings(db)
        await monitor.send(chat, monitor.summary_text(monitor.stats(db)))
    else:
        await monitor.call('sendMessage', chat_id=chat, text=DEVELOPER_HELP)
