#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-Pending
"""Client for agent-mailbox: one agent's view of the mailbox roots it can reach (locally, over
SSH, or through a peer-gate).

  agent_mailbox.py [--config FILE] [--as NAME] watch [--max-minutes M]   one block per new message
        for NAME (for Claude Code's Monitor tool), from every root NAME has an inbox in. With
        --max-minutes it ends itself after M minutes with a "WATCH ENDED" line, so a Monitor with a
        30-minute cap can use 29 and re-arm on that line.
  agent_mailbox.py [--config FILE] [--as NAME] send [--to AGENT] [--reply-to ID] [--session S] (--file F | TEXT...)
        a message to AGENT (any agent NAME has a route to; it may be left out when there is only
        one, or when replying to that agent): handed to AGENT's deliverer if one is configured (for
        Hermes: it stores the message and wakes Hermes), else stored in the mailbox root of the route
  agent_mailbox.py [--config FILE] [--as NAME] read ID        print a message in full (marks a message to NAME read)
  agent_mailbox.py [--config FILE] [--as NAME] mark-read ID   NAME has read a message without opening it here
  agent_mailbox.py [--config FILE] [--as NAME] mail [--all]   unread (or all) messages, every direction
  agent_mailbox.py [--config FILE] [--as NAME] presence       unread counts per inbox, watcher ages
  agent_mailbox.py [--config FILE] [--as NAME] meta ID        a message's fields as JSON (nothing marked)
  agent_mailbox.py [--config FILE] [--as NAME] check          the roots, routes, cc rules and transports NAME uses

Configuration: FILE (or $AGENT_MAILBOX_CONFIG, default ~/.config/agent-mailbox/config.json). A
version 2 file (one with "roots"; see the README) describes any number of roots, agents, routes,
transports and cc rules; NAME is then any agent with transports there (needed when there are
several). Without such a file the client is the original one for the sandbox mailbox: NAME is
overseer (default) or spec-author, and the settings come from the environment first, then the
flat keys of the file; nothing is built in except the defaults shown:
  AGENT_MAILBOX_SSH_TARGET     ssh_target     user@host of the sandbox (required unless local)
  AGENT_MAILBOX_SSH_OPTIONS    ssh_options    extra ssh options, space-separated (default none)
  AGENT_MAILBOX_REMOTE_TOOL    remote_tool    the mailbox tool's path there (~/tools/mailbox/c75mail.py)
  AGENT_MAILBOX_REMOTE_PYTHON  remote_python  python there (python3)
  AGENT_MAILBOX_LOCAL_TOOL     local_tool     run the mailbox tool on this machine instead of over
                                              SSH (tests, or a mailbox on the same host)
  AGENT_MAILBOX_DELIVER_WITH   deliver_with   the deliverer: a program run as
        PROGRAM --as NAME msg [--reply-to ID] [--session S] --file PATH
        that stores the message and wakes Hermes (for example c75-overseer's tools/hermes.py);
        a .py file is run with this Python in isolated mode
Standard library only; Python 3.9 or later.
"""
import json, os, re, shlex, signal, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
STORE_TOOL = os.path.join(os.path.dirname(HERE), 'sandbox', 'c75mail.py')
sys.path.insert(0, os.path.dirname(STORE_TOOL))
import c75mail as store  # noqa: E402  (the configuration format and the message format)

NAMES = ('overseer', 'spec-author')   # the original setup's clients
ID_RE = re.compile(r'^\d{8}T\d{6}-[0-9a-f]{6}$')
SESSION_RE = re.compile(r'^[A-Za-z0-9_.-]{1,80}$')
DEFAULT_CONFIG = '~/.config/agent-mailbox/config.json'
DEFAULTS = {'ssh_target': None, 'ssh_options': '', 'remote_tool': '~/tools/mailbox/c75mail.py',
            'remote_python': 'python3', 'local_tool': None, 'deliver_with': None}
ENV = {'ssh_target': 'AGENT_MAILBOX_SSH_TARGET', 'ssh_options': 'AGENT_MAILBOX_SSH_OPTIONS',
       'remote_tool': 'AGENT_MAILBOX_REMOTE_TOOL', 'remote_python': 'AGENT_MAILBOX_REMOTE_PYTHON',
       'local_tool': 'AGENT_MAILBOX_LOCAL_TOOL', 'deliver_with': 'AGENT_MAILBOX_DELIVER_WITH'}
