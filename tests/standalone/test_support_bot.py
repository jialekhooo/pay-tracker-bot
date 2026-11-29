"""HowMuch Support on Telegram: quick answers from the support page, messages relayed to the developer and
replies relayed back, with only the routing kept."""
import itertools
import time

import pytest
from fastapi.testclient import TestClient

from howmuch_api import diagnostics, main, monitor, site, support_bot, telegram_link
from howmuch_api.database import AppStorage

DEV, USER = 777000111, 424242
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture
def db(tmp_path, monkeypatch):
    storage = AppStorage(tmp_path / 's.sqlite3')
    conn = storage._conn
    conn.executescript(telegram_link.SCHEMA)
    support_bot.ensure_schema(conn)
    with conn:
        conn.execute('INSERT INTO accounts(account_id, apple_sub, created) VALUES(?,?,?)', ('dev', 'apple-dev', int(time.time())))
        conn.execute('INSERT INTO telegram_links VALUES(?,?,?,?)', ('dev', DEV, 'dev', int(time.time())))
    monkeypatch.setenv('HOWMUCH_DEVELOPERS', 'dev')
    monkeypatch.setenv('HOWMUCH_ALERT_TELEGRAM_TOKEN', '123:abc')
    support_bot._recent.clear()
    support_bot._warned.clear()
    yield conn
    storage.close()


@pytest.fixture
def calls(monkeypatch):
    made, ids = [], itertools.count(1000)

    async def fake_call(method, **params):
        made.append((method, params))
        if method in ('sendMessage', 'copyMessage'):
            return {'message_id': next(ids)}
        return True

    monkeypatch.setattr(monitor, 'call', fake_call)
    return made


def message(chat, text=None, message_id=1, reply_to=None, **person):
    body = {'message_id': message_id, 'chat': {'id': chat, 'type': 'private'}, 'from': {'id': chat, **person}}
    if text is not None:
        body['text'] = text
    if reply_to is not None:
        body['reply_to_message'] = {'message_id': reply_to}
    return {'message': body}


def test_the_bot_answers_every_question_on_the_support_page():
    assert len(support_bot.FAQ) == site.SUPPORT_BODY.count('<details>') >= 10
    answers = dict(support_bot.FAQ)
    assert 'Restore purchases' in answers['I bought Pro but it isn’t showing']
    assert 'reportaproblem.apple.com' in answers['How do I ask for a refund?'] and '(' not in answers['How do I ask for a refund?']
    assert f'privacy policy ({site.SITE}/privacy)' in answers['What do you do with my data?']
    assert all('<' not in q + a and '&rsquo;' not in q + a for q, a in support_bot.FAQ)


async def test_start_shows_the_questions_and_a_button_answers_one(db, calls):
    await support_bot.handle(db, message(USER, '/start'))
    method, params = calls[-1]
    assert method == 'sendMessage' and params['text'] == support_bot.WELCOME
    buttons = [row[0] for row in params['reply_markup']['inline_keyboard']]
    assert [b['text'] for b in buttons] == [q for q, _ in support_bot.FAQ]
    await support_bot.handle(db, {'callback_query': {'id': 'q1', 'data': 'faq:1', 'message': {'chat': {'id': USER}}}})
    assert calls[-2] == ('answerCallbackQuery', {'callback_query_id': 'q1'})
    assert calls[-1][1]['text'].startswith(support_bot.FAQ[1][0]) and 'Still stuck?' in calls[-1][1]['text']
    await support_bot.handle(db, {'callback_query': {'id': 'q2', 'data': 'faq:999', 'message': {'chat': {'id': USER}}}})
    assert calls[-1][0] == 'answerCallbackQuery'  # an unknown button is only acknowledged


