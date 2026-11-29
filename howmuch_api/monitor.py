"""Error alerts and a morning summary for the developers, sent by HowMuch Support (@howmuchsupportbot) on Telegram.

Works like SmartSpend's monitor:
- A new kind of problem (an unhandled server error, a fault logged by a background job, or a crash report from the
  app) messages the developers straight away. The same kind again alerts at most every six hours, and never more
  than 20 alerts a day in all. Hangs and CPU or disk reports wait for the summary.
- Every morning at about 9am Singapore time: accounts, sync, requests, the slowest route and what went wrong.

Only counts, routes and error types are sent: never anyone's name, email, shifts or pay. Messages are scrubbed of
email addresses, long numbers and IDs before they are kept.

Bot: HOWMUCH_ALERT_TELEGRAM_TOKEN (a bot of its own, so alerts don't mix with the HowMuch bot's messages). The same
bot is HowMuch's support bot for users (support_bot.py).
Who gets them: accounts in HOWMUCH_DEVELOPERS whose Telegram is linked to HowMuch. A private chat's id is the
person's own Telegram id, the same with every bot, so pressing Start on the alerts bot is all it needs.
Without the token nothing is sent. Check by hand:

    fly ssh console -a howmuch-ios -C "python -m howmuch_api.monitor"          # print the summary
    fly ssh console -a howmuch-ios -C "python -m howmuch_api.monitor --send"   # send it now
"""
from __future__ import annotations

import asyncio
import collections
import html
import logging
import os
import re
import sqlite3
import sys
import time
import traceback
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from . import diagnostics
from .auth import developer

log = logging.getLogger('howmuch.monitor')
SGT = ZoneInfo('Asia/Singapore')
SUMMARY_HOUR = 9
INTERVAL = 30
SLOW_MS = 1000.0
REALERT_SECONDS = 6 * 3600
MAX_ALERTS_PER_DAY = 20
KEEP_DAYS = 90
# App reports that alert at once. Hangs, CPU and disk reports are common and mostly harmless: they go in the summary.
APP_ALERT_KINDS = {'crash'}

SCHEMA = """
CREATE TABLE IF NOT EXISTS request_stats (
 day TEXT NOT NULL, route TEXT NOT NULL, requests INTEGER NOT NULL, errors INTEGER NOT NULL,
 slow INTEGER NOT NULL, total_ms REAL NOT NULL, max_ms REAL NOT NULL, PRIMARY KEY(day, route)
);
CREATE TABLE IF NOT EXISTS alert_state (
 fingerprint TEXT PRIMARY KEY, first_seen INTEGER NOT NULL, count INTEGER NOT NULL, alerted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS monitor_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Filled by the log handler and the request middleware; written to the database by the monitor loop.
_logged: collections.deque = collections.deque(maxlen=500)
_timings: dict = {}
_alerts_today: dict = {}


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def token() -> str:
    return os.environ.get('HOWMUCH_ALERT_TELEGRAM_TOKEN', '')


# MARK: - Scrubbing

_EMAIL = re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+')
_ID = re.compile(r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b|[A-Za-z0-9_-]{24,}')
_NUMBER = re.compile(r'\d{5,}')


def scrub(text: str, size: int = 300) -> str:
    """No email addresses, account IDs, tokens or long numbers in anything kept or sent."""
    return _NUMBER.sub('#', _ID.sub('…', _EMAIL.sub('<email>', str(text or ''))))[:size]


# MARK: - Faults logged outside a request

class ErrorLogHandler(logging.Handler):
    """Every ERROR the service logs (a background job failing, say) becomes a tracked server problem. Request
    errors are already recorded by the middleware, which marks the exception so it isn't counted twice."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name.startswith('howmuch.monitor'):
                return
            error = record.exc_info[1] if record.exc_info else None
            if error is not None and getattr(error, '_howmuch_noted', False):
                return
            kind = type(error).__name__ if error is not None else 'Logged error'
            detail = ''.join(traceback.format_exception(*record.exc_info)[-8:]) if error is not None else ''
            _logged.append((kind, scrub(f'{record.name}: {record.getMessage()}'), scrub(detail, 4000)))
        except Exception:
            pass