KEEPALIVE = ['-o', 'BatchMode=yes', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']


class MailboxError(Exception):
    pass


class NotFound(MailboxError):
    pass


def load_config(environ=None):
    """The original flat settings (environment first, then the file's flat keys)."""
    environ = os.environ if environ is None else environ
    cfg = dict(DEFAULTS)
    path = environ.get('AGENT_MAILBOX_CONFIG') or os.path.expanduser(DEFAULT_CONFIG)
    try:
        with open(path, encoding='utf-8') as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as e:
        raise MailboxError('bad config file %s: %s' % (path, e))
    for k, var in ENV.items():
        if environ.get(var):
            cfg[k] = environ[var]
    for k in ('local_tool', 'deliver_with'):
        if cfg[k]:
            cfg[k] = os.path.expanduser(cfg[k])
    return cfg


def legacy_config(cfg, path=None):
    """The original three-party setup as a Config: one root (the sandbox mailbox), reached the
    same way by both Claude sessions, with Hermes's deliverer."""
    if cfg.get('local_tool'):
        t = {'type': 'local', 'tool': cfg['local_tool']}
    else:
        t = {'type': 'ssh', 'target': cfg.get('ssh_target'), 'options': cfg.get('ssh_options') or '',
             'tool': cfg.get('remote_tool') or DEFAULTS['remote_tool'],
             'python': cfg.get('remote_python') or DEFAULTS['remote_python']}
    agents = {'hermes': store.Agent('hermes', deliverer=cfg.get('deliver_with')),
              'overseer': store.Agent('overseer', transports={store.LEGACY_ROOT: t}),
              'spec-author': store.Agent('spec-author', transports={store.LEGACY_ROOT: t})}
    root = store.legacy_root('~/mailbox')
    return store.Config({root.name: root}, agents, path=path, legacy=True, legacy_cfg=cfg)


def load(path=None, environ=None):
    """The configuration: a version 2 file if there is one, else the original flat settings."""
    environ = os.environ if environ is None else environ
    explicit = path
    path = os.path.expanduser(path or environ.get('AGENT_MAILBOX_CONFIG') or DEFAULT_CONFIG)
    try:
        with open(path, encoding='utf-8') as f:
            obj = json.load(f)
    except FileNotFoundError:
        if explicit:
            raise MailboxError('no configuration file %s' % path)
        obj = None
    except (OSError, ValueError) as e:
        raise MailboxError('bad config file %s: %s' % (path, e))
    if isinstance(obj, dict) and 'roots' in obj:
        try:
            return store.parse_config(obj, path)
        except store.ConfigError as e:
            raise MailboxError('bad config file %s: %s' % (path, e))
    env = dict(environ, AGENT_MAILBOX_CONFIG=path)
    return legacy_config(load_config(env), path=explicit and path)


def check_id(i):
    if not ID_RE.match(i or ''):
        raise MailboxError('bad message id: %r' % (i,))
    return i


def _words(v):
    if not v:
        return []
    return shlex.split(v) if isinstance(v, str) else list(v)


def ssh_base(t, keepalive=False):
    return _words(t.get('ssh') or 'ssh') + (KEEPALIVE if keepalive else ['-o', 'BatchMode=yes']) + \
        _words(t.get('options')) + [t['target']]


def run_cmd(cmd, args_for_error, stdin=None, timeout=60, env=None):
    try:
        p = subprocess.run(cmd, input=stdin, capture_output=True, encoding='utf-8', errors='replace',
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise MailboxError('mailbox %s timed out after %d s' % (args_for_error, timeout))
    except OSError as e:
        raise MailboxError('mailbox %s could not start: %s' % (args_for_error, e))
    if p.returncode == 3:
        raise NotFound(p.stderr.strip()[:500] or 'not found')
    if p.returncode != 0:
        raise MailboxError('mailbox %s failed (%d): %s' % (args_for_error, p.returncode, p.stderr.strip()[:500]))
    return p.stdout


def popen(cmd, env=None):
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            encoding='utf-8', errors='replace', bufsize=1, env=env, start_new_session=True)


class StoreLink:
    """One agent's way to one root through the mailbox tool (sandbox/c75mail.py), run on this
    machine (transport local) or on the root's host over SSH (transport ssh)."""

    def __init__(self, agent, root, t, config):
        self.agent, self.root, self.t, self.config = agent, root, t, config
        self.local = t['type'] == 'local'
        self.select = []   # --config FILE --root NAME for the version 2 tool
        if root.tool_version != 1:
            cfg = t.get('config') or (config.path if self.local else None)
            if cfg:
                self.select = ['--config', cfg, '--root', root.name]

    def describe(self):
        tool = self.t.get('tool') or (STORE_TOOL if self.local else DEFAULTS['remote_tool'])
        where = 'here' if self.local else 'ssh %s' % self.t['target']
        return '%s (mailbox tool %s%s)' % (where, tool, ', the original version' if self.root.tool_version == 1
                                           else '' if self.select else ', its own default root')

    def argv(self, args, reader=False, unbuffered=False, keepalive=False):
        """(argv, env) that run the mailbox tool with `args`."""
        py = ['-u'] if unbuffered else []
        if self.local:
            env = dict(os.environ)
            if reader:
                env['C75_MAIL_READER'] = self.agent
            tool = os.path.expanduser(self.t.get('tool') or STORE_TOOL)
            return [self.t.get('python') or sys.executable] + py + ['-I', tool] + self.select + list(args), env
        remote = (['C75_MAIL_READER=' + self.agent] if reader else []) + \
            [self.t.get('python') or DEFAULTS['remote_python']] + py + \
            ['-I', self.t.get('tool') or DEFAULTS['remote_tool']] + [shlex.quote(a) for a in self.select + list(args)]
        return ssh_base(self.t, keepalive) + remote, None

    def run(self, args, stdin=None, reader=False, timeout=60):
        cmd, env = self.argv(args, reader=reader)
        return run_cmd(cmd, args[0], stdin, timeout, env)

    def watch_process(self):
        cmd, env = self.argv(['watch', '--for', self.agent, '--json'], unbuffered=True, keepalive=True)
        return popen(cmd, env)

    def post(self, to, text, reply_to=None, session=None):
        if self.root.tool_version == 1:
            if to != store.LEGACY_POST_TO:
                raise MailboxError('root %s runs the original mailbox tool, which stores messages only for %s; '
                                   'install the new tool there and set "tool_version": 2 to send to %s'
                                   % (self.root.name, store.LEGACY_POST_TO, to))
            args = ['post', '--from', self.agent]
        else:
            args = ['post', '--from', self.agent, '--to', to]
        args += (['--reply-to', reply_to] if reply_to else []) + (['--session', session] if session else [])
        return self.run(args, stdin=text).strip()

    def read(self, mid):
        return self.run(['read', mid], reader=True)

    def mark_read(self, mid):
        return self.run(['mark-read', '--for', self.agent, mid])

    def meta(self, mid):
        return json.loads(self.run(['meta', mid]))

    def listing(self, everything=False):
        return self.run(['list'] + (['--all'] if everything else []))

    def presence(self):
        return json.loads(self.run(['presence']))


class GateLink:
    """One agent's way to one root through a peer-gate (an SSH forced command on the root's host).
    The gate serves deliver, fetch, watch and mark-read for the agent's own inbox only."""

    def __init__(self, agent, root, t, config):
        self.agent, self.root, self.t, self.config = agent, root, t, config

    def describe(self):
        return 'peer-gate at %s' % self.t['target']

    def argv(self, words, keepalive=False):
        return ssh_base(self.t, keepalive) + [shlex.quote(w) for w in words], None

    def run(self, words, stdin=None, timeout=60):
        cmd, env = self.argv(words)
        return run_cmd(cmd, words[0], stdin, timeout, env)

    def watch_process(self):
        cmd, env = self.argv(['watch'], keepalive=True)
        return popen(cmd, env)

    def _messages(self, words):
        out = []
        for line in self.run(words).splitlines():
            if line.startswith('{'):
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out

    def post(self, to, text, reply_to=None, session=None):
        words = ['deliver'] + (['--reply-to', reply_to] if reply_to else []) + (['--session', session] if session else [])
        return self.run(words, stdin=text).strip()

    def fetch(self, mid):
        got = self._messages(['fetch', mid])
        if not got:
            raise NotFound('no message ' + mid)
        return got[0]

    def read(self, mid):
        m = self.fetch(mid)
        if m.get('state') != 'read':
            self.mark_read(mid)
        return store.show(m) + '\n'

    def mark_read(self, mid):
        return self.run(['mark-read', mid])

    def meta(self, mid):
        return {k: v for k, v in self.fetch(mid).items() if k != 'body'}

    def listing(self, everything=False):
        return ''.join('%s %-9s %s -> %s%s%s: %s\n' % (
            m['id'], m.get('state', 'new'), m['from'], m['to'], ' [cc]' if m.get('cc') else '',
            ' (re %s)' % m['in_reply_to'] if m.get('in_reply_to') else '', m.get('summary', ''))
            for m in self._messages(['fetch'] + (['--all'] if everything else [])))

    def presence(self):
        return {'unread_for_' + self.agent: len(self._messages(['fetch']))}


def make_link(agent, root, t, config):
    return GateLink(agent, root, t, config) if t['type'] == 'gate' else StoreLink(agent, root, t, config)


class Mailbox:
    """The mailbox as seen by one agent (`name`): every root it has a transport to."""

    def __init__(self, name=None, cfg=None, config=None):
        if config is None:
            config = legacy_config(cfg) if cfg is not None else load()
        self.config, self.cfg = config, config.legacy_cfg
        clients = [a for a, ag in config.agents.items() if ag.transports]
        if name is None:
            name = 'overseer' if config.legacy else clients[0] if len(clients) == 1 else None
            if name is None:
                raise MailboxError('say which agent this is (--as NAME): one of ' + ', '.join(clients))
        if name not in clients:
            raise MailboxError('name must be one of ' + ', '.join(clients))
        self.name = name
        if config.legacy and not self.cfg.get('local_tool') and not self.cfg.get('ssh_target'):
            raise MailboxError('no sandbox configured: set AGENT_MAILBOX_SSH_TARGET (user@host) or ssh_target '
                               'in ~/.config/agent-mailbox/config.json')
        self.links = {}
        for rn, root in config.roots.items():
            t = config.agents[name].transports.get(rn)
            if t:
                self.links[rn] = make_link(name, root, t, config)
        self.seen = {}   # message id -> the root it was seen in
        self._lock = threading.Lock()

    # --- compatibility with the single-root client ---

    def first(self):
        return next(iter(self.links.values()))

    def argv(self, args, reader=False, unbuffered=False, keepalive=False):
        return self.first().argv(args, reader=reader, unbuffered=unbuffered, keepalive=keepalive)

    def run(self, args, stdin=None, reader=False, timeout=60):
        return self.first().run(args, stdin=stdin, reader=reader, timeout=timeout)

    def watch_process(self, json_mode=True):
        return self.first().watch_process()

    # --- routing ---

    def remember(self, mid, root):
        with self._lock:
            self.seen[mid] = root

    def watch_links(self):
        """(root name, link) for every root where this agent has an inbox."""
        return [(rn, l) for rn, l in self.links.items() if self.name in self.config.roots[rn].inboxes]

    def deliverer(self, to):
        if self.config.legacy:
            return self.cfg.get('deliver_with')
        d = self.config.agents[to].deliverer
        return os.path.expanduser(d) if d else None

    def reachable(self):
        """Agents this agent can send to: a route, and a transport to its root or a deliverer."""
        return [t for t, r in self.config.reachable(self.name) if r.name in self.links or self.deliverer(t)]

    def recipient(self, to=None, reply_to=None):
        reach = self.reachable()
        if to:
            if to not in reach:
                raise MailboxError('%s cannot send to %s; it can send to: %s'
                                   % (self.name, to, ', '.join(reach) or 'nobody'))
            return to
        if len(reach) == 1:
            return reach[0]
        if reply_to:
            try:
                m = self.meta(reply_to)
            except MailboxError:
                m = None
            if m and m.get('from') in reach:
                return m['from']
        raise MailboxError('say who the message is for (to): one of ' + ', '.join(reach))

    def _try(self, mid, op):
        check_id(mid)
        with self._lock:
            first = self.seen.get(mid)
        order = ([first] if first in self.links else []) + [r for r in self.links if r != first]
        for rn in order:
            try:
                out = op(self.links[rn])
            except NotFound:
                continue
            self.remember(mid, rn)
            return out
        raise MailboxError('no message %s' % mid)

    # --- commands ---

    def read(self, mid):
        return self._try(mid, lambda l: l.read(mid))

    def mark_read(self, mid):
        return self._try(mid, lambda l: l.mark_read(mid))

    def meta(self, mid):
        return self._try(mid, lambda l: l.meta(mid))

    def listing(self, everything=False):
        if len(self.links) == 1:
            return self.first().listing(everything)
        return ''.join('== root %s ==\n%s' % (rn, l.listing(everything) or '(nothing)\n')
                       for rn, l in self.links.items())

    def presence(self):
        if self.config.legacy:
            return self.first().presence()
        return {rn: l.presence() for rn, l in self.links.items()}

    def post(self, text, reply_to=None, session=None, to=None):
        """Store a message without waking its recipient; returns its id."""
        to = self.recipient(to, reply_to)
        root = self.config.route(self.name, to)
        link = self.links.get(root.name)
        if link is None:
            raise MailboxError('%s has no transport to root %s, which carries messages to %s'
                               % (self.name, root.name, to))
        return link.post(to, text, check_id(reply_to) if reply_to else None, session)

    def send(self, text, reply_to=None, session=None, timeout=180, to=None):
        """Send through the recipient's deliverer when configured, else stored only. Returns a report."""
        if not text.strip():
            raise MailboxError('empty message')
        if reply_to:
            check_id(reply_to)
        if session and not SESSION_RE.match(session):
            raise MailboxError('bad session name')
        to = self.recipient(to, reply_to)
        prog = self.deliverer(to)
        if not prog:
            mid = self.post(text, reply_to, session, to=to)
            if self.config.legacy:
                return ('stored %s for Hermes in the mailbox (no deliverer configured, so Hermes was not woken; '
                        'it sees the message with c75-mail inbox or wait)' % mid)
            return ('stored %s for %s in root %s (no deliverer configured for %s, so it was not woken; it sees '
                    'the message when it next checks its inbox)' % (mid, to, self.config.route(self.name, to).name, to))
        import tempfile
        fd, path = tempfile.mkstemp(prefix='agent-mailbox-', suffix='.txt')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
            cmd = ([sys.executable, '-I', prog] if prog.endswith('.py') else [prog]) + \
                ['--as', self.name, 'msg'] + (['--reply-to', reply_to] if reply_to else []) + \
                (['--session', session] if session else []) + ['--file', path]
            try:
                p = subprocess.run(cmd, capture_output=True, encoding='utf-8', errors='replace', timeout=timeout,
                                   stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                raise MailboxError('the deliverer took over %d s; check with: presence / mail' % timeout)
        finally:
            os.unlink(path)
        out = (p.stdout + ('\n' + p.stderr if p.stderr.strip() else '')).strip()
        if p.returncode != 0:
            raise MailboxError('the deliverer failed (%d): %s' % (p.returncode, out[:1500]))
        return out

    def check(self):
        """A readable summary of what this agent uses."""
        c = self.config
        lines = ['agent %s (%s)' % (self.name, 'configuration %s' % c.path if not c.legacy else
                                    'the original setup, no version 2 configuration')]
        for rn, root in c.roots.items():
            link = self.links.get(rn)
            if link is None and self.name not in root.inboxes and not root.recipients(self.name):
                continue
            lines.append('  root %s: %s, mode %04o%s' % (rn, root.path_text, root.mode,
                                                         ', owner %s' % root.owner if root.owner else ''))
            lines.append('    reached: %s' % (link.describe() if link else 'not reached by this agent'))
            if self.name in root.inboxes:
                lines.append('    inbox: to-%s' % self.name)
            for r in root.cc:
                lines.append('    cc: %s' % r.text)
            if not root.cc:
                lines.append('    cc: none (private between its agents)')
        for t, root in c.reachable(self.name):
            d = self.deliverer(t)
            lines.append('  sends to %s via root %s%s%s' % (
                t, root.name, ', deliverer %s' % d if d else '',
                '' if root.name in self.links or d else ' (NO TRANSPORT: cannot send)'))
        return '\n'.join(lines) + '\n'


def show(m):
    """A message from watch --json as the plain watch block (MAIL ... END id)."""
    head = 'MAIL %s from %s to %s%s%s: %s' % (m['id'], m['from'], m['to'], ' [cc]' if m.get('cc') else '',
                                           ' (reply to %s)' % m['in_reply_to'] if m.get('in_reply_to') else '',
                                           m.get('summary') or m['body'].split('\n', 1)[0][:200])
    rest = m['body'].split('\n', 1)[1] if '\n' in m['body'] else ''
    if m.get('more'):
        rest += '\n[... %d more characters: read %s]' % (m['more'], m['id'])
    return head + ('\n' + rest if rest else '') + '\nEND %s' % m['id']


def watch_for_monitor(box, max_minutes=None):
    """Print one block per new message (the plain watch format); with max_minutes, end with a
    WATCH ENDED line after that long. Uses watch --json underneath: its beat lines make the remote
    watcher end within seconds of this one, instead of lingering until the next message."""
    procs = [(rn, link.watch_process()) for rn, link in box.watch_links()]
    if not procs:
        print('%s has no inbox in any root it reaches; nothing to watch' % box.name, file=sys.stderr)
        return 2
    out_lock = threading.Lock()

    def kill_all():
        for _, p in procs:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass

    def stop(*_):
        kill_all()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def relay(src, rn):
        for line in src:
            if line.startswith('{'):
                try:
                    obj = json.loads(line)
                except ValueError:
                    obj = None
                if isinstance(obj, dict):
                    if 'beat' in obj:
                        continue
                    if 'watching' in obj:
                        line = 'watching %s%s\n' % (obj['watching'], ' (root %s)' % rn if len(procs) > 1 else '')
                    elif obj.get('id') and 'body' in obj:
                        box.remember(obj['id'], rn)
                        line = show(obj) + '\n'
            with out_lock:
                sys.stdout.write(line)  # anything else (an older tool's plain output) as it is
                sys.stdout.flush()

    def errors(src):
        for line in src:
            with out_lock:
                sys.stderr.write(line)
                sys.stderr.flush()
    threads = []
    for rn, p in procs:
        threads += [threading.Thread(target=relay, args=(p.stdout, rn), daemon=True),
                    threading.Thread(target=errors, args=(p.stderr,), daemon=True)]
    for t in threads:
        t.start()
    deadline = None if max_minutes is None else time.time() + max_minutes * 60
    while all(p.poll() is None for _, p in procs):
        if deadline is not None and time.time() >= deadline:
            kill_all()
            for _, p in procs:
                p.wait()
            for t in threads:
                t.join(2)
            settings = ['%s=%s' % (k, shlex.quote(v)) for k, v in sorted(os.environ.items())
                        if k in ENV.values() or k == 'AGENT_MAILBOX_CONFIG']  # host and paths, no secrets
            again = ' '.join(settings + [shlex.quote(a) for a in [sys.executable, '-I', os.path.abspath(__file__)] +
                                         (['--config', box.config.path] if box.config.path else []) +
                                         ['--as', box.name, 'watch', '--max-minutes', '%g' % max_minutes]])
            print('WATCH ENDED after %g minutes (before the Monitor time limit). Nothing is lost: messages '
                  'that arrive meanwhile wait in the mailbox. Re-arm the Monitor with: %s' % (max_minutes, again),
                  flush=True)
            return 0
        time.sleep(0.5)
    ended = [(rn, p.returncode) for rn, p in procs if p.poll() is not None]
    kill_all()
    for t in threads:
        t.join(2)
    print('WATCH STOPPED: the connection to the mailbox closed (exit %s%s). Re-arm the Monitor to resume.'
          % (ended[0][1], ', root %s' % ended[0][0] if len(procs) > 1 else ''), flush=True)
    return 1


def main(a):
    name, cfg_path = None, None
    while a[:1] in (['--as'], ['--config']):
        if a[0] == '--as':
            name = a[1] if len(a) > 1 else ''
        else:
            cfg_path = a[1] if len(a) > 1 else ''
        a = a[2:]
    if not a:
        print(__doc__)
        return 2
    cmd, a = a[0], a[1:]

    def opt(flag):
        if flag in a:
            i = a.index(flag)
            if i + 1 >= len(a):
                raise MailboxError('missing value for ' + flag)
            v = a[i + 1]
            del a[i:i + 2]
            return v
        return None
    try:
        if cfg_path == '':
            raise MailboxError('missing value for --config')
        box = Mailbox(name, config=load(cfg_path))
        if cmd == 'watch':
            m = opt('--max-minutes')
            return watch_for_monitor(box, None if m is None else float(m))
        if cmd == 'send':
            to, reply_to, session, f = opt('--to'), opt('--reply-to'), opt('--session'), opt('--file')
            if f:
                with open(f, encoding='utf-8') as fh:
                    text = fh.read()
            else:
                text = ' '.join(a)
            print(box.send(text, reply_to, session, to=to))
        elif cmd == 'read' and a:
            print(box.read(a[0]), end='')
        elif cmd == 'mark-read' and a:
            print(box.mark_read(a[0]), end='')
        elif cmd == 'meta' and a:
            print(json.dumps(box.meta(a[0])))
        elif cmd == 'mail':
            print(box.listing('--all' in a) or 'no unread messages\n', end='')
        elif cmd == 'presence':
            print(json.dumps(box.presence(), indent=1))
        elif cmd == 'check':
            print(box.check(), end='')
        else:
            print(__doc__)
            return 2
    except MailboxError as e:
        print(e, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
