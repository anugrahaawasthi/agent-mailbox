# agent-mailbox

A small file-based mailbox for passing messages between AI agents. Messages are JSON files in
mailbox *roots* (one folder per root, one inbox folder per agent). Agents reach a root on the
same machine, over SSH, or through a restricted SSH endpoint (`peer-gate`). A Claude Code
session can have its messages pushed into it as they arrive, through Claude Code channels.

Without a configuration file it is exactly the original three-party setup: an agent in a Linux
sandbox (Hermes) and two Claude Code sessions on a Mac. A configuration file (version 2, below)
describes any number of roots, agents, routes, transports and cc rules instead.

Standard library Python only (3.9 or later). No network access except the SSH connections you
configure.

## The original setup (no configuration)

| Name | What it is | Inbox |
| --- | --- | --- |
| `hermes` | The agent in the sandbox, plus its sub-agents (`send --from NAME`). It uses the `c75-mail` command. | `~/mailbox/to-hermes/` |
| `overseer` | A Claude Code session. It runs Hermes's jobs and keeps the clean-room record. | `~/mailbox/to-overseer/` |
| `spec-author` | A Claude Code session, the spec author. It answers Hermes's questions with facts and requirements. | `~/mailbox/to-spec-author/` |

**Clean-room record rule.** Every message between Hermes and `spec-author`, in either direction,
is also copied to the overseer's inbox with `cc: true`. The sandbox tool makes the copy itself, so
no client can skip it. `spec-author` sends facts and requirements only, never code and never how
another project did something. The overseer keeps the copies as the record of what crossed.
In a configuration this rule is one cc rule of the root `c75` (see `examples/three-agents.json`).

## Layout

```
sandbox/c75mail.py         the mailbox tool: one root's inboxes and commands; install where a root
                           lives (the sandbox: ~/tools/mailbox/c75mail.py). Also holds the
                           configuration parser the Mac side uses.
sandbox/c75-mail           the sandbox command wrapper (~/.local/bin/c75-mail)
mac/agent_mailbox.py       client: module and command line, for one agent and every root it reaches
mac/mailbox_channel.py     channel server: MCP over stdio, pushes a session's mail into it
mac/claude-with-mailbox    starts or resumes Claude Code with the channel opted in
mac/hermes_usage.py        hermes-usage: Hermes's token use per session, with a what-if Opus cost
mac/hermes-usage           its command wrapper (works through a symlink, e.g. in ~/.local/bin)
gate/peer-gate             restricted endpoint for one peer, run as an SSH forced command (root-owned)
examples/                  configurations: three-agents.json, two-roots.json, peer-gate*.json
config.example.json        the original flat client settings (still read when there is no version 2 file)
tests/run_tests.py         self-contained tests (no network, no SSH, no Claude Code)
tests/legacy/v1/           the original tools, unchanged, for the compatibility tests
```

## Message format

There is one file per message: `ROOT/to-<recipient>/<id>.json`, written atomically (temporary
file, then rename). In the original setup ROOT is `~/mailbox`.

