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

Configured roots (optional; without a configuration the mailbox is exactly the one above):
  c75mail.py [--config FILE] [--root NAME] [--as AGENT] COMMAND ...
        FILE is an agent-mailbox configuration (version 2, see the README; or $C75_MAILBOX_CONFIG)
        and NAME one of its roots (or $C75_MAILBOX_ROOT; not needed when there is only one). The
        root gives the folder, its inboxes, who may send to whom through it (routes), its cc rules,
        its owner and mode, and the local agent that send, wait and inbox act for (--as overrides
        it). post takes --to AGENT as well; send and post refuse a pair that has no route.
"""
import json, os, re, secrets, stat, sys, time

ID_RE = re.compile(r'^\d{8}T\d{6}-[0-9a-f]{6}$')
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$')      # agent and root names
USER_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_.-]{0,31}$')         # a root's owning user
WORD_RE = re.compile(r'^[A-Za-z0-9_./~+-]+$')                    # paths sent unquoted over SSH (so ~ expands)
TARGET_RE = re.compile(r'^(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9_.:-]+$')
MAX_BODY = 256 * 1024
SHOW = 6000  # characters of a body the watcher prints; the rest via read

# The original, hard-coded mailbox: what a root is when there is no configuration.
LEGACY_ROOT = 'c75'
LEGACY_INBOXES = ('overseer', 'hermes', 'spec-author')
LEGACY_ROUTES = (('hermes', 'overseer'), ('hermes', 'spec-author'), ('overseer', 'hermes'),
                 ('spec-author', 'hermes'))
LEGACY_LOCAL = 'hermes'
LEGACY_POST_TO = 'hermes'   # tool_version 1 (the original c75mail.py): post always stores for hermes
# Flat keys of the original client configuration (and hermes-usage). A version 2 file may still
# carry them for hermes-usage; the mailbox itself ignores them there.
LEGACY_KEYS = ('ssh_target', 'ssh_options', 'remote_tool', 'remote_python', 'local_tool', 'deliver_with',
               'hermes_state_db', 'hermes_api_file', 'local_db')
TRANSPORT_KEYS = {'local': ('tool', 'python', 'config'),
                  'ssh': ('target', 'options', 'ssh', 'tool', 'python', 'config'),
                  'gate': ('target', 'options', 'ssh')}


# --- configuration (also used by mac/agent_mailbox.py) -------------------------------------------

class ConfigError(Exception):
    pass


class Rule:
    """A cc rule: a message from one of `senders` to one of `recipients` is copied to `copy_to`."""

    def __init__(self, pairs, copy_to, text):
        self.pairs, self.copy_to, self.text = pairs, copy_to, text

    def matches(self, sender, to):
        return any(('*' in s or sender in s) and ('*' in r or to in r) for s, r in self.pairs)


def between(a, b, copy_to):
    return Rule([([a], [b]), ([b], [a])], copy_to, 'between %s and %s, copied to %s' % (a, b, copy_to))


class Root:
    """One mailbox root: a folder holding an inbox (to-AGENT/) per agent."""

    def __init__(self, name, path, inboxes, routes=(), cc=(), local_agent=None, owner=None, mode=0o700,
                 tool_version=2, legacy=False):
        self.name, self.path_text, self.path = name, path, os.path.expanduser(path)
        self.inboxes, self.routes, self.cc = tuple(inboxes), tuple(routes), tuple(cc)
        self.local_agent, self.owner, self.mode = local_agent, owner, mode
        self.tool_version, self.legacy = tool_version, legacy

    def box(self, agent):
        return os.path.join(self.path, 'to-' + agent)

    def may_send(self, sender, to):
        return (sender, to) in self.routes

    def recipients(self, sender):
        return [t for f, t in self.routes if f == sender]

    def senders(self):
        out = []
        for f, _ in self.routes:
            if f not in out:
                out.append(f)
        return out

    def copies(self, sender, to):
        """Who gets a cc copy of a message from `sender` to `to` (never the sender or recipient)."""
        out = []
        for r in self.cc:
            if r.matches(sender, to) and r.copy_to not in (sender, to) and r.copy_to not in out:
                out.append(r.copy_to)
        return out


class Agent:
    def __init__(self, name, deliverer=None, transports=None, instructions=None):
        self.name, self.deliverer, self.instructions = name, deliverer, instructions
        self.transports = dict(transports or {})


class Config:
    def __init__(self, roots, agents, path=None, legacy=False, legacy_cfg=None):
        self.roots, self.agents, self.path = roots, agents, path
        self.legacy, self.legacy_cfg = legacy, legacy_cfg

    def route(self, sender, to):
        """The root a message from `sender` to `to` goes through, or None."""
        for r in self.roots.values():
            if r.may_send(sender, to):
                return r
        return None

    def reachable(self, sender):
        return [(t, r) for r in self.roots.values() for t in r.recipients(sender)]


def legacy_root(path=None):
    return Root(LEGACY_ROOT, path or os.environ.get('C75_MAILBOX') or os.path.expanduser('~/mailbox'),
                LEGACY_INBOXES, routes=LEGACY_ROUTES, cc=[between('hermes', 'spec-author', 'overseer')],
                local_agent=LEGACY_LOCAL, tool_version=1, legacy=True)


def _obj(v, what, required=(), optional=()):
    if not isinstance(v, dict):
        raise ConfigError('%s must be a JSON object' % what)
    extra = sorted(set(v) - set(required) - set(optional) - {'comment'})
    if extra:
        raise ConfigError('%s: unknown key %s' % (what, ', '.join(map(repr, extra))))
    missing = [k for k in required if k not in v]
    if missing:
        raise ConfigError('%s: missing %s' % (what, ', '.join(missing)))
    return v


def _list(v, what, known, kind, star=False):
    vals = [v] if isinstance(v, str) else v
    if not isinstance(vals, list) or not vals:
        raise ConfigError('%s must be a name or a non-empty list of names' % what)
    out = []
    for x in vals:
        if not (star and x == '*') and (not isinstance(x, str) or x not in known):
            raise ConfigError('%s: %r is not %s' % (what, x, kind))
        if x not in out:
            out.append(x)
    return out


def parse_mode(v, what):
    # "0700", "0750", ... or "2770": the setgid bit is the one special bit allowed, for a root shared by a
    # group (new folders and files then take the root's group, so every member can read them)
    if not isinstance(v, str) or not re.match(r'^(0?[0-7]{3}|2[0-7]{3})$', v):
        raise ConfigError('%s: mode must be an octal string such as "0700" (or "2770" for a root shared by a group)'
                          % what)
    m = int(v, 8)
    if m & 0o700 != 0o700:
        raise ConfigError('%s: mode %s must give the owner rwx' % (what, v))
    return m


def _transport(t, what, root):
    if not isinstance(t, dict) or t.get('type') not in TRANSPORT_KEYS:
        raise ConfigError('%s: type must be local, ssh or gate' % what)
    kind = t['type']
    _obj(t, what, ('type',) + (('target',) if kind != 'local' else ()), TRANSPORT_KEYS[kind])
    if 'target' in t and (not isinstance(t['target'], str) or not TARGET_RE.match(t['target'])
                          or t['target'].startswith('-')):
        raise ConfigError('%s: target must be user@host or host' % what)
    for k in ('options', 'ssh'):
        if k in t:
            v = t[k]
            if not (isinstance(v, str) or (isinstance(v, list) and all(isinstance(x, str) for x in v))) or \
                    (k == 'ssh' and not v):
                raise ConfigError('%s: %s must be a string or a list of strings' % (what, k))
    for k in ('tool', 'python', 'config'):
        if k in t and (not isinstance(t[k], str) or not t[k]):
            raise ConfigError('%s: %s must be a path' % (what, k))
        if kind == 'ssh' and k in ('tool', 'python') and k in t and not WORD_RE.match(t[k]):
            raise ConfigError('%s: %s may hold only letters, digits and _ . / ~ + - (it is sent unquoted)'
                              % (what, k))
    if root.tool_version == 1 and 'config' in t:
        raise ConfigError('%s: root %s runs the original mailbox tool (tool_version 1), which takes no '
                          '--config' % (what, root.name))
    return dict(t)


def parse_config(obj, path=None):
    """A validated Config from a version 2 configuration (a dict). Raises ConfigError."""
    _obj(obj, 'the configuration', ('roots', 'agents'), ('version',) + LEGACY_KEYS)
    if obj.get('version', 2) != 2:
        raise ConfigError('version must be 2')
    ag = obj['agents']
    if not isinstance(ag, dict) or not ag:
        raise ConfigError('agents must be a non-empty object (name: settings)')
    for n in ag:
        if not NAME_RE.match(n):
            raise ConfigError('bad agent name %r (letters, digits, _ . -; up to 40 characters)' % n)
    rs = obj['roots']
    if not isinstance(rs, dict) or not rs:
        raise ConfigError('roots must be a non-empty object (name: settings)')
    roots = {}
    for rn, rv in rs.items():
        if not NAME_RE.match(rn):
            raise ConfigError('bad root name %r' % rn)
        what = 'root %s' % rn
        _obj(rv, what, ('path', 'inboxes'), ('owner', 'mode', 'local_agent', 'routes', 'cc', 'tool_version'))
        p = rv['path']
        if not isinstance(p, str) or not p.startswith(('/', '~/')) or '\0' in p or \
                any(c in ('.', '..') for c in p.split('/')):
            raise ConfigError('%s: path must be absolute (or start with ~/), without . or ..' % what)
        p = p.rstrip('/') or '/'
        inboxes = _list(rv['inboxes'], what + ' inboxes', ag, 'an agent')
        owner = rv.get('owner')
        if owner is not None and (not isinstance(owner, str) or not USER_RE.match(owner)):
            raise ConfigError('%s: owner must be a user name' % what)
        mode = parse_mode(rv.get('mode', '0700'), what)
        local = rv.get('local_agent')
        if local is not None and local not in inboxes:
            raise ConfigError('%s: local_agent %r has no inbox there' % (what, local))
        routes = []
        if not isinstance(rv.get('routes', []), list):
            raise ConfigError('%s: routes must be a list' % what)
        for i, rt in enumerate(rv.get('routes', [])):
            w = '%s route %d' % (what, i + 1)
            _obj(rt, w, ('from', 'to'))
            for f in _list(rt['from'], w + ' from', ag, 'an agent'):
                for t in _list(rt['to'], w + ' to', inboxes, 'an inbox of ' + rn):
                    if f == t:
                        raise ConfigError('%s: %s cannot send to itself' % (w, f))
                    if (f, t) not in routes:
                        routes.append((f, t))
        cc = []
        if not isinstance(rv.get('cc', []), list):
            raise ConfigError('%s: cc must be a list' % what)
        for i, c in enumerate(rv.get('cc', [])):
            w = '%s cc rule %d' % (what, i + 1)
            if isinstance(c, dict) and 'between' in c:
                _obj(c, w, ('between', 'copy_to'))
                pair = _list(c['between'], w + ' between', ag, 'an agent')
                if len(pair) != 2:
                    raise ConfigError('%s: between takes two different agents' % w)
            else:
                _obj(c, w, ('from', 'to', 'copy_to'))
            if not isinstance(c['copy_to'], str) or c['copy_to'] not in inboxes:
                raise ConfigError('%s: copy_to must be an inbox of %s' % (w, rn))
            if 'between' in c:
                cc.append(between(pair[0], pair[1], c['copy_to']))
            else:
                s = _list(c['from'], w + ' from', ag, 'an agent', star=True)
                r = _list(c['to'], w + ' to', ag, 'an agent', star=True)
                cc.append(Rule([(s, r)], c['copy_to'], 'from %s to %s, copied to %s'
                               % ('/'.join(s), '/'.join(r), c['copy_to'])))
        tv = rv.get('tool_version', 2)
        if tv not in (1, 2) or isinstance(tv, bool):
            raise ConfigError('%s: tool_version must be 1 (the original c75mail.py) or 2' % what)
        roots[rn] = Root(rn, p, inboxes, routes, cc, local, owner, mode, tv)
    used = {}
    for r in roots.values():
        for pair in r.routes:
            if pair in used:
                raise ConfigError('%s -> %s is routed through both root %s and root %s; a pair may use one root'
                                  % (pair[0], pair[1], used[pair], r.name))
            used[pair] = r.name
    agents = {}
    for n, av in ag.items():
        what = 'agent %s' % n
        _obj(av, what, (), ('deliverer', 'transports', 'instructions'))
        d = av.get('deliverer')
        if d is not None and (not isinstance(d, str) or not d):
            raise ConfigError('%s: deliverer must be a program path' % what)
        ins = av.get('instructions')
        if ins is not None and (not isinstance(ins, str) or len(ins) > 4000):
            raise ConfigError('%s: instructions must be text (up to 4000 characters)' % what)
        ts = av.get('transports', {})
        if not isinstance(ts, dict):
            raise ConfigError('%s: transports must be an object (root: transport)' % what)
        tr = {}
        for rn, t in ts.items():
            if rn not in roots:
                raise ConfigError('%s: transport for unknown root %r' % (what, rn))
            r = roots[rn]
            if n not in r.inboxes and not r.recipients(n):
                raise ConfigError('%s: has a transport to root %s but neither an inbox nor a route there'
                                  % (what, rn))
            tr[rn] = _transport(t, '%s transport to %s' % (what, rn), r)
        agents[n] = Agent(n, d, tr, ins)
    return Config(roots, agents, path)


def read_config(path):
    """Parse the version 2 configuration file at `path` (ConfigError on any problem)."""
    try:
        with open(os.path.expanduser(path), encoding='utf-8') as f:
            obj = json.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError('cannot read %s: %s' % (path, e))
    return parse_config(obj, path)


# --- the root in use -------------------------------------------------------------------------------

def use(root, me=None):
    """Make `root` the mailbox the commands act on; `me` is the local agent (send, wait, inbox)."""
    global ROOT, HOME, BOXES, WATCHERS, ACTIVE, ME
    ROOT, HOME, ME = root, root.path, me or root.local_agent
    BOXES = {a: root.box(a) for a in root.inboxes}
    WATCHERS = tuple(a for a in root.inboxes if a != ME)
    ACTIVE = os.path.join(HOME, '.active-run')         # {run_id, session}: written by the Mac side


use(legacy_root())


def beat_file(name):
    return os.path.join(HOME, '.%s-watch' % name)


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


def owner_uid(name):
    import pwd
    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        die('root %s: there is no user %s on this host' % (ROOT.name, name))


def check_root():
    """A configured root must belong to its configured owner and be no more open than its mode."""
    if ROOT.legacy:
        return
    try:
        st = os.stat(HOME)
    except FileNotFoundError:
        return
    if ROOT.owner and st.st_uid != owner_uid(ROOT.owner):
        die('root %s: %s belongs to uid %d, but its configured owner is %s' % (ROOT.name, HOME, st.st_uid, ROOT.owner))
    extra = stat.S_IMODE(st.st_mode) & ~ROOT.mode
    if extra:
        die('root %s: %s has mode %04o, more open than the configured %04o (fix: chmod %04o %s)'
            % (ROOT.name, HOME, stat.S_IMODE(st.st_mode), ROOT.mode, ROOT.mode, HOME))


def make_dir(d):
    if os.path.isdir(d):
        return
    if d == HOME:
        if ROOT.owner and owner_uid(ROOT.owner) != os.geteuid():
            die('root %s: %s does not exist; create it as %s (mode %04o)' % (ROOT.name, HOME, ROOT.owner, ROOT.mode))
    else:
        make_dir(HOME)
    try:
        os.mkdir(d, ROOT.mode)
        os.chmod(d, ROOT.mode)
    except FileExistsError:
        pass


def ensure_box(box):
    if ROOT.legacy:
        os.makedirs(BOXES[box], exist_ok=True)
    else:
        make_dir(BOXES[box])


def open_write(path):
    """A text file for writing: as before for the original mailbox, else with the root's file mode."""
    if ROOT.legacy:
        return open(path, 'w', encoding='utf-8')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, ROOT.mode & 0o666)
    if os.fstat(fd).st_uid == os.geteuid():
        os.fchmod(fd, ROOT.mode & 0o666)
    return os.fdopen(fd, 'w', encoding='utf-8')


