"""The developers' alerts bot: new problems alert at once (but not over and over), a summary goes every morning,
and nothing personal is ever sent."""
import logging
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from howmuch_api import diagnostics, main, monitor, telegram_link
from howmuch_api.database import AppStorage

ME, OTHER = 'dev-account', 'someone-else'
CHAT = 777000111
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture
def db(tmp_path, monkeypatch):
    storage = AppStorage(tmp_path / 'm.sqlite3')
    conn = storage._conn
    diagnostics.ensure_schema(conn)
    monitor.ensure_schema(conn)
    conn.executescript(telegram_link.SCHEMA)
    now = int(time.time())
    with conn:
        for account, sub, email in ((ME, 'apple-1', 'dev@example.com'), (OTHER, 'apple-2', 'pat@example.com')):
            conn.execute('INSERT INTO accounts(account_id, apple_sub, email, display_name, created) VALUES(?,?,?,?,?)',
                         (account, sub, email, 'Pat Tan', now - 3600))
        conn.execute('INSERT INTO telegram_links VALUES(?,?,?,?)', (ME, CHAT, 'dev', now))
        conn.execute('INSERT INTO telegram_links VALUES(?,?,?,?)', (OTHER, 555, 'pat', now))
        conn.execute('INSERT INTO documents VALUES(?,?,?,?)', (OTHER, 1, '{}', now - 60))
    monkeypatch.setenv('HOWMUCH_DEVELOPERS', ME)
    monkeypatch.setenv('HOWMUCH_ALERT_TELEGRAM_TOKEN', '123:abc')
    monitor._logged.clear()
    monitor._timings.clear()
    monitor._alerts_today.clear()
    yield conn
    storage.close()


@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def fake_send(chat, text):
        messages.append((chat, text))
        return True

    monkeypatch.setattr(monitor, 'send', fake_send)
    return messages


def at(hour, day=29):
    return datetime(2026, 11, day, hour, 0, tzinfo=monitor.SGT).timestamp()


async def test_a_new_server_error_alerts_the_developer_once_then_again_after_six_hours(db, sent):
    await monitor.run_once(db, at(8))  # the first round only notes where the reports are up to
    for _ in range(2):
        try:
            raise KeyError('pat@example.com 4111111111111111')
        except KeyError as error:
            diagnostics.record_server_error(db, 'POST /v1/documents', error)
    await monitor.run_once(db, at(8) + 60)
    assert len(sent) == 1 and sent[0][0] == CHAT  # only the developer, not every linked chat
    text = sent[0][1]
    assert text.startswith('<b>HowMuch server: new error</b>') and 'KeyError in POST /v1/documents' in text
    assert 'pat@example.com' not in text and '4111111111111111' not in text and 'Seen 1 time.' in text
    try:
        raise KeyError('again')
    except KeyError as error:
        diagnostics.record_server_error(db, 'POST /v1/documents', error)
    await monitor.run_once(db, at(8) + 7 * 3600)
    alerts = [text for _, text in sent if text.startswith('<b>HowMuch server')]  # the morning summary went too
    assert len(alerts) == 2 and 'error again' in alerts[1] and 'Seen 3 times since ' in alerts[1]  # since when it was first recorded


async def test_app_crashes_alert_but_hangs_wait_for_the_summary(db, sent):
    await monitor.run_once(db, at(8))
    diagnostics._record(db, 'app', 'crash', '1.5 (91)', 'iPhone17,3', 'EXC_BAD_ACCESS (SIGSEGV)', 'HowMuch +0x1234\nSwiftUI +0x99')
    diagnostics._record(db, 'app', 'hang', '1.5 (91)', 'iPhone17,3', 'Main thread hung 2.1 s', '')
    await monitor.run_once(db, at(8) + 60)
    assert len(sent) == 1
    assert sent[0][1].startswith('<b>HowMuch app: new crash</b>') and '1.5 (91) on iPhone17,3' in sent[0][1]


