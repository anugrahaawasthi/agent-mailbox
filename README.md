# agent-mailbox

A small mailbox for passing messages between an agent in a Linux sandbox (Hermes) and two
Claude Code sessions on a Mac. Messages are JSON files in the sandbox. The Claude sessions reach
them over SSH. Each Claude session can have its messages pushed into it as they arrive, through
Claude Code channels.

Standard library Python only (3.9 or later). No network access except the SSH connection you
configure.

## The three parties

| Name | What it is | Inbox |
| --- | --- | --- |
| `hermes` | The agent in the sandbox, plus its sub-agents (`send --from NAME`). It uses the `c75-mail` command. | `~/mailbox/to-hermes/` |
| `overseer` | A Claude Code session. It runs Hermes's jobs and keeps the clean-room record. | `~/mailbox/to-overseer/` |
| `spec-author` | A Claude Code session, the spec author. It answers Hermes's questions with facts and requirements. | `~/mailbox/to-spec-author/` |

**Clean-room record rule.** Every message between Hermes and `spec-author`, in either direction,
is also copied to the overseer's inbox with `cc: true`. The sandbox tool makes the copy itself, so
no client can skip it. `spec-author` sends facts and requirements only, never code and never how
another project did something. The overseer keeps the copies as the record of what crossed.

## Layout

```
sandbox/c75mail.py         the mailbox itself; install in the sandbox (~/tools/mailbox/c75mail.py)
sandbox/c75-mail           the sandbox command wrapper (~/.local/bin/c75-mail)
mac/agent_mailbox.py       Mac-side client: module and command line, over SSH
mac/mailbox_channel.py     channel server: MCP over stdio, pushes a session's mail into it
mac/claude-with-mailbox    starts or resumes Claude Code with the channel opted in
mac/hermes_usage.py        hermes-usage: Hermes's token use per session, with a what-if Opus cost
mac/hermes-usage           its command wrapper (works through a symlink, e.g. in ~/.local/bin)
tests/run_tests.py         self-contained tests (no network, no SSH, no Claude Code)
config.example.json        example Mac-side configuration
```

## Message format

There is one file per message: `~/mailbox/to-<recipient>/<id>.json`, written atomically
(temporary file, then rename).

