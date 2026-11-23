#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-Pending
"""hermes-usage: token use of the sandbox Hermes agent, per session, with a what-if column for
what the same token counts would cost on the Claude Opus API.

  hermes_usage.py [--days N | --today | --session NAME] [--exact] [--json] [--no-today-line]
                  [--price-input P] [--price-output P] [--price-cache-read P] [--price-cache-write P]

  (no filter)       every session, sorted by Opus cost, with a TOTAL row
  --days N          sessions with activity in the last N days (by last_seen); whole-session totals
  --today           sessions with activity since local midnight; whole-session totals
  --session NAME    one session (its id, display name, or a unique id prefix) with a per-day
                    breakdown in local time
  --exact           exact numbers instead of 23.4M / 826k
  --json            machine-readable output
  --no-today-line   do not ask Hermes's API server for today's running totals

Reads Hermes's ~/.hermes/state.db in the sandbox over SSH, read-only (SQLite mode=ro and
PRAGMA query_only). Nothing in the sandbox is written or restarted.

Configuration (environment first, then $AGENT_MAILBOX_CONFIG, default
~/.config/agent-mailbox/config.json, the same file agent_mailbox.py reads):
  AGENT_MAILBOX_SSH_TARGET     ssh_target       user@host of the sandbox (required unless local_db)
  AGENT_MAILBOX_SSH_OPTIONS    ssh_options      extra ssh options, space-separated (default none)
  AGENT_MAILBOX_REMOTE_PYTHON  remote_python    python there (python3)
  HERMES_USAGE_STATE_DB        hermes_state_db  Hermes's database there (~/.hermes/state.db)
  HERMES_USAGE_LOCAL_DB        local_db         read this database on this machine instead of over
                                                SSH (tests, or a copy)
  HERMES_USAGE_API_FILE        hermes_api_file  JSON file on this machine with the API server's
                                                "url" and bearer "api_key", for the today line
                                                (~/.config/c75/sandbox.json); the key is only sent
                                                to that url, never printed
  HERMES_USAGE_PRICE_INPUT, HERMES_USAGE_PRICE_OUTPUT, HERMES_USAGE_PRICE_CACHE_READ,
  HERMES_USAGE_PRICE_CACHE_WRITE     Opus prices in USD per million tokens (the flags win)
Standard library only; Python 3.9 or later.
"""
import argparse, json, os, shlex, subprocess, sys, textwrap, time, urllib.request
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_mailbox as mbx  # noqa: E402  (shared SSH settings and config file)

# --- Claude Opus API prices -----------------------------------------------------------------------
# Claude Opus 5.5 (model id claude-opus-5-5), USD per million tokens, standard (non-batch, global)
# rates. Source: Anthropic's pricing page https://platform.claude.com/docs/en/about-claude/pricing
# ("Model pricing" table), checked 2026-11-23; the claude-api skill's model table (cached
# 2026-11-03) gives the same input, output and cache-read prices. Opus 5.5 bills its whole 1M
# context at these rates (no long-context surcharge).
OPUS_MODEL = 'Claude Opus 5.5 (claude-opus-5-5)'
OPUS_PRICES = {
    'input': Decimal('4.00'),        # base input tokens
    'output': Decimal('20.00'),      # output tokens
    'cache_read': Decimal('0.20'),   # cache hits and refreshes (0.05x input)
    'cache_write': Decimal('5.00'),  # 5-minute cache writes (1.25x input)
}
PRICE_SOURCE = 'https://platform.claude.com/docs/en/about-claude/pricing'
PRICE_CHECKED = '2026-11-23'
PRICE_ENV = {k: 'HERMES_USAGE_PRICE_' + k.upper() for k in OPUS_PRICES}