async def test_faults_logged_by_background_jobs_are_tracked_but_request_errors_are_not_counted_twice(db, sent):
    await monitor.run_once(db, at(8))
    handler = monitor.ErrorLogHandler()
    logger = logging.getLogger('howmuch_api.push')
    logger.addHandler(handler)
    try:
        try:
            raise ConnectionError('apns down')
        except ConnectionError:
            logger.exception('push round failed for 3f2a9c1e-1b2c-4d5e-8f90-123456789abc')
        noted = RuntimeError('already recorded')
        monitor.mark_noted(noted)
        logger.error('request failed', exc_info=(RuntimeError, noted, None))
    finally:
        logger.removeHandler(handler)
    await monitor.run_once(db, at(8) + 60)
    rows = db.execute("SELECT kind, summary FROM diagnostics WHERE source='server'").fetchall()
    assert [(r['kind'], r['summary']) for r in rows] == [('ConnectionError', 'howmuch_api.push: push round failed for …')]
    assert len(sent) == 1 and 'ConnectionError' in sent[0][1]


async def test_the_morning_summary_goes_once_a_day_after_nine_with_counts_only(db, sent):
    monitor.record_timing('GET /v1/documents', 80, 200, at(8))
    monitor.record_timing('GET /v1/documents', 1500, 200, at(8))
    monitor.record_timing('POST /v1/receipts', 30, 500, at(8))
    diagnostics._record(db, 'app', 'hang', '1.5 (91)', 'iPhone17,3', 'Main thread hung 2.1 s', '')
    await monitor.run_once(db, at(8))
    assert sent == []  # not before 9am
    await monitor.run_once(db, at(9))
    await monitor.run_once(db, at(10))
    assert len(sent) == 1
    text = sent[0][1]
    assert text.startswith('<b>HowMuch: the last day</b>')
    assert 'Accounts: 2 (2 new today, 2 this week)' in text and 'Synced: 1 today' in text
    assert 'Telegram 2 · friends – · notifications 0' in text  # a table that doesn't exist yet shows as –
    assert 'Requests: 3, 1 failed, 1 slower than 1 s' in text and 'Slowest: GET /v1/documents at 1500 ms' in text
    assert 'Server errors: none' in text and 'App reports: 1' in text and 'Main thread hung' in text
    for private in ('pat@example.com', 'dev@example.com', 'Pat Tan', ME, OTHER):
        assert private not in text
    await monitor.run_once(db, at(9, day=30))
    assert len(sent) == 2


async def test_alerts_stop_at_twenty_a_day(db, sent, monkeypatch):
    await monitor.run_once(db, at(8))
    for n in range(25):
        diagnostics._record(db, 'server', f'Error{chr(65 + n)}', '', '', f'GET /v1/route{chr(65 + n)}', '')
    await monitor.run_once(db, at(8) + 60)
    assert len(sent) == monitor.MAX_ALERTS_PER_DAY


async def test_without_a_token_nothing_is_sent(db, monkeypatch, caplog):
    monkeypatch.delenv('HOWMUCH_ALERT_TELEGRAM_TOKEN')
    calls = []

    async def fake_send(chat, text):
        calls.append(chat)
        return True

    monkeypatch.setattr(monitor, 'send', fake_send)
    assert await monitor.tell_developers(db, '<b>hi</b>') == 0 and calls == []
    assert 'not set' in caplog.text


def test_scrub_removes_emails_ids_tokens_and_long_numbers():
    text = monitor.scrub('pat@example.com 3f2a9c1e-1b2c-4d5e-8f90-123456789abc hms_yzdLypwmBWRW_qnlO0cXmtQr8dYw1 card 4111111111111111 at 12:30')
    assert text == '<email> … … card # at 12:30'


def test_requests_are_timed_by_route_template(tmp_path, monkeypatch):
    monkeypatch.setenv('HOWMUCH_DB', str(tmp_path / 't.sqlite3'))
    monitor._timings.clear()
    with TestClient(main.app) as client:
        client.get('/calendar/secret-token.ics')
        client.get('/robots.txt')
        db = main.app.state.storage._conn
        monitor.flush_timings(db)
        routes = {row['route'] for row in db.execute('SELECT route FROM request_stats')}
    assert 'GET /robots.txt' in routes and not any('secret-token' in route for route in routes)