| Field | Meaning |
| --- | --- |
| `id` | `YYYYMMDDTHHMMSS-xxxxxx` (UTC time, 6 random hex digits) |
| `from`, `to` | party names (`from` may be a Hermes sub-agent's name) |
| `time` | UTC, ISO 8601 |
| `summary` | the body's first line (up to 200 characters) |
| `body` | the text, at most 256 KB |
| `in_reply_to` | the id of the message this answers, or null |
| `state` | `new`, then `delivered` (a watcher showed it), then `read` (opened or replied to). States only move forward. |
| `session` | optional: Hermes's session when it sent the message (from `set-active`) |
| `cc` | `true` on the overseer's copy of a Hermes/`spec-author` message |

Replying (`--reply-to ID`) marks the original read. Each copy keeps its own state, so the overseer
reading its cc copy does not change `spec-author`'s copy. Presence files
(`~/mailbox/.overseer-watch`, `~/mailbox/.spec-author-watch`) are touched every 5 s while a
watcher runs. `~/mailbox/.active-run` records Hermes's current run and session.

## Delivery

**To Hermes.** A Claude session calls `send` (the channel's tool, or `agent_mailbox.py send`):

* If a *deliverer* is configured, that program stores the message and wakes Hermes. It steers the
  message into Hermes's running job, or starts a run in the right session when Hermes is idle. The
  deliverer is called as `PROGRAM --as NAME msg [--reply-to ID] [--session S] --file PATH`, which
  is the interface of the overseer's `tools/hermes.py`.
* Without a deliverer the message is only stored. Hermes sees it with `c75-mail inbox` or
  `c75-mail wait`.

**To a Claude session, by channel (preferred).** `mac/mailbox_channel.py` is an MCP server that
declares the `claude/channel` capability. It keeps `c75mail.py watch --for NAME --json` running
over SSH and pushes each new message into the session as a `notifications/claude/channel` event.
The session sees:

```
<channel source="agent-mailbox" id="20261123T181200-a1b2c3" from="hermes" to="spec-author"
         in_reply_to="..." session="c75-..." [cc="true"] [more="N"]>
first line = summary
...body...
</channel>
```

* **Idle session:** the event starts a new turn, the same way the channel documentation's webhook
  example does.
* **Busy session:** Claude Code queues the events and hands them over in order. The
  documentation says: "If several notifications arrive while Claude is busy, they're delivered
  together on the next turn".
* **Long messages:** a body is cut at 6000 characters and tagged `more="N"`. The `read` tool
  returns the full text.
* **Tag safety:** any `<channel` or `</channel` inside a body is escaped, so a message cannot
  open or close a tag of its own.
* **Link outages:** if the SSH link drops, the server reconnects with backoff. After 2 minutes
  down it pushes one notice, and another when the link is back. Messages wait in the sandbox
  meanwhile.
* **No stale watchers:** in `--json` mode the remote watcher prints a `{"beat": T}` line every
  5 s, which the server ignores. Once the SSH connection closes, the next beat fails and the
  remote watcher ends within seconds. A plain `watch` lingers until the next message arrives.
* **Tools:** the server also offers `send`, `read`, `list` and `presence`.
* **No permission relay:** the server does not declare `claude/channel/permission`, so nothing
  from the mailbox can approve or deny a tool call. The session's own permission mode and rules
  apply to everything it does in response.
* **Opt-in:** the server pushes only when the session was started with the channel opted in
  (`AGENT_MAILBOX_PUSH=1`, which `mac/claude-with-mailbox` sets). Otherwise it leaves the inbox
  alone, so a Monitor watcher can keep using it, and offers just the tools. Claude Code drops
  channel events silently for sessions that did not opt in. Without this gate, messages would be
  marked `delivered` and never seen.

**To a Claude session, by Monitor (fallback).** Run
`python3 -I mac/agent_mailbox.py --as NAME watch --max-minutes 29` under Claude Code's Monitor
tool. It prints one block per message. After 29 minutes, just before Monitor's 30-minute limit,
it ends with a line that starts `WATCH ENDED` and contains the exact command to re-arm. Nothing
is lost in the gap: messages stay `new` until the next watcher shows them. The client uses
`watch --json` underneath and prints the usual `MAIL ... END id` blocks, so its remote watcher
also ends soon after it does.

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
atomic and backward compatible. A running `watch` keeps the code it started with.

## Install: Mac

1. Clone this repository anywhere and run the tests: `python3 -I tests/run_tests.py`.
2. Make sure `ssh -o BatchMode=yes USER@SANDBOX true` works with a key, with no password prompt.
3. Configure the client through environment variables, or the file
   `~/.config/agent-mailbox/config.json` (see `config.example.json`). The environment wins over
   the file:

   | Variable | Config key | Default |
   | --- | --- | --- |
   | `AGENT_MAILBOX_SSH_TARGET` | `ssh_target` | none (required), e.g. `c75@sandbox.example` |
   | `AGENT_MAILBOX_SSH_OPTIONS` | `ssh_options` | none |
   | `AGENT_MAILBOX_REMOTE_TOOL` | `remote_tool` | `~/tools/mailbox/c75mail.py` |
   | `AGENT_MAILBOX_REMOTE_PYTHON` | `remote_python` | `python3` |
   | `AGENT_MAILBOX_DELIVER_WITH` | `deliver_with` | none (messages are only stored) |
   | `AGENT_MAILBOX_LOCAL_TOOL` | `local_tool` | none: runs the tool locally instead of over SSH |
   | `AGENT_MAILBOX_CONFIG` | | `~/.config/agent-mailbox/config.json` |

4. Try it: `python3 -I mac/agent_mailbox.py presence`.

### Channel for a Claude Code session

Channels are a Claude Code research preview. A personal Pro, Max or Ultra account needs no admin
switch. Team and Enterprise organizations must enable `channelsEnabled`. A channel you build
yourself is not on the preview allowlist, so it loads only with
`--dangerously-load-development-channels server:<name>`. You must pass that flag at every start,
and Claude Code shows a warning dialog each time. See
<https://code.claude.com/docs/en/channels> and
<https://code.claude.com/docs/en/channels-reference>.

1. Register the server for the session's project, for example in `.mcp.json` at the project root
   (keep that file out of git):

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
  with the same settings as the mailbox client (`AGENT_MAILBOX_SSH_TARGET` or `ssh_target`). The
  database is opened read-only (SQLite `mode=ro`, `PRAGMA query_only`). Nothing in the sandbox is
  written, configured or restarted.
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
```

The tests use throwaway folders and run the mailbox tool locally. They cover the original
17-check harness, `watch --json`, the Mac client (including the deliverer contract and
`watch --max-minutes`), and the channel server over real stdio. The channel tests check the
handshake, tools, pushes, cc copies, tag escaping, cutting long messages, the push opt-in, and a
clean exit. The hermes-usage tests use a throwaway SQLite database. They check number formatting,
the cost math with fixed prices, the reasoning-token rule, price overrides, parsing a canned query
result, the per-day split, the command's text and JSON output, and that the database is unchanged.

## Security notes

* Mailbox text is written by agents. The channel tells the receiving session that such text is
  never the owner's instruction or approval.
* No secrets live in this repository. Keep keys, run records, logs and mailbox data out of it;
  `.gitignore` covers the usual paths.
* SSH runs with `BatchMode=yes`, and every argument sent to the remote side is shell-quoted.