def save(box, m):
    ensure_box(box)
    tmp = os.path.join(BOXES[box], '.%s.tmp' % m['id'])
    with open_write(tmp) as f:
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


def cc_copy(who, m):
    """`who`'s copy of a message under one of the root's cc rules (e.g. the overseer's clean-room record)."""
    c = dict(m)
    c['cc'] = True
    c['state'] = 'new'
    save(who, c)


def deliver(m, sender):
    """Store `m` for its recipient, plus the cc copies the root's rules ask for; returns who got copies."""
    save(m['to'], m)
    copies = ROOT.copies(sender, m['to'])
    for c in copies:
        cc_copy(c, m)
    return copies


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


def one_of(names):
    return ' or '.join(names) if len(names) < 3 else ', '.join(names[:-1]) + ' or ' + names[-1]


def need_me():
    if not ME:
        die('root %s has no local agent: pass --as AGENT (%s)' % (ROOT.name, one_of(list(ROOT.inboxes))))
    return ME


def cmd_send(a):
    me = need_me()
    sender = opt(a, '--from', me)
    if not re.match(r'^[A-Za-z0-9_.-]{1,40}$', sender):
        die('bad --from name')
    allowed = ROOT.recipients(me)
    if not allowed:
        die('%s may not send to anyone through root %s' % (me, ROOT.name))
    to = opt(a, '--to', allowed[0])
    if to not in allowed:
        die('--to must be ' + one_of(allowed))
    reply_to = opt(a, '--reply-to')  # options first: body_from rejects anything left that starts with --
    m = make(sender, to, body_from(a), reply_to, session=active_session())
    copies = deliver(m, me)
    if m['in_reply_to']:  # replying implies the message was read
        orig = load(me, m['in_reply_to'])
        if orig:
            mark(me, orig, 'read')
    age = watcher_age(to)
    note = ('%s is watching' % to) if age is not None and age < 20 else \
        ('%s is not watching right now; it will see this when it next checks' % to)
    print('sent %s to %s%s (%s)' % (m['id'], to, ''.join(', copy to the %s' % c for c in copies), note))