def mark_noted(error: BaseException) -> None:
    try:
        error._howmuch_noted = True
    except Exception:
        pass


# MARK: - Request timings

def record_timing(route: str, ms: float, status: int, now: float | None = None) -> None:
    day = datetime.fromtimestamp(now or time.time(), SGT).strftime('%Y-%m-%d')
    entry = _timings.setdefault((day, route), [0, 0, 0, 0.0, 0.0])
    entry[0] += 1
    entry[1] += 1 if status >= 500 else 0
    entry[2] += 1 if ms >= SLOW_MS else 0
    entry[3] += ms
    entry[4] = max(entry[4], ms)


def flush_timings(db: sqlite3.Connection) -> None:
    if not _timings:
        return
    batch = list(_timings.items())
    _timings.clear()
    with db:
        db.executemany(
            'INSERT INTO request_stats VALUES(?,?,?,?,?,?,?) ON CONFLICT(day, route) DO UPDATE SET '
            'requests=requests+excluded.requests, errors=errors+excluded.errors, slow=slow+excluded.slow, '
            'total_ms=total_ms+excluded.total_ms, max_ms=MAX(max_ms, excluded.max_ms)',
            [(day, route, *values) for (day, route), values in batch])


# MARK: - Alerts

def _state(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute('SELECT value FROM monitor_state WHERE key=?', (key,)).fetchone()
    return row[0] if row else None


def _set_state(db: sqlite3.Connection, key: str, value) -> None:
    db.execute('INSERT INTO monitor_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))


def fingerprint(source: str, kind: str, summary: str) -> str:
    """Same place, same kind: one entry, counted. Numbers and IDs that vary between repeats are left out."""
    return f'{source}|{kind}|' + re.sub(r'[#…\d]+', '', summary)[:120]


def alertable(row) -> bool:
    return row['source'] == 'server' or row['kind'] in APP_ALERT_KINDS


def note_problem(db: sqlite3.Connection, row, now: float) -> str | None:
    """Counts one new problem; returns the message to send when the developers should hear about it now."""
    key = fingerprint(row['source'], row['kind'], row['summary'])
    with db:
        db.execute('INSERT INTO alert_state(fingerprint, first_seen, count) VALUES(?,?,1) '
                   'ON CONFLICT(fingerprint) DO UPDATE SET count=count+1', (key, int(row['created'])))
    state = db.execute('SELECT * FROM alert_state WHERE fingerprint=?', (key,)).fetchone()
    if now - state['alerted'] < REALERT_SECONDS:
        return None
    day = datetime.fromtimestamp(now, SGT).strftime('%Y-%m-%d')
    if day not in _alerts_today:
        _alerts_today.clear()
    if _alerts_today.get(day, 0) >= MAX_ALERTS_PER_DAY:
        return None
    _alerts_today[day] = _alerts_today.get(day, 0) + 1
    with db:
        db.execute('UPDATE alert_state SET alerted=? WHERE fingerprint=?', (int(now), key))
    return alert_text(row, state['count'], state['first_seen'])


def alert_text(row, count: int, first_seen: int) -> str:
    first = count == 1
    where = 'app' if row['source'] == 'app' else 'server'
    what = row['kind'] if where == 'app' else 'error'
    lines = [f"<b>HowMuch {where}: {'new ' + what if first else what + ' again'}</b>"]
    if where == 'app':
        lines.append(html.escape(row['summary'][:200]))
        lines.append(html.escape(' on '.join(part for part in (row['version'], row['device']) if part)))
    else:
        lines.append(f"{html.escape(row['kind'])} in {html.escape(row['summary'][:200])}")
    last = [line.strip() for line in (row['detail'] or '').strip().splitlines() if line.strip()]
    if last:
        tail = last[-1] if where == 'server' else ' · '.join(last[:3])
        lines.append(f'<code>{html.escape(scrub(tail, 200))}</code>')
    since = '' if first else ' since ' + datetime.fromtimestamp(first_seen, SGT).strftime('%-d %b %H:%M')
    lines.append(f"Seen {count} time{'s' if count != 1 else ''}{since}.")
    return '\n'.join(line for line in lines if line)


# MARK: - Summary

def _count(db: sqlite3.Connection, sql: str, *args):
    try:
        return db.execute(sql, args).fetchone()[0]
    except sqlite3.Error:
        return None


def _shown(value) -> str:
    return '–' if value is None else f'{value:,}'


def stats(db: sqlite3.Connection, now: float | None = None) -> dict:
    """Counts only: how many accounts, how many active, how the service performed, what went wrong."""
    now = now or time.time()
    ago = lambda days: int(now - days * 86400)
    today = datetime.fromtimestamp(now, SGT)
    days = [(today - timedelta(days=n)).strftime('%Y-%m-%d') for n in (0, 1)]
    routes = [dict(r) for r in db.execute(
        'SELECT route, SUM(requests) requests, SUM(errors) errors, SUM(slow) slow, SUM(total_ms)/SUM(requests) avg_ms, '
        'MAX(max_ms) max_ms FROM request_stats WHERE day IN (?,?) GROUP BY route ORDER BY requests DESC', days)]
    problems = [dict(r) for r in db.execute(
        'SELECT source, kind, summary, COUNT(*) count FROM diagnostics WHERE created>=? '
        'GROUP BY source, kind, summary ORDER BY count DESC', (ago(1),))]
    return {
        'accounts': {
            'total': _count(db, 'SELECT COUNT(*) FROM accounts'),
            'new_1d': _count(db, 'SELECT COUNT(*) FROM accounts WHERE created>=?', ago(1)),
            'new_7d': _count(db, 'SELECT COUNT(*) FROM accounts WHERE created>=?', ago(7)),
            'synced_1d': _count(db, 'SELECT COUNT(*) FROM documents WHERE updated>=?', ago(1)),
            'synced_7d': _count(db, 'SELECT COUNT(*) FROM documents WHERE updated>=?', ago(7)),
            'synced_30d': _count(db, 'SELECT COUNT(*) FROM documents WHERE updated>=?', ago(30)),
            'telegram': _count(db, 'SELECT COUNT(*) FROM telegram_links'),
            'friends': _count(db, 'SELECT COUNT(DISTINCT account_id) FROM friendships'),
            'notifications': _count(db, 'SELECT COUNT(DISTINCT account_id) FROM push_devices'),
        },
        'requests': {
            'total': sum(r['requests'] for r in routes),
            'errors': sum(r['errors'] for r in routes),
            'slow': sum(r['slow'] for r in routes),
            'slowest': sorted(routes, key=lambda r: r['max_ms'] or 0, reverse=True)[:1],
        },
        'server': [p for p in problems if p['source'] == 'server'],
        'app': [p for p in problems if p['source'] == 'app'],
    }


def summary_text(s: dict) -> str:
    a, r = s['accounts'], s['requests']
    lines = ['<b>HowMuch: the last day</b>',
             f"Accounts: {_shown(a['total'])} ({_shown(a['new_1d'])} new today, {_shown(a['new_7d'])} this week)",
             f"Synced: {_shown(a['synced_1d'])} today, {_shown(a['synced_7d'])} this week, {_shown(a['synced_30d'])} this month",
             f"Telegram {_shown(a['telegram'])} · friends {_shown(a['friends'])} · notifications {_shown(a['notifications'])}",
             f"Requests: {r['total']:,}, {r['errors']} failed, {r['slow']} slower than {int(SLOW_MS / 1000)} s"]
    if r['slowest']:
        worst = r['slowest'][0]
        lines.append(f"Slowest: {html.escape(worst['route'])} at {int(worst['max_ms'])} ms (usually {int(worst['avg_ms'] or 0)} ms)")
    for label, rows in (('Server errors', s['server']), ('App reports', s['app'])):
        if not rows:
            lines.append(f'{label}: none')
            continue
        lines.append(f"{label}: {sum(p['count'] for p in rows)}")
        for p in rows[:3]:
            lines.append(f"· {html.escape(p['kind'])}: {html.escape(p['summary'][:80])} ({p['count']}×)")
    return '\n'.join(lines)


def plain(text: str) -> str:
    return html.unescape(re.sub(r'<[^>]+>', '', text))


# MARK: - Sending

def developer_chats(db: sqlite3.Connection) -> list[int]:
    try:
        rows = db.execute('SELECT a.*, t.telegram_user_id FROM accounts a JOIN telegram_links t ON t.account_id=a.account_id').fetchall()
    except sqlite3.Error:
        return []
    return [row['telegram_user_id'] for row in rows if developer(row)]


async def call(method: str, **params):
    """One Bot API call with the alerts bot. Returns Telegram's result, or None if it failed."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(f'https://api.telegram.org/bot{token()}/{method}', json=params)
    except httpx.HTTPError as error:
        log.warning('monitor: Telegram unreachable for %s (%s)', method, type(error).__name__)  # never the URL: it holds the token
        return None
    if response.status_code != 200:
        log.warning('monitor: Telegram answered %s to %s', response.status_code, method)
        return None
    result = response.json().get('result')
    return True if result is None else result


async def send(chat: int, text: str) -> bool:
    return await call('sendMessage', chat_id=chat, text=text, parse_mode='HTML', disable_web_page_preview=True) is not None


async def tell_developers(db: sqlite3.Connection, text: str) -> int:
    if not token():
        log.warning('monitor: HOWMUCH_ALERT_TELEGRAM_TOKEN is not set, so this was not sent: %s', plain(text)[:200])
        return 0
    chats = developer_chats(db)
    if not chats:
        log.warning('monitor: no developer has linked Telegram, so this was not sent: %s', plain(text)[:200])
    return sum([await send(chat, text) for chat in chats])


# MARK: - The loop

def summary_due(db: sqlite3.Connection, now: float) -> bool:
    local = datetime.fromtimestamp(now, SGT)
    return local.hour >= SUMMARY_HOUR and _state(db, 'summary_day') != local.strftime('%Y-%m-%d')


async def run_once(db: sqlite3.Connection, now: float | None = None) -> None:
    now = now or time.time()
    version = os.environ.get('FLY_IMAGE_REF', '')[-40:]
    while _logged:
        kind, summary, detail = _logged.popleft()
        diagnostics._record(db, 'server', kind, version, '', summary, detail)
    flush_timings(db)
    seen = _state(db, 'diagnostics_seen')
    if seen is None:  # first run: start from now, don't alert on what was already there
        with db:
            _set_state(db, 'diagnostics_seen', _count(db, 'SELECT COALESCE(MAX(id), 0) FROM diagnostics'))
    else:
        rows = db.execute('SELECT * FROM diagnostics WHERE id>? ORDER BY id', (int(seen),)).fetchall()
        for row in rows:
            message = note_problem(db, row, now) if alertable(row) else None
            if message:
                await tell_developers(db, message)
        if rows:
            with db:
                _set_state(db, 'diagnostics_seen', rows[-1]['id'])
    if summary_due(db, now):
        with db:
            _set_state(db, 'summary_day', datetime.fromtimestamp(now, SGT).strftime('%Y-%m-%d'))
            cutoff = (datetime.fromtimestamp(now, SGT) - timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%d')
            db.execute('DELETE FROM request_stats WHERE day<?', (cutoff,))
            db.execute('DELETE FROM alert_state WHERE first_seen<? AND alerted<?', (int(now - KEEP_DAYS * 86400),) * 2)
        await tell_developers(db, summary_text(stats(db, now)))


async def worker(storage) -> None:
    db = storage._conn
    ensure_schema(db)
    while True:
        try:
            await run_once(db)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # a warning, not an error: the monitor mustn't alert about itself in a loop
            log.warning('monitor: round failed (%s)', type(error).__name__)
        await asyncio.sleep(INTERVAL)


if __name__ == '__main__':
    connection = sqlite3.connect(os.environ.get('HOWMUCH_DB', '/data/howmuch-ios.sqlite3'))
    connection.row_factory = sqlite3.Row
    diagnostics.ensure_schema(connection)
    ensure_schema(connection)
    text = summary_text(stats(connection))
    print(plain(text))
    if '--send' in sys.argv[1:]:
        print(f'Sent to {asyncio.run(tell_developers(connection, text))} chat(s).')