# --- Reasoning tokens -----------------------------------------------------------------------------
# Hermes already counts reasoning tokens inside output_tokens, so they are not billed a second time.
# In hermes-agent 0.21.5 (commit ad12263a5e), agent/usage_pricing.py normalize_usage() reads the
# Chat Completions shape (used for the custom OpenAI-compatible DeepSeek route): output_tokens comes
# from usage.completion_tokens (line 599) and reasoning_tokens from
# usage.completion_tokens_details.reasoning_tokens (lines 633-638), a breakdown of
# completion_tokens in OpenAI-style usage. Hermes's own estimate_usage_cost() (lines 699-704)
# prices output_tokens only and never reasoning_tokens, and agent/insights.py (lines 333-335)
# leaves reasoning out of total_tokens. In the database, reasoning_tokens <= output_tokens on
# every row.
REASONING_IN_OUTPUT = True
REASONING_NOTE = ('Reasoning: already inside output_tokens, so not billed again. Seen in hermes-agent '
                  '0.21.5 agent/usage_pricing.py: normalize_usage() takes output from completion_tokens '
                  '(line 599) and reasoning from completion_tokens_details.reasoning_tokens (lines 636-637); '
                  'estimate_usage_cost() prices output_tokens only (line 700).')
REASONING_SEPARATE_NOTE = ('Reasoning: NOT inside output_tokens, so billed at the output price as well.')
ESTIMATE_NOTE = ('Estimate only: Opus uses a different tokenizer and would make different calls, so '
                 'the real cost of the same work would differ.')

SETTINGS = {  # key: (environment variable, default)
    'hermes_state_db': ('HERMES_USAGE_STATE_DB', '~/.hermes/state.db'),
    'local_db': ('HERMES_USAGE_LOCAL_DB', None),
    'hermes_api_file': ('HERMES_USAGE_API_FILE', '~/.config/c75/sandbox.json'),
}
COUNTERS = ('api_call_count', 'input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens',
            'reasoning_tokens')
BUCKET = 900  # assistant messages are counted per 15 minutes: fine enough for any time zone's midnight

# Runs in the sandbox (python3 -I - DB [buckets]); prints one JSON object. Read-only.
REMOTE_QUERY = r'''
import json, os, sqlite3, sys, time
from urllib.parse import quote
db = os.path.expanduser(sys.argv[1])
con = sqlite3.connect('file:%s?mode=ro' % quote(db), uri=True)
con.execute('PRAGMA query_only = 1')
cols = ('session_id', 'model', 'task', 'api_call_count', 'input_tokens', 'output_tokens',
        'cache_read_tokens', 'cache_write_tokens', 'reasoning_tokens', 'first_seen', 'last_seen')
out = {'schema': 1, 'now': time.time(),
       'usage': [dict(zip(cols, r)) for r in con.execute('SELECT %s FROM session_model_usage' % ', '.join(cols))],
       'sessions': {r[0]: {'display_name': r[1], 'title': r[2], 'started_at': r[3], 'ended_at': r[4]}
                    for r in con.execute('SELECT id, display_name, title, started_at, ended_at FROM sessions')}}
if sys.argv[2:] == ['buckets']:
    out['buckets'] = [list(r) for r in con.execute(
        "SELECT session_id, CAST(timestamp / %d AS INTEGER), COUNT(*) FROM messages "
        "WHERE role = 'assistant' AND timestamp IS NOT NULL GROUP BY 1, 2" % BUCKET)]
con.close()
print(json.dumps(out))
'''.replace('BUCKET', str(BUCKET))


class UsageError(Exception):
    pass


# --- settings -------------------------------------------------------------------------------------

def load_settings(environ=None):
    environ = os.environ if environ is None else environ
    try:
        cfg = mbx.load_config(environ)
    except mbx.MailboxError as e:
        raise UsageError(str(e))
    path = environ.get('AGENT_MAILBOX_CONFIG') or os.path.expanduser('~/.config/agent-mailbox/config.json')
    try:
        with open(path, encoding='utf-8') as f:
            filed = json.load(f)
    except (OSError, ValueError):
        filed = {}
    if not isinstance(filed, dict):
        filed = {}
    s = {k: cfg.get(k) for k in ('ssh_target', 'ssh_options', 'remote_python')}
    for key, (var, default) in SETTINGS.items():
        s[key] = environ.get(var) or filed.get(key) or default
    for key in ('local_db', 'hermes_api_file'):
        if s[key]:
            s[key] = os.path.expanduser(s[key])
    return s