def unread_for_me(reply_to=None):
    me = need_me()
    return [m for m in messages(me) if m.get('state') != 'read'
            and (reply_to is None or m.get('in_reply_to') == reply_to)]


def cmd_wait(a):
    reply_to = opt(a, '--reply-to')
    if reply_to:
        check_id(reply_to)
    timeout = float(opt(a, '--timeout', '170'))
    t0 = time.time()
    while True:
        got = unread_for_me(reply_to)
        if got:
            for m in got:
                print(show(m))
                mark(ME, m, 'read')
            return
        if time.time() - t0 >= timeout:
            print('no message yet (waited %ds); run c75-mail wait again or carry on' % timeout)
            sys.exit(4)
        time.sleep(1)


def cmd_inbox(a):
    got = unread_for_me()
    if not got:
        print('no unread messages')
    for m in got:
        print(show(m))
        mark(ME, m, 'read')


def cmd_read(a):
    if not a:
        die('usage: read ID')
    reader = os.environ.get('C75_MAIL_READER')
    reader = reader if reader in WATCHERS else ME
    box, m = find(a[0], prefer=reader)
    if not m:
        die('no message ' + a[0], 3)
    print(show(m))
    if reader and box == reader:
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
    who = opt(a, '--for', WATCHERS[0] if WATCHERS else None)
    if who not in WATCHERS:
        die('--for must be ' + one_of(list(WATCHERS)))
    js = '--json' in a
    ensure_box(who)
    last_beat = 0
    print(json.dumps({'watching': BOXES[who], 'for': who}) if js else 'watching %s' % BOXES[who], flush=True)
    while True:
        now = time.time()
        if now - last_beat >= 5:
            with open_write(beat_file(who)) as f:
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
    senders = [s for s in ROOT.senders() if s != ME]   # the local agent uses send
    sender = opt(a, '--from', senders[0] if senders else None)
    if sender not in senders:
        die('--from must be ' + one_of(senders))
    allowed = ROOT.recipients(sender)
    to = opt(a, '--to', allowed[0])
    if to not in allowed:
        die('%s may send only to %s through root %s' % (sender, one_of(allowed), ROOT.name))
    m = make(sender, to, sys.stdin.read(), reply_to, state, session)
    deliver(m, sender)
    if reply_to and sender in BOXES:  # replying implies the message was read
        orig = load(sender, reply_to)
        if orig:
            mark(sender, orig, 'read')
    print(m['id'])


