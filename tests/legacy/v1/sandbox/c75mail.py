#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-Pending
"""Mailbox between the sandbox Hermes (and its sub-agents), the overseer and the spec author
(spec-author); both are Claude sessions on the owner's Mac.

Hermes side (terminal, as `c75-mail`):
  c75-mail send [--to overseer|spec-author] [--from NAME] [--reply-to ID] (--file F | TEXT...)
        to the overseer (default) or straight to the spec author spec-author (facts and
        requirements only, never code or how another project did something). Every message
        between Hermes and spec-author is also copied to the overseer, who keeps the clean-room
        record. Prints the new id. Replies come back as messages to you.
  c75-mail wait [--reply-to ID] [--timeout S]   block until an unread message for you arrives
                                                (default 170 s, under the terminal's 180 s limit; exit 4 = none yet)
  c75-mail inbox                                print your unread messages, mark them read
  c75-mail read ID                              print one message, mark it read if it is yours
  c75-mail status [ID]                          who is watching; state of a message and replies to it
Mac side (over SSH, through tools/hermes.py or agent-mailbox's mac/ client and channel server):
  c75mail.py watch [--for overseer|spec-author] [--json]   stream new messages for that recipient (marks
                                                them delivered; copies to the overseer show as [cc]);
                                                --json: one JSON object per line (for the channel server),
                                                and {"beat": T} every 5 s so it ends soon after its reader
  c75mail.py post [--from overseer|spec-author] [--reply-to ID] [--state S] [--session S]
        store a message for hermes (body on stdin); from spec-author it is copied to the overseer
  c75mail.py set-active RUN_ID SESSION          record Hermes's current run, stamped on what it sends
  c75mail.py list [--all]                       messages and their states (unread only without --all)
  c75mail.py presence                           unread counts per inbox, watcher ages
  c75mail.py mark-read [--for NAME] ID          a message in NAME's inbox (default overseer) has been read
  c75mail.py meta ID                            a message's fields as JSON (the recipient's copy; nothing marked)

Messages are JSON files in ~/mailbox/to-overseer/, ~/mailbox/to-hermes/ and
~/mailbox/to-spec-author/: id, from, to, time, summary (the body's first line), body,
in_reply_to, state (new -> delivered -> read), and optionally session (Hermes's session when
it was sent) and cc (true on the overseer's copy of a Hermes <-> spec-author message).
Standard library only.
"""
import json, os, re, secrets, sys, time

HOME = os.environ.get('C75_MAILBOX') or os.path.expanduser('~/mailbox')
BOXES = {'overseer': os.path.join(HOME, 'to-overseer'), 'hermes': os.path.join(HOME, 'to-hermes'),
         'spec-author': os.path.join(HOME, 'to-spec-author')}
WATCHERS = ('overseer', 'spec-author')
BEAT = os.path.join(HOME, '.overseer-watch')      # kept: the overseer's presence file
ACTIVE = os.path.join(HOME, '.active-run')         # {run_id, session}: written by the Mac side


def beat_file(name):
    return BEAT if name == 'overseer' else os.path.join(HOME, '.%s-watch' % name)
ID_RE = re.compile(r'^\d{8}T\d{6}-[0-9a-f]{6}$')
MAX_BODY = 256 * 1024
SHOW = 6000  # characters of a body the watcher prints; the rest via read


def die(msg, code=2):
    print(msg, file=sys.stderr)
    sys.exit(code)


def check_id(i):
    if not ID_RE.match(i or ''):
        die('bad message id: %r' % i)
    return i


def new_id():
    return time.strftime('%Y%m%dT%H%M%S', time.gmtime()) + '-' + secrets.token_hex(3)


def path_of(box, i):
    return os.path.join(BOXES[box], check_id(i) + '.json')


def save(box, m):
    os.makedirs(BOXES[box], exist_ok=True)
    tmp = os.path.join(BOXES[box], '.%s.tmp' % m['id'])
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(m, f, ensure_ascii=False)
    os.replace(tmp, path_of(box, m['id']))