async def test_a_question_reaches_the_developer_and_the_reply_goes_back(db, calls):
    await support_bot.handle(db, message(USER, 'Pro not showing', message_id=5, first_name='Pat', username='pat'))
    header, copy, thanks = calls
    assert header == ('sendMessage', {'chat_id': DEV, 'text': '💬 Support message from Pat (@pat). Reply to answer.'})
    assert copy == ('copyMessage', {'chat_id': DEV, 'from_chat_id': USER, 'message_id': 5})
    assert thanks == ('sendMessage', {'chat_id': USER, 'text': support_bot.RECEIVED})
    # Only the routing is kept, never the message.
    assert [tuple(r)[:3] for r in db.execute('SELECT * FROM support_threads ORDER BY dev_message')] == [(DEV, 1000, USER), (DEV, 1001, USER)]
    calls.clear()
    await support_bot.handle(db, message(USER, 'also on iPad', message_id=6))
    assert [m for m, _ in calls] == ['sendMessage', 'copyMessage']  # no second "thanks" so soon
    calls.clear()
    await support_bot.handle(db, message(DEV, 'Tap Restore purchases', message_id=50, reply_to=1001))
    assert calls[0] == ('copyMessage', {'chat_id': USER, 'from_chat_id': DEV, 'message_id': 50})
    assert calls[1][0] == 'setMessageReaction' and calls[1][1]['message_id'] == 50


async def test_developer_messages_that_are_not_replies_get_help_or_the_summary(db, calls, monkeypatch):
    await support_bot.handle(db, message(DEV, '/start'))
    assert calls[-1][1]['text'] == support_bot.DEVELOPER_HELP
    await support_bot.handle(db, message(DEV, 'hello', reply_to=99))
    assert "there's no one to send this to" in calls[-1][1]['text']
    sent = []

    async def fake_send(chat, text):
        sent.append((chat, text))
        return True

    monitor.ensure_schema(db)
    diagnostics.ensure_schema(db)
    monkeypatch.setattr(monitor, 'send', fake_send)
    await support_bot.handle(db, message(DEV, '/summary'))
    assert sent and sent[0][0] == DEV and sent[0][1].startswith('<b>HowMuch: the last day</b>')


async def test_floods_are_dropped_with_one_note_and_group_chats_are_ignored(db, calls, monkeypatch):
    monkeypatch.setattr(support_bot, 'LIMIT', 2)
    for n in range(5):
        await support_bot.handle(db, message(USER, f'msg {n}', message_id=n), now=1000 + n)
    copies = [p for m, p in calls if m == 'copyMessage']
    notes = [p for m, p in calls if m == 'sendMessage' and p['text'] == support_bot.SLOW_DOWN]
    assert len(copies) == 2 and len(notes) == 1
    calls.clear()
    group = message(USER, 'hi')
    group['message']['chat']['type'] = 'group'
    await support_bot.handle(db, group)
    assert calls == []


async def test_without_a_developer_people_are_told_to_email(db, calls, monkeypatch):
    monkeypatch.setenv('HOWMUCH_DEVELOPERS', '')
    await support_bot.handle(db, message(USER, 'help'))
    assert calls == [('sendMessage', {'chat_id': USER, 'text': support_bot.UNAVAILABLE})] and site.CONTACT in support_bot.UNAVAILABLE


def test_the_webhook_needs_telegrams_secret(tmp_path, monkeypatch):
    monkeypatch.setenv('HOWMUCH_DB', str(tmp_path / 'w.sqlite3'))
    monkeypatch.setenv('HOWMUCH_ALERT_TELEGRAM_TOKEN', '123:abc')
    seen = []

    async def fake_handle(db, update, now=None):
        seen.append(update)

    async def quiet(*args, **kwargs):
        return True

    monkeypatch.setattr(support_bot, 'handle', fake_handle)
    monkeypatch.setattr(monitor, 'call', quiet)
    with TestClient(main.app) as client:
        assert client.post('/v1/support/telegram', json={}).status_code == 401
        assert client.post('/v1/support/telegram', json={}, headers={'X-Telegram-Bot-Api-Secret-Token': 'wrong'}).status_code == 401
        ok = client.post('/v1/support/telegram', json={'update_id': 1}, headers={'X-Telegram-Bot-Api-Secret-Token': support_bot.webhook_secret()})
        assert ok.status_code == 200 and seen == [{'update_id': 1}]
        monkeypatch.delenv('HOWMUCH_ALERT_TELEGRAM_TOKEN')
        assert client.post('/v1/support/telegram', json={}, headers={'X-Telegram-Bot-Api-Secret-Token': support_bot.webhook_secret()}).status_code == 401