def cmd_set_active(a):
    if len(a) != 2 or not re.match(r'^[A-Za-z0-9_.-]{1,80}$', a[0]) or not re.match(r'^[A-Za-z0-9_.-]{1,80}$', a[1]):
        die('usage: set-active RUN_ID SESSION')
    if ROOT.legacy:
        os.makedirs(HOME, exist_ok=True)
    else:
        make_dir(HOME)
    tmp = ACTIVE + '.tmp'
    with open_write(tmp) as f:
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


def cmd_mark_read(a):
    """mark-read [--for NAME] ID: NAME (default the first watcher, the overseer) has read a message."""
    who = opt(a, '--for', WATCHERS[0] if WATCHERS else None)
    if who not in WATCHERS:
        die('--for must be ' + one_of(list(WATCHERS)))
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


def cmd_mark_delivered(a):
    me = need_me()
    m = load(me, a[0]) if a else None
    if not m:
        die('no message for %s with that id' % me, 3)
    mark(me, m, 'delivered')


COMMANDS = {'send': cmd_send, 'wait': cmd_wait, 'inbox': cmd_inbox, 'read': cmd_read, 'status': cmd_status,
            'watch': cmd_watch, 'post': cmd_post, 'list': cmd_list, 'presence': cmd_presence,
            'mark-read': cmd_mark_read, 'mark-delivered': cmd_mark_delivered, 'set-active': cmd_set_active,
            'meta': cmd_meta}