| Field | Meaning |
| --- | --- |
| `id` | `YYYYMMDDTHHMMSS-xxxxxx` (UTC time, 6 random hex digits) |
| `from`, `to` | agent names (`from` may be a Hermes sub-agent's name) |
| `time` | UTC, ISO 8601 |
| `summary` | the body's first line (up to 200 characters) |
| `body` | the text, at most 256 KB |
| `in_reply_to` | the id of the message this answers, or null |
| `state` | `new`, then `delivered` (a watcher showed it), then `read` (opened or replied to). States only move forward. |
| `session` | optional: Hermes's session when it sent the message (from `set-active`) |
| `cc` | `true` on a copy made by a cc rule (the overseer's copy of a Hermes/`spec-author` message) |

Replying (`--reply-to ID`) marks the original read. Each copy keeps its own state, so the overseer
reading its cc copy does not change `spec-author`'s copy. Presence files (`ROOT/.<agent>-watch`)
are touched every 5 s while a watcher runs. `ROOT/.active-run` records Hermes's current run and
session. Version 2 changes nothing in this format or layout.

## Configuration (version 2)

One JSON file. The client and channel server take it with `--config FILE` (or
`AGENT_MAILBOX_CONFIG`, default `~/.config/agent-mailbox/config.json`); the mailbox tool takes it
with `--config FILE --root NAME` (or `C75_MAILBOX_CONFIG`, `C75_MAILBOX_ROOT`). A file is version 2
when it has `roots`. Without such a file everything behaves as in the original setup. Unknown keys
are refused (so typos show); any object may carry a `comment`.

| Key | Meaning |
| --- | --- |
| `version` | `2` (optional) |
| `roots.NAME.path` | the root's folder on the host where it lives (absolute, or `~/...` there) |
| `roots.NAME.owner` | the user that owns it there; the mailbox tool refuses a root owned by anyone else |
| `roots.NAME.mode` | folder mode, default `"0700"` (private). `"0750"` makes it group-readable (shared). `"2770"` is a root shared by a group (setgid: new folders and files take the root's group; files `0660`), the one special bit allowed. Files get the same bits without x (`0600`, `0640`). A root more open than this is refused. |
| `roots.NAME.inboxes` | the agents with an inbox (`to-AGENT/`) in this root |
| `roots.NAME.local_agent` | the agent that `send`, `wait` and `inbox` act for on that host (Hermes in `c75`) |
| `roots.NAME.routes` | who may send to whom through this root: `{"from": A or [A...], "to": B or [B...]}`; every pair in the cross product is allowed. A pair may be routed through one root only. |
| `roots.NAME.cc` | cc rules (below); `[]` or left out: none, a private channel |
| `roots.NAME.tool_version` | `1`: the root runs the original `c75mail.py` (it stores Mac-side messages only for `hermes`, and takes no `--config`). `2` (default): this repository's tool. |
| `agents.NAME.transports.ROOT` | how this agent reaches that root (below). An agent without transports is not a client here (Hermes uses `c75-mail` on its own host). |
| `agents.NAME.deliverer` | a program that stores a message for this agent and wakes it (Hermes: the overseer's `tools/hermes.py`). Senders hand messages for this agent to it instead of storing them. |
| `agents.NAME.instructions` | text added to the channel server's instructions for this agent's session |

The top level may also hold the flat keys of the original settings (`ssh_target`, ...); the
mailbox ignores them in a version 2 file, but `hermes-usage` still reads them. Each machine keeps
its own copy of the file: the roots, routes and cc rules should be the same everywhere, while
transports and deliverer paths are those of that machine.

**The three-agent example** is today's setup written as a configuration
(`examples/three-agents.json`). With it the client sends the same commands as without it:

```json
{
  "version": 2,
  "roots": {
    "c75": {
      "path": "/home/c75/mailbox",
      "owner": "c75",
      "mode": "0700",
      "inboxes": ["hermes", "overseer", "spec-author"],
      "local_agent": "hermes",
      "routes": [
        {"from": "hermes", "to": ["overseer", "spec-author"]},
        {"from": ["overseer", "spec-author"], "to": "hermes"}
      ],
      "cc": [
        {"between": ["hermes", "spec-author"], "copy_to": "overseer"}
      ],
      "tool_version": 1
    }
  },
  "agents": {
    "hermes": {"deliverer": "~/repositories/c75-overseer/tools/hermes.py"},
    "overseer": {
      "transports": {"c75": {"type": "ssh", "target": "c75@sandbox.example"}},
      "instructions": "cc=\"true\" marks your copy of a message between Hermes and spec-author: it is your clean-room record, normally needing no reply."
    },
    "spec-author": {
      "transports": {"c75": {"type": "ssh", "target": "c75@sandbox.example"}},
      "instructions": "Everything between you and Hermes is copied to the overseer (its clean-room record): send facts and requirements only, never code or how another project did something."
    }
  }
}
```

**A two-root example with a private root** (`examples/two-roots.json`): the shared root `c75` as
above, plus `private` in user `overseer`'s home on the same host. Only the two Claude sessions have
inboxes there, there are no cc rules, and Hermes (user `c75`) cannot read it. The overseer reaches
it on its own machine; `spec-author` reaches it through a peer-gate:

```json
{
  "version": 2,
  "roots": {
    "c75": {
      "path": "/home/c75/mailbox",
      "owner": "c75",
      "mode": "0700",
      "inboxes": ["hermes", "overseer", "spec-author"],
      "local_agent": "hermes",
      "routes": [
        {"from": "hermes", "to": ["overseer", "spec-author"]},
        {"from": ["overseer", "spec-author"], "to": "hermes"}
      ],
      "cc": [{"between": ["hermes", "spec-author"], "copy_to": "overseer"}],
      "tool_version": 1
    },
    "private": {
      "path": "/home/overseer/mailbox-private",
      "owner": "overseer",
      "mode": "0700",
      "inboxes": ["overseer", "spec-author"],
      "routes": [
        {"from": "overseer", "to": "spec-author"},
        {"from": "spec-author", "to": "overseer"}
      ],
      "cc": []
    }
  },
  "agents": {
    "hermes": {"deliverer": "~/repositories/c75-overseer/tools/hermes.py"},
    "overseer": {
      "transports": {
        "c75": {"type": "ssh", "target": "c75@192.0.2.10"},
        "private": {"type": "local"}
      }
    },
    "spec-author": {
      "transports": {
        "c75": {"type": "ssh", "target": "c75@192.0.2.10"},
        "private": {"type": "gate", "target": "overseer@192.0.2.10",
                    "options": ["-i", "~/.ssh/agent-mailbox-peer", "-o", "IdentitiesOnly=yes"]}
      }
    }
  }
}
```

Check what an agent will use with `python3 -I mac/agent_mailbox.py --config FILE --as NAME check`.
It lists the roots the agent reaches and how, its inbox, the cc rules and whom it can send to.

## Transports

Each agent has one transport per root it uses (`agents.NAME.transports.ROOT`):

| `type` | Keys | What runs |
| --- | --- | --- |
| `local` | `tool` (default: this repository's `sandbox/c75mail.py`), `python` (default: this Python), `config` (default: this same file) | the mailbox tool on this machine: `PYTHON -I TOOL --config CONFIG --root ROOT COMMAND...` |
| `ssh` | `target` (`user@host`, required), `options` (list or string of extra ssh options), `ssh` (the ssh program, default `ssh`), `tool` (default `~/tools/mailbox/c75mail.py`), `python` (default `python3`), `config` (the configuration file on that host) | `ssh -o BatchMode=yes OPTIONS TARGET [C75_MAIL_READER=NAME] PYTHON -I TOOL [--config CONFIG --root ROOT] COMMAND...`. Every argument is shell-quoted; `tool` and `python` are checked to hold no shell characters so that `~` still expands there. Without `config` the tool on that host runs without a configuration, which is the original mailbox in `~/mailbox`: use that only for the original root. |
| `gate` | `target`, `options`, `ssh` | `ssh -o BatchMode=yes OPTIONS TARGET VERB ARGS...` to a key whose `authorized_keys` line forces `peer-gate` (below). It serves only this agent's own inbox: watch, fetch, mark-read, and deliver to the one agent the gate is configured for. |

Watchers (the channel server and `watch`) add `ServerAliveInterval=15` and `ServerAliveCountMax=3`.
The client finds a message in whichever root holds it (it remembers the roots of messages it has
seen), and sends each message through the root of its route.

**Sending.** `send --to AGENT` (CLI) or the channel's send tool with `to`. `to` may be left out
when the agent can reach only one other agent, or when replying (`reply_to`) to an agent it can
reach. If the recipient has a `deliverer`, the message goes to it (for Hermes: steered into its
running job, or a new run in the right session). Otherwise it is stored in the route's root.

## cc rules

A root's `cc` list says which messages through that root are also copied, with `cc: true`, to
another inbox in the same root. The mailbox tool (or the gate) that stores the message makes the
copies itself, so a client cannot skip them.

| Rule | Copies |
| --- | --- |
| `{"between": ["A", "B"], "copy_to": "C"}` | every message from A to B and from B to A |
| `{"from": "A" or [...] or "*", "to": "B" or [...] or "*", "copy_to": "C"}` | messages in that one direction; `"*"` is any agent |

`copy_to` must have an inbox in the root. Nobody gets a copy of their own message, and several
rules never make two copies for the same inbox. A rule matches on the sending agent, so a Hermes
sub-agent's message (`--from NAME`) counts as Hermes's. Today's clean-room rule is
`{"between": ["hermes", "spec-author"], "copy_to": "overseer"}` in root `c75`. A root with
`"cc": []` (or no `cc`) copies nothing: a private channel.

## peer-gate: a restricted endpoint for one peer

`gate/peer-gate` lets a peer reach one mailbox root over SSH without a shell. It is the forced
command of the peer's key in the `authorized_keys` of the user that owns the root:

```
command="/usr/local/libexec/peer-gate --config /etc/peer-gate/spec-author.json",restrict ssh-ed25519 AAAA... spec-author peer-gate
```

It reads `SSH_ORIGINAL_COMMAND` and serves only these verbs; anything else is refused (exit 2):

| Verb | What it does |
| --- | --- |
| `deliver [--reply-to ID] [--session S]` | a message (UTF-8 text on stdin, at most `deliver.max_bytes`, default 256 KB) into the inbox of `deliver.to`, `from` always the configured peer, with the gate's cc rules. Prints the id. |
| `fetch [--all] [ID]` | the peer's own inbox (`inbox`, default the peer's name) as JSON lines: unread messages, all with `--all`, or one with ID (exit 3 if it is not there) |
| `watch` | new messages in the peer's inbox as JSON lines, `{"beat": T}` every 5 s, marks them delivered (the same stream as the mailbox tool's `watch --json`) |
| `mark-read ID` | a message in the peer's inbox has been read |
| `approve` | off unless configured: append a validated approval (below) |

Its configuration (`examples/peer-gate.json`, root-owned):

| Key | Meaning |
| --- | --- |
| `peer` | the peer's agent name (forced as `from` and as `by`) |
| `root`, `mode` | the mailbox root (absolute) and its mode (default `0700`; `2770` for a root shared through a group). The root must exist, belong to `owner`, and be no more open than `mode`. |
| `owner` | the user the root must belong to (default: the user the gate runs as). Set it when the gate runs as a dedicated user that shares the root through its group. |
| `inbox` | the one inbox fetch, watch and mark-read may touch (default: the peer's) |
| `verbs` | the verbs this key may use (default: deliver, fetch, watch, mark-read) |
| `deliver` | `{"to": AGENT, "max_bytes": N}` |
| `cc` | cc rules for what the gate stores (same format as above; default none) |
| `watch_max_seconds` | end a watch after this long (default 0: when the peer goes) |
| `approve` | the approve settings (below); needed if and only if `verbs` lists `approve` |
| `audit` | `{"syslog_socket": PATH or [PATHS], "file": PATH}`: the system log socket (default `/dev/log`, then `/var/run/syslog`) and an optional extra log file |
| `umask` | for files the gate creates (default `077`) |

**Approvals.** With `approve` configured, the peer can send a JSON object
`{"match": ..., "tools": [...], "expires": "YYYY-MM-DDTHH:MM:SSZ", "reason": ...}` on stdin. The
gate appends `{"match", "tools", "expires", "by", "reason", "at"}` to the approvals file (a JSON
array), with `by` forced to the peer and `at` stamped by the gate. It is checked first:

* `match` is an absolute path, or a narrow glob: `*` matches within one folder level, `?` one
  character, `**` (a whole level, only with `"recursive": true`) any depth. No `..`, `.`, `//`,
  brackets, braces, backslashes or control characters.
* The part before the first wildcard must lie under one of `allow`, at least `min_depth` (default 1)
  levels down: `/home/overseer/work/proj/*.md` is fine, `/home/overseer/work/*` is too wide. It
  must still be under that folder once symbolic links are resolved.
* It must not reach any `deny` pattern (same syntax; a trailing `/**` also covers the folder
  itself). A glob is refused if *any* path it could match is denied, so `proj/*` fails against
  `**/*.pem`. A literal path to an existing folder counts as everything under it.
* `tools` is a non-empty subset of the configured `tools` (for example Read, Grep, Glob).
* `expires` is in the future and at most `max_hours` (default 4) away.
* `reason` is one line, up to `max_reason` (default 500) characters. No other fields.
* The approvals file is locked (`FILE.lock`), read, and replaced atomically (a temporary file beside
  it, flushed to disk, then renamed). A file that is not a JSON array is left alone.

**Audit log.** Every call, refused ones too, goes to the system log as one line (facility auth,
severity info, ident `peer-gate`, as `logger -t peer-gate -p auth.info` would write it), for
example:

```
time=2026-11-23T20:15:02Z peer=spec-author verb=approve in=142 out=0 result=ok match=/home/overseer/work/proj/spec.md tools=Read expires=2026-11-23T22:00:00Z reason="check the spec draft"
```

`in` and `out` are the bytes read and written. A watch logs when it starts and when it ends. The
gate writes to the log socket itself so that it knows whether the line arrived. If the system log
is unavailable, `approve` is refused, so an approval is never written unlogged. The other verbs
still run, with a warning on stderr. An `audit.file` gets the same lines, but the user the gate
runs as can edit that file, so it is a convenience, not the audit record. On the host, read the
log with `journalctl -t peer-gate` (or `grep peer-gate /var/log/auth.log`).

**Self-check.** The gate refuses to run, and logs why, unless its own file and its configuration
are owned by root (uid 0) and not writable by group or others, and the same holds for every folder
above them. The user the gate runs as therefore cannot change what the gate allows. The approvals
file and the mailbox root stay owned by that user.

What this does not cover: the user can still edit its own `~/.ssh/authorized_keys` (and, on systems
whose bash reads `~/.bashrc` for SSH commands, its shell startup), so it could point the peer's key
at something else. The system log shows what the real gate did. For a stronger setup, keep that
key in a root-owned file (sshd's `AuthorizedKeysFile /etc/ssh/authorized_keys/%u .ssh/authorized_keys`).

**Install** (as root on the host of the root; this repository's copy must be on that host in a
folder only root can write, for example `/root/agent-mailbox`):

```sh
install -d -o root -g root -m 0755 /usr/local/libexec /etc/peer-gate
install -o root -g root -m 0755 /root/agent-mailbox/gate/peer-gate /usr/local/libexec/peer-gate
install -o root -g root -m 0644 /root/agent-mailbox/examples/peer-gate.json /etc/peer-gate/spec-author.json
```

Edit `/etc/peer-gate/spec-author.json` in place as root if your paths differ. The gate runs with
`/usr/bin/python3 -I` (its first line).

## Delivery to a Claude session

**By channel (preferred).** `mac/mailbox_channel.py` is an MCP server that declares the
`claude/channel` capability. It keeps a watcher running for every root the session's agent has an
inbox in (`c75mail.py watch --for NAME --json` over SSH or locally, or the gate's `watch`) and
pushes each new message into the session as a `notifications/claude/channel` event. The session
sees:

```
<channel source="agent-mailbox" id="20261123T181200-a1b2c3" from="hermes" to="spec-author"
         in_reply_to="..." session="c75-..." [cc="true"] [root="c75"] [more="N"]>
first line = summary
...body...
</channel>
```

`root` appears when the agent watches more than one root.

* **Idle session:** the event starts a new turn, the same way the channel documentation's webhook
  example does.
* **Busy session:** Claude Code queues the events and hands them over in order. The
  documentation says: "If several notifications arrive while Claude is busy, they're delivered
  together on the next turn".
* **Long messages:** a body is cut at 6000 characters and tagged `more="N"`. The `read` tool
  returns the full text.
* **Tag safety:** any `<channel` or `</channel` inside a body is escaped, so a message cannot
  open or close a tag of its own.
* **Link outages:** if a link drops, the server reconnects with backoff. After 2 minutes down it
  pushes one notice, and another when the link is back. Messages wait in the root meanwhile.
* **No stale watchers:** in `--json` mode the remote watcher prints a `{"beat": T}` line every
  5 s, which the server ignores. Once the SSH connection closes, the next beat fails and the
  remote watcher ends within seconds. A plain `watch` lingers until the next message arrives.
* **Tools:** the server also offers `send` (with `to`), `read`, `list` and `presence`.
* **Instructions:** in the original setup, the same text as before. With a configuration, the
  server says whom the agent can send to and which cc rules concern it, and adds the agent's
  `instructions`.
* **No permission relay:** the server does not declare `claude/channel/permission`, so nothing
  from the mailbox can approve or deny a tool call. The session's own permission mode and rules
  apply to everything it does in response.
* **Opt-in:** the server pushes only when the session was started with the channel opted in
  (`AGENT_MAILBOX_PUSH=1`, which `mac/claude-with-mailbox` sets). Otherwise it leaves the inbox
  alone, so a Monitor watcher can keep using it, and offers just the tools. Claude Code drops
  channel events silently for sessions that did not opt in. Without this gate, messages would be
  marked `delivered` and never seen.

**By Monitor (fallback).** Run
`python3 -I mac/agent_mailbox.py [--config FILE] --as NAME watch --max-minutes 29` under Claude
Code's Monitor tool. It prints one block per message, from every root. After 29 minutes, just
before Monitor's 30-minute limit, it ends with a line that starts `WATCH ENDED` and contains the
exact command to re-arm. Nothing is lost in the gap: messages stay `new` until the next watcher
shows them. The client uses `watch --json` underneath and prints the usual `MAIL ... END id`
blocks, so its remote watcher also ends soon after it does.

**To Hermes.** A Claude session calls `send` (the channel's tool, or `agent_mailbox.py send`).
With a *deliverer* configured, that program stores the message and wakes Hermes: it steers the
message into Hermes's running job, or starts a run in the right session when Hermes is idle. The
deliverer is called as `PROGRAM --as NAME msg [--reply-to ID] [--session S] --file PATH`, which is
the interface of the overseer's `tools/hermes.py`. Without a deliverer the message is only
stored. Hermes sees it with `c75-mail inbox` or `c75-mail wait`.

## Install: sandbox

```sh
mkdir -p ~/tools/mailbox ~/.local/bin
cp sandbox/c75mail.py ~/tools/mailbox/c75mail.py.new
python3 -I -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' ~/tools/mailbox/c75mail.py.new \
  && mv ~/tools/mailbox/c75mail.py.new ~/tools/mailbox/c75mail.py
cp sandbox/c75-mail ~/.local/bin/c75-mail && chmod +x ~/.local/bin/c75-mail
c75-mail            # prints the help
```

Set `C75_MAILBOX` to use a folder other than `~/mailbox` (the tests do this). The replace is
atomic and backward compatible: without a configuration the new tool is the original mailbox,
and the original clients work with it. A running `watch` keeps the code it started with.

## Install: Mac

1. Clone this repository anywhere and run the tests: `python3 -I tests/run_tests.py`.
2. Make sure `ssh -o BatchMode=yes USER@SANDBOX true` works with a key, with no password prompt.
3. Either write a version 2 configuration (above), or use the original flat settings: environment
   variables, or the file `~/.config/agent-mailbox/config.json` (see `config.example.json`). The
   environment wins over the file. In a version 2 configuration these variables are ignored,
   except `AGENT_MAILBOX_PUSH` and `AGENT_MAILBOX_CONFIG`:

   | Variable | Config key | Default |
   | --- | --- | --- |
   | `AGENT_MAILBOX_SSH_TARGET` | `ssh_target` | none (required), e.g. `c75@sandbox.example` |
   | `AGENT_MAILBOX_SSH_OPTIONS` | `ssh_options` | none |
   | `AGENT_MAILBOX_REMOTE_TOOL` | `remote_tool` | `~/tools/mailbox/c75mail.py` |
   | `AGENT_MAILBOX_REMOTE_PYTHON` | `remote_python` | `python3` |
   | `AGENT_MAILBOX_DELIVER_WITH` | `deliver_with` | none (messages are only stored) |
   | `AGENT_MAILBOX_LOCAL_TOOL` | `local_tool` | none: runs the tool locally instead of over SSH |
   | `AGENT_MAILBOX_CONFIG` | | `~/.config/agent-mailbox/config.json` |

4. Try it: `python3 -I mac/agent_mailbox.py presence` (with a configuration:
   `python3 -I mac/agent_mailbox.py --config FILE --as NAME check`).

### Channel for a Claude Code session

Channels are a Claude Code research preview. A personal Pro, Max or Ultra account needs no admin
switch. Team and Enterprise organizations must enable `channelsEnabled`. A channel you build
yourself is not on the preview allowlist, so it loads only with
`--dangerously-load-development-channels server:<name>`. You must pass that flag at every start,
and Claude Code shows a warning dialog each time. See
<https://code.claude.com/docs/en/channels> and
<https://code.claude.com/docs/en/channels-reference>.

1. Register the server for the session's project, for example in `.mcp.json` at the project root
   (keep that file out of git). The original settings:

   ```json
   {
     "mcpServers": {
       "agent-mailbox": {
         "command": "python3",
         "args": ["-I", "/ABSOLUTE/PATH/agent-mailbox/mac/mailbox_channel.py", "--as", "spec-author"],
         "env": {
           "AGENT_MAILBOX_PUSH": "${AGENT_MAILBOX_PUSH:-0}",
           "AGENT_MAILBOX_SSH_TARGET": "c75@sandbox.example",
           "AGENT_MAILBOX_DELIVER_WITH": "/ABSOLUTE/PATH/to/hermes.py"
         }
       }
     }
   }
   ```

   With a configuration, `args` become
   `["-I", "/ABSOLUTE/PATH/agent-mailbox/mac/mailbox_channel.py", "--config", "/ABSOLUTE/PATH/agents.json", "--as", "spec-author"]`
   and `env` needs only `AGENT_MAILBOX_PUSH`.
2. Start or resume the session with the launcher, for example
   `/ABSOLUTE/PATH/agent-mailbox/mac/claude-with-mailbox --resume <session>`.
3. Choose **I am using this for local development** in the warning dialog. On the first start,
   also allow the new `.mcp.json` server.
4. Check that the startup notice reads "Channels (experimental) messages from
   server:agent-mailbox inject directly in this session" and that `/mcp` shows the server
   connected.
5. Stop any Monitor watcher for the same name. Two watchers would race for the same messages.

The server answers Claude Code's `server/discover` probe (protocol revision 2026-07-28, which
cannot carry channel messages) with "method not found". Claude Code then falls back to the
earlier `initialize` handshake, which is what registers the server as a channel.

## Migrating from the hard-coded setup

These are the steps for this setup; nothing here has been run. The goal is two roots on the
sandbox host 192.0.2.10 (CT 103):

* `c75`: user `c75`'s `/home/c75/mailbox`, unchanged, with its cc rule; and
* `private`: `/srv/mailbox-private`, owned by `overseer`, group `mbox-private`, mode 2770 (setgid),
  inboxes `to-overseer` and `to-spec-author`, no cc. Hermes (user `c75`) is not in the group.

The overseer session runs there as user `overseer` (after its own migration) and reaches `private`
locally. `spec-author` (on the Mac) reaches it over SSH as the dedicated user `mailgate` through
peer-gate. `mailgate`'s key sits in a root-owned file and its home is not the overseer's, so
nothing `overseer` can write changes what that key does. The sandbox tool, Hermes's `c75-mail` and
the overseer's clone `c75-overseer/tools/agent-mailbox` stay as they are. Until step 8, the running
sessions are untouched.

1. **Mac: test this repository.** `cd ~/repositories/agent-mailbox && python3 -I tests/run_tests.py`
   (also with `/usr/bin/python3`). Note the commit: `git rev-parse HEAD`.
2. **Mac: a key for the peer-gate**, used only for this (the owner):

   ```sh
   ssh-keygen -t ed25519 -N '' -C 'spec-author peer-gate' -f ~/.ssh/agent-mailbox-peer
   cat ~/.ssh/agent-mailbox-peer.pub
   ```

   It has no passphrase because a background MCP server uses it. The forced command limits it to
   the gate's verbs.
3. **CT 103, as root: a root-only copy of this repository and the gate.** Copy the repository at
   the commit from step 1 to `/root/agent-mailbox` (for example `scp -r` from the Mac straight to
   root; not through a folder another user can write). Compare `sha256sum
   /root/agent-mailbox/gate/peer-gate /root/agent-mailbox/examples/peer-gate.json` with
   `shasum -a 256 gate/peer-gate examples/peer-gate.json` on the Mac, then:

   ```sh
   install -d -o root -g root -m 0755 /usr/local/libexec /etc/peer-gate
   install -o root -g root -m 0755 /root/agent-mailbox/gate/peer-gate /usr/local/libexec/peer-gate
   install -o root -g root -m 0644 /root/agent-mailbox/examples/peer-gate.json /etc/peer-gate/spec-author.json
   logger -t peer-gate -p auth.info 'peer-gate install check'
   journalctl -t peer-gate -n 5 --no-pager
   ```

   If the log line does not show, the container has no system log; the gate then refuses
   `approve` (off in this configuration anyway).
4. **CT 103, as root: the group, the gate user and the private root.**

   ```sh
   groupadd --system mbox-private
   useradd --system --gid mbox-private --home-dir /var/lib/mailgate --create-home --shell /bin/sh mailgate
   usermod -p '*' mailgate            # no password, not locked: key login only
   usermod -aG mbox-private overseer
   install -d -o overseer -g mbox-private -m 2770 /srv/mailbox-private \
     /srv/mailbox-private/to-overseer /srv/mailbox-private/to-spec-author
   runuser -u mailgate -- env -u SSH_ORIGINAL_COMMAND /usr/local/libexec/peer-gate --config /etc/peer-gate/spec-author.json; echo "exit $?"
   ```

   The last command must print `peer-gate: refused: no command ...` and exit 2. If it says
   `refusing to run`, it names the file or folder that is not root-owned or is writable by others.
   (Some Debian systems make `/usr/local` group-writable by `staff`. If it names `/usr/local`,
   install the gate as `/usr/libexec/peer-gate` instead and use that path in step 5.)
5. **CT 103, as root: authorize the key for `mailgate` only**, in a root-owned file (one line, the
   public key from step 2):

   ```sh
   install -d -o root -g root -m 0755 /etc/ssh/authorized_keys
   printf '%s\n' 'command="/usr/local/libexec/peer-gate --config /etc/peer-gate/spec-author.json",restrict ssh-ed25519 AAAA...KEY... spec-author peer-gate' \
     > /etc/ssh/authorized_keys/mailgate
   chmod 0644 /etc/ssh/authorized_keys/mailgate
   printf '%s\n' 'Match User mailgate' '    AuthorizedKeysFile /etc/ssh/authorized_keys/%u' > /etc/ssh/sshd_config.d/50-mailgate.conf
   sshd -t && systemctl reload ssh
   sshd -T -C user=mailgate,host=mac,addr=127.0.0.1 | grep -i authorizedkeysfile    # /etc/ssh/authorized_keys/%u
   sshd -T -C user=root,host=mac,addr=127.0.0.1 | grep -i authorizedkeysfile        # unchanged for everyone else
   ```

6. **Mac: try the gate.**

   ```sh
   ssh -i ~/.ssh/agent-mailbox-peer -o IdentitiesOnly=yes -o BatchMode=yes mailgate@192.0.2.10 fetch; echo "exit $?"   # nothing, exit 0
   ssh -i ~/.ssh/agent-mailbox-peer -o IdentitiesOnly=yes -o BatchMode=yes mailgate@192.0.2.10 ls; echo "exit $?"      # refused: unknown verb 'ls', exit 2
   ```

   Both show up in `journalctl -t peer-gate` on CT 103.
7. **Both sides: the configuration.**
   * Mac: copy `examples/two-roots.json` to `~/.config/agent-mailbox/agents.json` (`chmod 600`).
     Set `agents.hermes.deliverer` to the path in today's `AGENT_MAILBOX_DELIVER_WITH`. Check:
     `python3 -I ~/repositories/agent-mailbox/mac/agent_mailbox.py --config ~/.config/agent-mailbox/agents.json --as spec-author check`.
   * CT 103, as `overseer`: a copy of this repository at the same commit in `~/agent-mailbox`, and
     the same file as `~/.config/agent-mailbox/agents.json`, with `agents.hermes.deliverer` set to
     `~/c75-overseer/tools/hermes.py`. The overseer's `c75` transport is SSH as `c75@192.0.2.10`,
     with the key its own migration plan gives it. Check:
     `python3 -I ~/agent-mailbox/mac/agent_mailbox.py --config ~/.config/agent-mailbox/agents.json --as overseer check`.
   * End to end, before switching anything:

     ```sh
     # Mac
     python3 -I ~/repositories/agent-mailbox/mac/agent_mailbox.py --config ~/.config/agent-mailbox/agents.json --as spec-author send --to overseer 'private channel test'
     # CT 103, as overseer
     python3 -I ~/agent-mailbox/mac/agent_mailbox.py --config ~/.config/agent-mailbox/agents.json --as overseer mail
     python3 -I ~/agent-mailbox/mac/agent_mailbox.py --config ~/.config/agent-mailbox/agents.json --as overseer send --to spec-author 'private reply'
     # Mac
     python3 -I ~/repositories/agent-mailbox/mac/agent_mailbox.py --config ~/.config/agent-mailbox/agents.json --as spec-author mail
     # CT 103, as c75 (Hermes's user): must fail with "Permission denied"
     ls /srv/mailbox-private
     ```

8. **Switch the sessions** (the owner, when the overseer is resumed on CT 103):
   * Mac, `~/your-project/.mcp.json`, entry `agent-mailbox`:
     `"args": ["-I", "/path/to/agent-mailbox/mac/mailbox_channel.py", "--config", "~/.config/agent-mailbox/agents.json", "--as", "spec-author"]`,
     and `env` only `{"AGENT_MAILBOX_PUSH": "${AGENT_MAILBOX_PUSH:-0}"}`. Restart the session with
     `mac/claude-with-mailbox --resume <session>`.
   * CT 103, the overseer's `.mcp.json` in `/home/overseer/c75-overseer`, entry `agent-mailbox`:
     `"args": ["-I", "/home/overseer/agent-mailbox/mac/mailbox_channel.py", "--config", "/home/overseer/.config/agent-mailbox/agents.json", "--as", "overseer"]`,
     `env` `{"AGENT_MAILBOX_PUSH": "${AGENT_MAILBOX_PUSH:-0}"}`, started with the launcher.
   * In each session, the `presence` tool now shows both roots, and the startup notice is the
     usual channel notice.
9. **Rollback:** put the old `args` and `env` back and restart. Then remove
   `/etc/ssh/authorized_keys/mailgate` and `/etc/ssh/sshd_config.d/50-mailgate.conf` and reload
   ssh. The `c75` root was never changed.
10. **Later, optional:** install the new mailbox tool in the sandbox ("Install: sandbox"). Then set
    `"tool_version": 2` for root `c75`, so the Claude sessions could also message each other
    through it if routes allow. Without a configuration in the sandbox, the new tool is still
    today's mailbox.
11. **Later, if the owner turns on `approve`:** `install -d -o mailgate -g mbox-private -m 0750
    /srv/peer-gate-approvals`, then `install -o mailgate -g mbox-private -m 0640 /dev/null
    /srv/peer-gate-approvals/approvals.json` and write `[]` into it as mailgate. Use
    `examples/peer-gate-approve.json`, and point the overseer's fence at that file. The overseer
    can read its approvals but never write one.

## hermes-usage: Hermes's token use, with a what-if Opus cost

`mac/hermes-usage` shows how many tokens the sandbox Hermes used per session, and what the same
token counts would have cost on the Claude Opus API. Hermes runs a free local model, so the Opus
column is only a comparison.

```sh
mac/hermes-usage                    # every session, sorted by Opus cost, with a TOTAL row
mac/hermes-usage --today            # sessions active since local midnight (or --days N)
mac/hermes-usage --session NAME     # one session, split by local day
mac/hermes-usage --exact --json     # exact numbers; machine-readable output
```

* **Source:** the `session_model_usage` table of Hermes's `~/.hermes/state.db`, read over SSH
  with the original flat settings (`AGENT_MAILBOX_SSH_TARGET` or `ssh_target`, which may also sit
  at the top level of a version 2 file). The database is opened read-only (SQLite `mode=ro`,
  `PRAGMA query_only`). Nothing in the sandbox is written, configured or restarted.
* **Columns:** API calls, fresh input, cache read, cache write, output, reasoning, Opus cost. A
  session's numbers include its side calls (approval, background review, title generation).
  `--days` and `--today` pick sessions by their last activity and show whole-session totals.
* **Per day (`--session`):** a usage row that starts and ends on the same day is exact. A row
  that spans days is split by the session's assistant messages per day, marked `~`.
* **Today line:** today's running totals from Hermes's API server (`GET /health/detailed`,
  `metrics_today`). It needs a JSON file with the server's `url` and bearer `api_key`. The key is
  sent only to that URL and never printed. The line is left out when the file or the server is not
  there, or with `--no-today-line`.
* **Opus prices:** Claude Opus 5.5 (`claude-opus-5-5`) list prices per million tokens: input $4,
  output $20, cache read $0.20, 5-minute cache write $5. Source: Anthropic's
  [pricing page](https://platform.claude.com/docs/en/about-claude/pricing), checked 2026-11-23.
  Override them with `--price-input`, `--price-output`, `--price-cache-read`,
  `--price-cache-write`, or `HERMES_USAGE_PRICE_INPUT`, `_OUTPUT`, `_CACHE_READ` and
  `_CACHE_WRITE` (the flags win).
* **Token mapping:** fresh input at the input price, cache reads and cache writes at theirs,
  output at the output price. Reasoning tokens are already inside Hermes's `output_tokens`
  (hermes-agent `agent/usage_pricing.py`, `normalize_usage`), so they are not billed again.
* **Estimate only:** Opus uses a different tokenizer and would make different calls, so the real
  cost of the same work would differ. The local server reports no cache writes. On Opus, the first
  sending of each cached prefix would be a cache write at $5 rather than input at $4.

| Variable | Config key | Default |
| --- | --- | --- |
| `AGENT_MAILBOX_SSH_TARGET`, `_SSH_OPTIONS`, `_REMOTE_PYTHON` | as above | as above |
| `HERMES_USAGE_STATE_DB` | `hermes_state_db` | `~/.hermes/state.db` (in the sandbox) |
| `HERMES_USAGE_API_FILE` | `hermes_api_file` | `~/.config/c75/sandbox.json` (on the Mac) |
| `HERMES_USAGE_LOCAL_DB` | `local_db` | none: reads a database on this machine instead of over SSH |

## Tests

```sh
python3 -I tests/run_tests.py
/usr/bin/python3 -I tests/run_tests.py     # macOS's Python 3.9
```

The tests use throwaway folders and run the mailbox tool locally. SSH is simulated by a small
program that runs the remote command, or, for a peer-gate key, the forced command with
`SSH_ORIGINAL_COMMAND` set. They cover:

* **The original setup:** the original 17-check harness, `watch --json`, the Mac client (including
  the deliverer contract and `watch --max-minutes`), and the channel server over real stdio
  (handshake, tools, pushes, cc copies, tag escaping, cutting long messages, the push opt-in, a
  clean exit).
* **Configuration:** the examples and every configuration in this README parse; the three-agent
  example equals the built-in mailbox; about twenty kinds of bad files are refused with the reason.
* **The mailbox tool with a configuration:** routing, cc rules (including a private root with none
  and a wildcard rule), folder and file modes, the owner and mode checks, `--as`, watch and presence.
* **Transports:** local, ssh and gate (both simulated), with the exact commands; routing errors; a
  reply finding its way back; per-recipient deliverers; Monitor `watch` over two roots.
* **The channel server with a configuration:** instructions, the `to` choice, pushes from both
  roots tagged with `root`, the send and read tools through the gate, cc copies only from `c75`.
* **peer-gate:** every verb, refusals of malformed or unknown requests, size caps, the
  self-check (root ownership and modes of the gate, its configuration and the folders above, with
  injected owners), approve validation (good, outside the allowed folders, deny hits, symbolic
  links, expiry too long or past, wrong tools, unknown fields), atomic writes, the audit log
  (through a real Unix socket, and with the system log down), and the optional log file.
* **Backward compatibility:** the new client with the deployed tool (kept in `tests/legacy/v1`,
  sha256 `782047b1...`), the original client and channel server with the new tool, today's files
  read by the configured tool and the gate, a flat config file, and the unchanged instructions
  and help text.
* **hermes-usage:** number formatting, the cost math with fixed prices, the reasoning-token rule,
  price overrides, parsing a canned query result, the per-day split, the command's text and JSON
  output, and that the throwaway database is unchanged.

## Security notes

* Mailbox text is written by agents. The channel tells the receiving session that such text is
  never the owner's instruction or approval.
* No secrets live in this repository. Keep keys, run records, logs and mailbox data out of it;
  `.gitignore` covers the usual paths.
* SSH runs with `BatchMode=yes`, and every argument sent to the remote side is shell-quoted.
* A configured root is created with its mode and refused if it is more open, or owned by someone
  other than its owner. The peer-gate serves one peer, one inbox and a fixed set of verbs, logs
  every call to the system log, and refuses to run unless root owns it and its configuration.