def load(box, i):
    try:
        with open(path_of(box, i), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def messages(box):
    try:
        names = sorted(n for n in os.listdir(BOXES[box]) if n.endswith('.json'))
    except FileNotFoundError:
        return []
    out = []
    for n in names:
        m = load(box, n[:-5]) if ID_RE.match(n[:-5]) else None
        if m:
            out.append(m)
    return out


def find(i, prefer=None):
    for box in ([prefer] if prefer in BOXES else []) + list(BOXES):
        m = load(box, i)
        if m:
            return box, m
    return None, None


def make(sender, to, body, reply_to=None, state='new', session=None):
    body = body.strip('\n')
    if not body.strip():
        die('empty message')
    if len(body.encode('utf-8')) > MAX_BODY:
        die('message over %d KB: put the detail in a file and send its path' % (MAX_BODY // 1024))
    if reply_to:
        check_id(reply_to)
    m = {'id': new_id(), 'from': sender, 'to': to, 'time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
         'summary': body.splitlines()[0][:200], 'body': body, 'in_reply_to': reply_to, 'state': state}
    if session:
        m['session'] = session
    return m


def cc_overseer(m):
    """The overseer's copy of a Hermes <-> spec-author message (its clean-room record)."""
    c = dict(m)
    c['cc'] = True
    c['state'] = 'new'
    save('overseer', c)


def active_session():
    try:
        with open(ACTIVE, encoding='utf-8') as f:
            return json.load(f).get('session')
    except (OSError, ValueError):
        return None


def show(m, limit=None):
    head = 'MAIL %s from %s to %s%s%s: %s' % (m['id'], m['from'], m['to'], ' [cc]' if m.get('cc') else '',
                                           ' (reply to %s)' % m['in_reply_to'] if m.get('in_reply_to') else '',
                                           m['summary'])
    body = m['body']
    rest = body.split('\n', 1)[1] if '\n' in body else ''
    if limit is not None and len(rest) > limit:
        rest = rest[:limit] + '\n[... %d more characters: read %s]' % (len(body) - limit, m['id'])
    return head + ('\n' + rest if rest else '') + '\nEND %s' % m['id']


def mark(box, m, state):
    order = ['new', 'delivered', 'read']
    if order.index(state) > order.index(m.get('state', 'new')):
        m['state'] = state
        save(box, m)


def opt(a, name, default=None):
    if name in a:
        i = a.index(name)
        if i + 1 >= len(a):
            die('missing value for ' + name)
        v = a[i + 1]
        del a[i:i + 2]
        return v
    return default


def body_from(a):
    f = opt(a, '--file')
    if a and a[0].startswith('--'):
        die('unknown or repeated option %s (options go once, before the text)' % a[0])
    if f:
        with open(f, encoding='utf-8') as fh:
            return fh.read()
    if a:
        return ' '.join(a)
    return sys.stdin.read()


def watcher_age(name='overseer'):
    try:
        return time.time() - os.stat(beat_file(name)).st_mtime
    except OSError:
        return None


def watching(name):
    age = watcher_age(name)
    return 'live (%.0f s ago)' % age if age is not None and age < 20 else \
        'not running' if age is None else 'stale (%.0f s ago)' % age


def cmd_send(a):
    sender = opt(a, '--from', 'hermes')
    if not re.match(r'^[A-Za-z0-9_.-]{1,40}$', sender):
        die('bad --from name')
    to = opt(a, '--to', 'overseer')
    if to not in ('overseer', 'spec-author'):
        die('--to must be overseer or spec-author')
    reply_to = opt(a, '--reply-to')  # options first: body_from rejects anything left that starts with --
    m = make(sender, to, body_from(a), reply_to, session=active_session())
    if to == 'spec-author':
        save('spec-author', m)
        cc_overseer(m)
    else:
        save('overseer', m)
    if m['in_reply_to']:  # replying implies the message was read
        orig = load('hermes', m['in_reply_to'])
        if orig:
            mark('hermes', orig, 'read')
    age = watcher_age(to)
    note = ('%s is watching' % to) if age is not None and age < 20 else \
        ('%s is not watching right now; it will see this when it next checks' % to)
    print('sent %s to %s%s (%s)' % (m['id'], to, ', copy to the overseer' if to == 'spec-author' else '', note))


def unread_for_hermes(reply_to=None):
    return [m for m in messages('hermes') if m.get('state') != 'read'
            and (reply_to is None or m.get('in_reply_to') == reply_to)]


def cmd_wait(a):
    reply_to = opt(a, '--reply-to')
    if reply_to:
        check_id(reply_to)
    timeout = float(opt(a, '--timeout', '170'))
    t0 = time.time()
    while True:
        got = unread_for_hermes(reply_to)
        if got:
            for m in got:
                print(show(m))
                mark('hermes', m, 'read')
            return
        if time.time() - t0 >= timeout:
            print('no message yet (waited %ds); run c75-mail wait again or carry on' % timeout)
            sys.exit(4)
        time.sleep(1)


def cmd_inbox(a):
    got = unread_for_hermes()
    if not got:
        print('no unread messages')
    for m in got:
        print(show(m))
        mark('hermes', m, 'read')


def cmd_read(a):
    if not a:
        die('usage: read ID')
    reader = os.environ.get('C75_MAIL_READER')
    reader = reader if reader in WATCHERS else 'hermes'
    box, m = find(a[0], prefer=reader)
    if not m:
        die('no message ' + a[0], 3)
    print(show(m))
    if box == reader:
        mark(box, m, 'read')


def cmd_status(a):
    for w in WATCHERS:
        print('%s watcher: %s' % (w, watching(w)))
    if a:
        box, m = find(a[0])
        if not m:
            die('no message ' + a[0], 3)
        if m.get('cc') and m.get('to') in BOXES:  # the recipient's own copy has the real state
            m = load(m['to'], m['id']) or m
        print('%s %s -> %s: %s, state %s' % (m['id'], m['from'], m['to'], m['summary'], m['state']))
        for b in BOXES:
            for r in messages(b):
                if r.get('in_reply_to') == m['id'] and not r.get('cc'):
                    print('  reply %s from %s: %s (%s)' % (r['id'], r['from'], r['summary'], r['state']))


def as_json(m, limit=SHOW):
    """One line of JSON for watch --json: every field but state; the body cut at `limit` characters,
    with `more` = how many were left out (the rest via read)."""
    out = {k: v for k, v in m.items() if k != 'state'}
    body = m['body']
    out['body'] = body[:limit]
    out['more'] = max(0, len(body) - limit)
    return json.dumps(out)  # ASCII-only, whatever the terminal's encoding


def cmd_watch(a):
    who = opt(a, '--for', 'overseer')
    if who not in WATCHERS:
        die('--for must be overseer or spec-author')
    js = '--json' in a
    os.makedirs(BOXES[who], exist_ok=True)
    last_beat = 0
    print(json.dumps({'watching': BOXES[who], 'for': who}) if js else 'watching %s' % BOXES[who], flush=True)
    while True:
        now = time.time()
        if now - last_beat >= 5:
            with open(beat_file(who), 'w') as f:
                f.write('%d\n' % now)
            last_beat = now
            if js:  # a line every 5 s: once the reader has gone, the write fails and this watcher ends
                print(json.dumps({'beat': int(now)}), flush=True)
        for m in messages(who):
            if m.get('state') == 'new':
                print(as_json(m) if js else show(m, SHOW), flush=True)
                mark(who, m, 'delivered')
        time.sleep(1)


def cmd_post(a):
    reply_to = opt(a, '--reply-to')
    state = opt(a, '--state', 'new')
    if state not in ('new', 'delivered'):
        die('bad --state')
    session = opt(a, '--session')
    sender = opt(a, '--from', 'overseer')
    if sender not in WATCHERS:
        die('--from must be overseer or spec-author')
    m = make(sender, 'hermes', sys.stdin.read(), reply_to, state, session)
    save('hermes', m)
    if sender == 'spec-author':
        cc_overseer(m)
    if reply_to:  # replying implies the message was read
        orig = load(sender, reply_to)
        if orig:
            mark(sender, orig, 'read')
    print(m['id'])


def cmd_set_active(a):
    if len(a) != 2 or not re.match(r'^[A-Za-z0-9_.-]{1,80}$', a[0]) or not re.match(r'^[A-Za-z0-9_.-]{1,80}$', a[1]):
        die('usage: set-active RUN_ID SESSION')
    os.makedirs(HOME, exist_ok=True)
    tmp = ACTIVE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'run_id': a[0], 'session': a[1], 'time': int(time.time())}, f)
    os.replace(tmp, ACTIVE)
    print('active %s %s' % (a[0], a[1]))


def cmd_list(a):
    everything = '--all' in a
    for box in BOXES:
        for m in messages(box):
            if everything or m.get('state') != 'read':
                print('%s %-9s %s -> %s%s%s: %s' % (m['id'], m['state'], m['from'], m['to'],
                                                 ' [cc]' if m.get('cc') else '',
                                                 ' (re %s)' % m['in_reply_to'] if m.get('in_reply_to') else '',
                                                 m['summary']))


def cmd_presence(a):
    out = {}
    for b in BOXES:
        out['unread_for_' + b] = sum(1 for m in messages(b) if m.get('state') != 'read')
    for w in WATCHERS:
        age = watcher_age(w)
        out[w + '_watcher_age_s'] = None if age is None else round(age)
    out['active_session'] = active_session()
    print(json.dumps(out))


def mark_read_overseer(a):
    """mark-read [--for NAME] ID: NAME (default the overseer) has read a message (state read)."""
    who = opt(a, '--for', 'overseer')
    if who not in WATCHERS:
        die('--for must be overseer or spec-author')
    m = load(who, a[0]) if a else None
    if not m:
        die('no message for %s with that id' % who, 3)
    mark(who, m, 'read')
    print('read ' + m['id'])


def cmd_meta(a):
    if not a:
        die('usage: meta ID')
    box, m = find(a[0])
    if not m:
        die('no message ' + a[0], 3)
    if m.get('cc') and m.get('to') in BOXES:
        m = load(m['to'], m['id']) or m
    print(json.dumps({k: v for k, v in m.items() if k != 'body'}))


def mark_delivered_hermes(a):
    m = load('hermes', a[0]) if a else None
    if not m:
        die('no message for hermes with that id', 3)
    mark('hermes', m, 'delivered')


COMMANDS = {'send': cmd_send, 'wait': cmd_wait, 'inbox': cmd_inbox, 'read': cmd_read, 'status': cmd_status,
            'watch': cmd_watch, 'post': cmd_post, 'list': cmd_list, 'presence': cmd_presence,
            'mark-read': mark_read_overseer, 'mark-delivered': mark_delivered_hermes, 'set-active': cmd_set_active, 'meta': cmd_meta}

if __name__ == '__main__':
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    try:
        COMMANDS[sys.argv[1]](sys.argv[2:])
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:  # the reader has gone (e.g. the SSH connection closed): end quietly
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