GLOBAL_OPTIONS = ('--config', '--root', '--as')


def setup(argv, environ=None):
    """Read the global options (--config, --root, --as) and choose the root; returns the rest."""
    environ = os.environ if environ is None else environ
    a = list(argv)
    cfg, root, me = environ.get('C75_MAILBOX_CONFIG') or None, environ.get('C75_MAILBOX_ROOT') or None, None
    while a and a[0] in GLOBAL_OPTIONS:
        if len(a) < 2:
            die('missing value for ' + a[0])
        if a[0] == '--config':
            cfg = a[1]
        elif a[0] == '--root':
            root = a[1]
        else:
            me = a[1]
        a = a[2:]
    if cfg:
        try:
            conf = read_config(cfg)
        except ConfigError as e:
            die('bad configuration: %s' % e)
        if root is None:
            if len(conf.roots) != 1:
                die('say which root: --root ' + one_of(list(conf.roots)))
            root = next(iter(conf.roots))
        if root not in conf.roots:
            die('no root %r in %s (roots: %s)' % (root, cfg, ', '.join(conf.roots)))
        r = conf.roots[root]
    else:
        if root not in (None, LEGACY_ROOT):
            die('--root %s needs --config' % root)
        r = legacy_root()
    if me is not None and me not in r.inboxes:
        die('--as must be ' + one_of(list(r.inboxes)))
    use(r, me)
    check_root()
    return a


def main(argv):
    i = 0
    while i < len(argv) and argv[i] in GLOBAL_OPTIONS:
        i += 2
    if i >= len(argv) or argv[i] not in COMMANDS:
        print(__doc__)
        return 2
    a = setup(argv)
    COMMANDS[a[0]](a[1:])
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:  # the reader has gone (e.g. the SSH connection closed): end quietly
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