def load_prices(flags=None, environ=None):
    """Opus prices (Decimal USD per million): built-in, then environment, then flags."""
    environ = os.environ if environ is None else environ
    prices, overridden = dict(OPUS_PRICES), []
    for k, var in PRICE_ENV.items():
        v = (flags or {}).get(k)
        if v is None and environ.get(var):
            v = environ[var]
        if v is not None:
            try:
                d = Decimal(str(v))
            except ArithmeticError:
                raise UsageError('bad price for %s: %r' % (k, v))
            if not d.is_finite() or d < 0:
                raise UsageError('bad price for %s: %r' % (k, v))
            if d != prices[k]:
                overridden.append(k)
            prices[k] = d
    return prices, overridden


# --- fetching and parsing -------------------------------------------------------------------------

def query_command(settings, buckets=False):
    """(argv, where) that run REMOTE_QUERY, which is fed on stdin."""
    extra = ['buckets'] if buckets else []
    if settings.get('local_db'):
        return [sys.executable, '-I', '-', settings['local_db']] + extra, 'local'
    if not settings.get('ssh_target'):
        raise UsageError('no sandbox configured: set AGENT_MAILBOX_SSH_TARGET (user@host) or ssh_target in '
                         '~/.config/agent-mailbox/config.json')
    remote = [settings.get('remote_python') or 'python3', '-I', '-'] + \
        [shlex.quote(a) for a in [settings['hermes_state_db']] + extra]
    return ['ssh', '-o', 'BatchMode=yes'] + shlex.split(settings.get('ssh_options') or '') + \
        [settings['ssh_target']] + remote, settings['ssh_target']


