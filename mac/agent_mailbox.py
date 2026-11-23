#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-Pending
"""Mac-side client for the sandbox mailbox (sandbox/c75mail.py), reached over SSH.

  agent_mailbox.py [--as NAME] watch [--max-minutes M]   one block per new message for NAME (for
        Claude Code's Monitor tool). With --max-minutes it ends itself after M minutes with a
        "WATCH ENDED" line, so a Monitor with a 30-minute cap can use 29 and re-arm on that line.
  agent_mailbox.py [--as NAME] send [--reply-to ID] [--session S] (--file F | TEXT...)
        a message to Hermes: handed to the deliverer if one is configured (it stores the message
        and wakes Hermes), else only stored in the mailbox (Hermes sees it with `c75-mail inbox`)
  agent_mailbox.py [--as NAME] read ID        print a message in full (marks a message to NAME read)
  agent_mailbox.py [--as NAME] mark-read ID   NAME has read a message without opening it here
  agent_mailbox.py mail [--all]               unread (or all) messages, every direction
  agent_mailbox.py presence                   unread counts per inbox, watcher ages, Hermes's session
  agent_mailbox.py meta ID                    a message's fields as JSON (nothing marked)

NAME is overseer (default) or spec-author: the Claude session speaking or reading.

Configuration (environment first, then the JSON file $AGENT_MAILBOX_CONFIG, default
~/.config/agent-mailbox/config.json; nothing is built in except the defaults shown):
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

NAMES = ('overseer', 'spec-author')
ID_RE = re.compile(r'^\d{8}T\d{6}-[0-9a-f]{6}$')
DEFAULTS = {'ssh_target': None, 'ssh_options': '', 'remote_tool': '~/tools/mailbox/c75mail.py',
            'remote_python': 'python3', 'local_tool': None, 'deliver_with': None}
ENV = {'ssh_target': 'AGENT_MAILBOX_SSH_TARGET', 'ssh_options': 'AGENT_MAILBOX_SSH_OPTIONS',
       'remote_tool': 'AGENT_MAILBOX_REMOTE_TOOL', 'remote_python': 'AGENT_MAILBOX_REMOTE_PYTHON',
       'local_tool': 'AGENT_MAILBOX_LOCAL_TOOL', 'deliver_with': 'AGENT_MAILBOX_DELIVER_WITH'}
KEEPALIVE = ['-o', 'BatchMode=yes', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']


class MailboxError(Exception):
    pass


def load_config(environ=None):
    environ = os.environ if environ is None else environ
    cfg = dict(DEFAULTS)
    path = environ.get('AGENT_MAILBOX_CONFIG') or os.path.expanduser('~/.config/agent-mailbox/config.json')
    try:
        with open(path, encoding='utf-8') as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        raise MailboxError('bad config file %s: %s' % (path, e))
    for k, var in ENV.items():
        if environ.get(var):
            cfg[k] = environ[var]
    for k in ('local_tool', 'deliver_with'):
        if cfg[k]:
            cfg[k] = os.path.expanduser(cfg[k])
    return cfg


def check_id(i):
    if not ID_RE.match(i or ''):
        raise MailboxError('bad message id: %r' % (i,))
    return i


class Mailbox:
    """The mailbox as seen by one Claude session (`name`)."""

    def __init__(self, name='overseer', cfg=None):
        if name not in NAMES:
            raise MailboxError('name must be one of ' + ', '.join(NAMES))
        self.name = name
        self.cfg = load_config() if cfg is None else cfg
        if not self.cfg.get('local_tool') and not self.cfg.get('ssh_target'):
            raise MailboxError('no sandbox configured: set AGENT_MAILBOX_SSH_TARGET (user@host) or ssh_target '
                               'in ~/.config/agent-mailbox/config.json')

    def argv(self, args, reader=False, unbuffered=False, keepalive=False):
        """(argv, env) that run the mailbox tool with `args`."""
        py = ['-u'] if unbuffered else []
        if self.cfg.get('local_tool'):
            env = dict(os.environ)
            if reader:
                env['C75_MAIL_READER'] = self.name
            return [sys.executable] + py + ['-I', self.cfg['local_tool']] + list(args), env
        remote = (['C75_MAIL_READER=' + self.name] if reader else []) + [self.cfg['remote_python']] + py + \
            ['-I', self.cfg['remote_tool']] + [shlex.quote(a) for a in args]
        cmd = ['ssh'] + (KEEPALIVE if keepalive else ['-o', 'BatchMode=yes']) + \
            shlex.split(self.cfg.get('ssh_options') or '') + [self.cfg['ssh_target']] + remote
        return cmd, None

    def run(self, args, stdin=None, reader=False, timeout=60):
        cmd, env = self.argv(args, reader=reader)
        try:
            p = subprocess.run(cmd, input=stdin, capture_output=True, encoding='utf-8', errors='replace',
                               timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise MailboxError('mailbox %s timed out after %d s' % (args[0], timeout))
        if p.returncode != 0:
            raise MailboxError('mailbox %s failed (%d): %s' % (args[0], p.returncode, p.stderr.strip()[:500]))
        return p.stdout

    def watch_process(self, json_mode=True):
        """A running `watch --for NAME` (stdout is a pipe of text lines)."""
        cmd, env = self.argv(['watch', '--for', self.name] + (['--json'] if json_mode else []),
                             unbuffered=True, keepalive=True)
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding='utf-8', errors='replace', bufsize=1, env=env, start_new_session=True)

    # --- commands ---

    def read(self, mid):
        return self.run(['read', check_id(mid)], reader=True)

    def mark_read(self, mid):
        return self.run(['mark-read', '--for', self.name, check_id(mid)])

    def meta(self, mid):
        return json.loads(self.run(['meta', check_id(mid)]))

    def listing(self, everything=False):
        return self.run(['list'] + (['--all'] if everything else []))

    def presence(self):
        return json.loads(self.run(['presence']))

    def post(self, text, reply_to=None, session=None):
        """Store a message for Hermes without waking it; returns its id."""
        args = ['post', '--from', self.name] + (['--reply-to', check_id(reply_to)] if reply_to else []) + \
            (['--session', session] if session else [])
        return self.run(args, stdin=text).strip()

    def send(self, text, reply_to=None, session=None, timeout=180):
        """Send to Hermes: through the deliverer when configured, else stored only. Returns a report."""
        if not text.strip():
            raise MailboxError('empty message')
        if reply_to:
            check_id(reply_to)
        if session and not re.match(r'^[A-Za-z0-9_.-]{1,80}$', session):
            raise MailboxError('bad session name')
        prog = self.cfg.get('deliver_with')
        if not prog:
            mid = self.post(text, reply_to, session)
            return ('stored %s for Hermes in the mailbox (no deliverer configured, so Hermes was not woken; '
                    'it sees the message with c75-mail inbox or wait)' % mid)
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
    p = box.watch_process(json_mode=True)

    def stop(*_):
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            pass
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def relay(src):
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
                        line = 'watching %s\n' % obj['watching']
                    elif obj.get('id') and 'body' in obj:
                        line = show(obj) + '\n'
            sys.stdout.write(line)  # anything else (an older tool's plain output) as it is
            sys.stdout.flush()

    def errors(src):
        for line in src:
            sys.stderr.write(line)
            sys.stderr.flush()
    threads = [threading.Thread(target=relay, args=(p.stdout,), daemon=True),
               threading.Thread(target=errors, args=(p.stderr,), daemon=True)]
    for t in threads:
        t.start()
    deadline = None if max_minutes is None else time.time() + max_minutes * 60
    while p.poll() is None:
        if deadline is not None and time.time() >= deadline:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass
            p.wait()
            for t in threads:
                t.join(2)
            settings = ['%s=%s' % (k, shlex.quote(v)) for k, v in sorted(os.environ.items())
                        if k in ENV.values() or k == 'AGENT_MAILBOX_CONFIG']  # host and paths, no secrets
            again = ' '.join(settings + [shlex.quote(a) for a in [sys.executable, '-I', os.path.abspath(__file__),
                                                                  '--as', box.name, 'watch', '--max-minutes',
                                                                  '%g' % max_minutes]])
            print('WATCH ENDED after %g minutes (before the Monitor time limit). Nothing is lost: messages '
                  'that arrive meanwhile wait in the mailbox. Re-arm the Monitor with: %s' % (max_minutes, again),
                  flush=True)
            return 0
        time.sleep(0.5)
    for t in threads:
        t.join(2)
    print('WATCH STOPPED: the connection to the mailbox closed (exit %s). Re-arm the Monitor to resume.'
          % p.returncode, flush=True)
    return 1


def main(a):
    name = 'overseer'
    if a[:1] == ['--as']:
        name = a[1] if len(a) > 1 else ''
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
        box = Mailbox(name)
        if cmd == 'watch':
            m = opt('--max-minutes')
            return watch_for_monitor(box, None if m is None else float(m))
        if cmd == 'send':
            reply_to, session, f = opt('--reply-to'), opt('--session'), opt('--file')
            if f:
                with open(f, encoding='utf-8') as fh:
                    text = fh.read()
            else:
                text = ' '.join(a)
            print(box.send(text, reply_to, session))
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
        else:
            print(__doc__)
            return 2
    except MailboxError as e:
        print(e, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