def fetch(settings, buckets=False, timeout=60):
    cmd, where = query_command(settings, buckets)
    try:
        p = subprocess.run(cmd, input=REMOTE_QUERY, capture_output=True, encoding='utf-8', errors='replace',
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        raise UsageError('reading the Hermes database on %s timed out after %d s' % (where, timeout))
    if p.returncode != 0:
        raise UsageError('reading the Hermes database on %s failed (%d): %s'
                         % (where, p.returncode, p.stderr.strip()[-800:]))
    return parse_result(p.stdout)


def _int(v):
    return int(v or 0)


def parse_result(text):
    """The remote query's JSON -> {'now', 'usage': [row], 'sessions': {id: info}, 'buckets': [...]}."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise UsageError('unexpected output from the database query: %s' % e)
    if not isinstance(data, dict) or data.get('schema') != 1 or not isinstance(data.get('usage'), list):
        raise UsageError('unexpected output from the database query')
    rows = []
    for r in data['usage']:
        row = {'session_id': str(r.get('session_id') or '?'), 'model': r.get('model') or '',
               'task': r.get('task') or '', 'first_seen': float(r.get('first_seen') or 0),
               'last_seen': float(r.get('last_seen') or r.get('first_seen') or 0)}
        for k in COUNTERS:
            row[k] = _int(r.get(k))
        rows.append(row)
    buckets = [(str(s), int(b), int(n)) for s, b, n in data.get('buckets') or []]
    return {'now': float(data.get('now') or time.time()), 'usage': rows,
            'sessions': data.get('sessions') or {}, 'buckets': buckets}


def aggregate(rows, key='session_id'):
    """Sum the counters of usage rows by `key`; keeps first_seen / last_seen extremes."""
    out = {}
    for r in rows:
        k = r[key]
        a = out.get(k)
        if a is None:
            a = out[k] = dict({c: 0 for c in COUNTERS}, name=k, first_seen=r['first_seen'],
                              last_seen=r['last_seen'])
        for c in COUNTERS:
            a[c] += r[c]
        a['first_seen'] = min(a['first_seen'], r['first_seen'])
        a['last_seen'] = max(a['last_seen'], r['last_seen'])
    return out


def total(items, name='TOTAL'):
    t = dict({c: 0 for c in COUNTERS}, name=name)
    for a in items:
        for c in COUNTERS:
            t[c] += a[c]
    return t


# --- cost -----------------------------------------------------------------------------------------

def opus_cost(u, prices, reasoning_in_output=REASONING_IN_OUTPUT):
    """What-if Opus cost in USD (Decimal) of one usage bucket. Fresh input at the input price, cache
    reads and writes at theirs, output at the output price; reasoning is billed at the output price
    only when it is NOT already part of output_tokens."""
    million = Decimal(1000000)
    cost = (Decimal(u['input_tokens']) * prices['input'] + Decimal(u['cache_read_tokens']) * prices['cache_read'] +
            Decimal(u['cache_write_tokens']) * prices['cache_write'] + Decimal(u['output_tokens']) * prices['output'])
    if not reasoning_in_output:
        cost += Decimal(u['reasoning_tokens']) * prices['output']
    return cost / million


# --- per-day split for one session ----------------------------------------------------------------

def local_day(ts):
    return datetime.fromtimestamp(ts).date()


def split_by_day(rows, buckets, session_id):
    """Per local day usage of one session. A usage row whose first_seen and last_seen fall on the
    same day goes to that day exactly. A row spanning days is split in proportion to the session's
    assistant messages per day between first_seen and last_seen (all to the last day if there are
    none); such days are marked approximate. Returns [(day, usage, approximate)] in day order."""
    days = {}
    approx = set()
    mine = [(b * BUCKET, n) for s, b, n in buckets if s == session_id]

    def add(day, row, share=None):
        d = days.setdefault(day, {c: 0 for c in COUNTERS})
        for c in COUNTERS:
            d[c] += row[c] if share is None else share[c]

    for r in rows:
        if r['session_id'] != session_id:
            continue
        d1, d2 = local_day(r['first_seen']), local_day(r['last_seen'])
        if d1 == d2:
            add(d1, r)
            continue
        lo = r['first_seen'] - BUCKET  # a bucket starts up to 15 minutes before its first message
        weights = {}
        for start, n in mine:
            if lo <= start <= r['last_seen']:
                day = local_day(start)
                if d1 <= day <= d2:
                    weights[day] = weights.get(day, 0) + n
        if not weights:
            weights = {d2: 1}
        approx.update(weights)
        whole = sum(weights.values())
        order = sorted(weights)
        for c in COUNTERS:  # largest remainder, so the days add up to the row exactly
            exact = [(r[c] * weights[d], d) for d in order]
            base = {d: e // whole for e, d in exact}
            left = r[c] - sum(base.values())
            for _, d in sorted(((e % whole, d) for e, d in exact), key=lambda x: (-x[0], x[1]))[:left]:
                base[d] += 1
            for d in order:
                days.setdefault(d, {k: 0 for k in COUNTERS})[c] += base[d]
    return [(d, dict(days[d], name=d.isoformat()), d in approx) for d in sorted(days)]


def find_session(name, usage_by_session, sessions):
    if name in usage_by_session:
        return name
    named = [s for s in usage_by_session if (sessions.get(s) or {}).get('display_name') == name]
    if len(named) == 1:
        return named[0]
    pref = sorted(s for s in usage_by_session if s.startswith(name))
    if len(pref) == 1:
        return pref[0]
    if pref:
        raise UsageError('%r matches several sessions: %s' % (name, ', '.join(pref)))
    raise UsageError('no session %r; sessions with usage: %s' % (name, ', '.join(sorted(usage_by_session)) or 'none'))


# --- today's running totals from the API server ---------------------------------------------------

def today_metrics(settings, timeout=5):
    """metrics_today from GET /health/detailed, or None if not configured or not reachable."""
    path = settings.get('hermes_api_file')
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as f:
            api = json.load(f)
        url, key = api.get('url'), api.get('api_key')
        if not url:
            return None
        req = urllib.request.Request(url.rstrip('/') + '/health/detailed', headers={'Accept': 'application/json'})
        if key:
            req.add_header('Authorization', 'Bearer ' + key)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.load(r)
        m = body.get('metrics_today') or (body.get('api_server') or {}).get('metrics_today')
        return m if isinstance(m, dict) else None
    except Exception:  # quietly skipped: the line is optional
        return None


# --- formatting -----------------------------------------------------------------------------------

def human(n):
    """23.4M, 826k, 1.5k, 999 (three significant digits)."""
    n = int(n)
    if abs(n) < 1000:
        return str(n)
    for div, suffix in ((10 ** 3, 'k'), (10 ** 6, 'M'), (10 ** 9, 'B'), (10 ** 12, 'T')):
        s = '%.3g' % (n / div)
        if 'e' not in s and abs(float(s)) < 1000:
            return s + suffix
    return '{:,}'.format(n)


def money(x, exact=False):
    x = Decimal(x)
    if exact:
        return '$' + '{:,}'.format(x.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP))
    if 0 < x < Decimal('0.005'):
        return '<$0.01'
    return '$' + '{:,}'.format(x.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def count(n, exact=False):
    return '{:,}'.format(int(n)) if exact else human(n)


HEADERS = ('CALLS', 'FRESH IN', 'CACHE RD', 'CACHE WR', 'OUTPUT', 'REASONING', 'OPUS $')
FIELDS = ('api_call_count', 'input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens',
          'reasoning_tokens')


def table(first, items, tot, prices, exact=False, marks=None):
    """Text table: one row per item (dicts with name + counters), then TOTAL."""
    marks = marks or {}
    body = []
    for a in items + [tot]:
        body.append([a['name'] + marks.get(a['name'], '')] +
                    [count(a[f], exact) for f in FIELDS] + [money(opus_cost(a, prices), exact)])
    head = [first] + list(HEADERS)
    widths = [max(len(r[i]) for r in body + [head]) for i in range(len(head))]

    def line(r):
        return '  '.join([r[0].ljust(widths[0])] + [c.rjust(w) for c, w in zip(r[1:], widths[1:])]).rstrip()
    rule = '-' * len(line(head))
    return '\n'.join([line(head), rule] + [line(r) for r in body[:-1]] + [rule, line(body[-1])])


def footer(prices, overridden):
    p = prices
    ov = ' (overridden: %s)' % ', '.join(overridden) if overridden else ''
    return '\n'.join([
        'OPUS $ = what-if cost at %s API prices per million tokens%s:' % (OPUS_MODEL, ov),
        '  input $%s, output $%s, cache read $%s, cache write (5 min) $%s' % (
            p['input'], p['output'], p['cache_read'], p['cache_write']),
        '  source: %s, checked %s' % (PRICE_SOURCE, PRICE_CHECKED),
        'Mapping: fresh input at the input price, cache read and cache write at theirs, output at the output price.',
        textwrap.fill(REASONING_NOTE if REASONING_IN_OUTPUT else REASONING_SEPARATE_NOTE, 100,
                      subsequent_indent='  '),
        textwrap.fill(ESTIMATE_NOTE, 100, subsequent_indent='  ')])


def today_line(m):
    if not m:
        return None
    p95 = m.get('latency_p95_ms')
    return ('Hermes today (%s, API server /health/detailed): %s requests, %s messages, %s tokens, p95 latency %s'
            % (m.get('day', '?'), m.get('requests', '?'), m.get('messages', '?'), m.get('tokens', '?'),
               '%s ms' % p95 if p95 is not None else 'n/a'))


def stamp(ts):
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M') if ts else '?'


def as_json(a, prices):
    d = {'name': a['name'], 'calls': a['api_call_count'], 'fresh_input': a['input_tokens'],
         'cache_read': a['cache_read_tokens'], 'cache_write': a['cache_write_tokens'], 'output': a['output_tokens'],
         'reasoning': a['reasoning_tokens'], 'opus_cost_usd': float(opus_cost(a, prices).quantize(Decimal('0.000001')))}
    for k in ('first_seen', 'last_seen'):
        if k in a:
            d[k] = a[k]
    return d


# --- command line ---------------------------------------------------------------------------------

def build_parser():
    ap = argparse.ArgumentParser(prog='hermes-usage', description=(
        'Token use of the sandbox Hermes agent per session, with a what-if Claude Opus API cost column.'),
        epilog='Settings: see the top of hermes_usage.py or the README (environment or '
               '~/.config/agent-mailbox/config.json).')
    g = ap.add_mutually_exclusive_group()
    g.add_argument('--days', type=float, metavar='N', help='sessions with activity in the last N days')
    g.add_argument('--today', action='store_true', help='sessions with activity since local midnight')
    g.add_argument('--session', metavar='NAME', help='one session, with a per-day breakdown')
    ap.add_argument('--exact', action='store_true', help='exact numbers instead of 23.4M / 826k')
    ap.add_argument('--json', action='store_true', help='machine-readable output')
    ap.add_argument('--no-today-line', action='store_true', help="skip the API server's running totals")
    for k in OPUS_PRICES:
        ap.add_argument('--price-' + k.replace('_', '-'), dest='price_' + k, metavar='USD',
                        help='Opus %s price per million tokens (default %s, or $%s)' % (
                            k.replace('_', ' '), OPUS_PRICES[k], PRICE_ENV[k]))
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.days is not None and args.days <= 0:
            raise UsageError('--days needs a positive number')
        prices, overridden = load_prices({k: getattr(args, 'price_' + k) for k in OPUS_PRICES})
        settings = load_settings()
        data = fetch(settings, buckets=bool(args.session))
        by_session = aggregate(data['usage'])
        metrics = None if args.no_today_line else today_metrics(settings)
        prices_json = {k: float(v) for k, v in prices.items()}
        prices_json.update(model=OPUS_MODEL, unit='USD per million tokens', source=PRICE_SOURCE,
                           checked=PRICE_CHECKED, overridden=overridden)
        notes = {'reasoning_in_output': REASONING_IN_OUTPUT, 'reasoning': REASONING_NOTE, 'estimate': ESTIMATE_NOTE}

        if args.session:
            sid = find_session(args.session, by_session, data['sessions'])
            info = data['sessions'].get(sid) or {}
            days = split_by_day(data['usage'], data['buckets'], sid)
            sess = by_session[sid]
            if args.json:
                print(json.dumps({'session': dict(as_json(sess, prices), title=info.get('title'),
                                                  display_name=info.get('display_name'),
                                                  started_at=info.get('started_at')),
                                  'days': [dict(as_json(u, prices), approximate=ap) for _, u, ap in days],
                                  'today': metrics, 'prices': prices_json, 'notes': notes}, indent=1))
                return 0
            title = info.get('display_name') or info.get('title')
            print('Session %s%s' % (sid, ('  "%s"' % title) if title else ''))
            print('first call %s, last call %s (local time)\n' % (stamp(sess['first_seen']), stamp(sess['last_seen'])))
            marks = {u['name']: ' ~' for _, u, ap in days if ap}
            print(table('DAY', [u for _, u, _ in days], dict(sess, name='TOTAL'), prices, args.exact, marks))
            if marks:
                print('~ split across days by the share of the session\'s assistant messages per day (approximate)')
        else:
            items = list(by_session.values())
            if args.today:
                midnight = datetime.combine(date.today(), datetime.min.time()).timestamp()
                items = [a for a in items if a['last_seen'] >= midnight]
                scope = 'sessions active today (since local midnight)'
            elif args.days is not None:
                since = data['now'] - args.days * 86400
                items = [a for a in items if a['last_seen'] >= since]
                scope = 'sessions active in the last %g days' % args.days
            else:
                scope = 'all sessions'
            items.sort(key=lambda a: (-opus_cost(a, prices), a['name']))
            tot = total(items)
            if args.json:
                print(json.dumps({'scope': scope, 'sessions': [dict(as_json(a, prices),
                                                                    title=(data['sessions'].get(a['name']) or {}).get('title'))
                                                               for a in items],
                                  'total': as_json(tot, prices), 'today': metrics, 'prices': prices_json,
                                  'notes': notes}, indent=1))
                return 0
            print('Hermes token use, %s: %d session%s, whole-session totals\n'
                  % (scope, len(items), '' if len(items) == 1 else 's'))
            print(table('SESSION', items, tot, prices, args.exact))
        line = today_line(metrics)
        if line:
            print('\n' + line)
        print('\n' + footer(prices, overridden))
    except UsageError as e:
        print('hermes-usage: %s' % e, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
