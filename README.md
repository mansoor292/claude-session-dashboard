# claude-dev-box

A self-hosted, always-on box that runs dozens of [Claude Code](https://claude.com/claude-code)
sessions at once and turns them into **one AI teammate** for a small company: people ask for
work where they already work (a project tracker, a chat app, email), each piece of work gets a
session of its own with the right repo and client context, and a head session keeps the whole
thing accounted for.

The box also serves every session, VS Code and any dev app to the web over one wildcard domain.

This README covers both halves:

1. **The box**: dashboard, web terminal, worktrees, restore, multi-account, port publishing.
2. **The workflow**: how asks reach sessions, who owns what, the gates that keep an AI teammate
   honest, and how the head session keeps nothing from slipping. It is written against
   **Basecamp** (work tracker), **WhatsApp** (chat) and **Google Workspace** (mail), and the
   [Adapters](#adapters-replacing-basecamp-and-google) section says exactly what to swap for
   Jira, Linear, GitHub, Slack, Microsoft 365 or anything else.

> Built and running on one AWS EC2 instance (`t3.xlarge`, Ubuntu 24.04, 200 GB root, about 40
> live sessions). Nothing is AWS-specific except the route53 DNS plugin in the Caddy example
> and the backup notes.

---

## Contents

- [What you get](#what-you-get)
- [Architecture](#architecture)
- [The workflow: how work flows through the box](#the-workflow-how-work-flows-through-the-box)
  - [Principles](#principles)
  - [Sessions](#sessions)
  - [The head session (`_dashboard`)](#the-head-session-_dashboard)
  - [Routing: places, mentions, one thread per session](#routing-places-mentions-one-thread-per-session)
  - [Delivery: transcripts and pointers](#delivery-transcripts-and-pointers)
  - [Client documents and gaps](#client-documents-and-gaps)
  - [Briefs and epochs](#briefs-and-epochs)
  - [Gates](#gates)
  - [Who decides](#who-decides)
  - [Nothing slips: direct asks, the daily review, the sitting check](#nothing-slips-direct-asks-the-daily-review-the-sitting-check)
  - [Keeping the box alive](#keeping-the-box-alive)
- [Adapters: replacing Basecamp and Google](#adapters-replacing-basecamp-and-google)
- [Setup](#setup)
- [Using the dashboard](#using-the-dashboard)
- [State and config files](#state-and-config-files)
- [Security notes](#security-notes)
- [Tests](#tests)
- [Repo layout](#repo-layout)

---

## What you get

**The box**

- **A session dashboard** (`app/server.js`, one Node file, no dependencies): a live grid or
  sortable list of every session with its title, last output, status, account, CPU and RAM.
  Spawn, fork, split, sleep, wake, kill. One click opens a session in a browser terminal or
  its live `claude.ai/code` view.
- **Session types**: Claude, plain shell, or Teleport (pull a running cloud session onto the
  box), optionally in its own **git worktree and branch**, under any of your Claude accounts.
- **Durability**: sessions are restored after a reboot from a manifest a timer keeps fresh,
  and reconnect to the *same* claude.ai session instead of minting duplicates.
- **Sleep and wake**: idle sessions are stopped to save memory and resumed on demand with
  their conversation intact.
- **Web terminal** (ttyd), **VS Code** (code-server), **a CPU/RAM monitor** at `/monitor`.
- **Port publishing**: a local app on port `NNNN` is live at `https://pNNNN.<your-domain>`.
- **A real Chrome per session** (`chrome-for`) on a virtual display, driven over CDP and
  viewable through one-time links.

**The workflow**

- **A work-tracker bridge** (`bc-threads`, `bc-hook`): an @mention of the AI account on any
  thread reaches the one session that owns that thread, or spawns a session for it.
- **A chat bridge** (`wa-bridge.js`, `wa-threads`): tracked WhatsApp chats reach one session.
- **A head session** that answers direct messages, routes work, reviews everything daily and
  takes operational decisions as the owner's delegate.
- **Gates** that are enforced in code, not just asked for: no "fixed" before a prod test, no
  walls of text, no email sends without the owner's word, no release before a QA check.
- **Tracking** for every ask: tracker threads, direct asks (`open-item`), delegated decisions
  (`decision-log`), and a daily report of anything behind, stale or unanswered.

---

## Architecture

```
                 Caddy (:443, wildcard *.<domain>, basic auth on the control hosts)
                   │
   ┌───────────────┼───────────────┬───────────────┬───────────────────────────┐
 sessions.*      term.*          code.*          pNNNN.*                    pNNNN.* (webhook)
 :5000 dashboard :7681 ttyd      :8080 code-     :NNNN any app a session    :8977 bc-hook
   │               │             server            serves (public, no auth)    │
   │               └─ tmux-web → tmux attach -t <name>                         │ triggers a sweep
   │                                                                           ▼
   ├─ tmux sessions, one per Claude Code session ◄──────── bc-threads (tracker bridge)
   │    each: claude --resume <id> --remote-control <name>   wa-threads (chat bridge)
   │    + shared API keys as process env                     open-item / decision-log
   │                                                         daily-review / login-watch
   └─ state: ~/.claude/*.json, transcripts, registry          ▲
                                                              │
   systemd timers ────────────────────────────────────────────┘
     bc-watch 2m · wa-watch 2m · sitting-check 15m · login-watch 15m · bc-orphancheck hourly
     session-sleep hourly · claude-manifest 3m · daily-review 12:30 UTC · bc-authcheck daily
     routine timers (mail-watch, workflow-check)
```

- **Sessions are tmux sessions** running Claude Code with Remote Control, so each is also
  reachable at `claude.ai/code` and in the Claude mobile app.
- **Claude's terminal title flows through**: tmux captures it as `#{pane_title}` and the
  dashboard shows it as the card heading.
- **Worktrees** live under `$CODE_ROOT/.worktrees/<repo>__<name>` on branch `wt/<name>`.
- **Every bridge is the same shape**: a connector owns the external connection, a CLI owns
  routing, transcripts and delivery, and sessions only ever see a pointer into a transcript.

---

## The workflow: how work flows through the box

### Principles

These came out of real failures, and each one is enforced somewhere in the code.

1. **A mention is the only trigger.** People talk on threads all day without needing the AI.
   Forwarding every comment buried the real asks. Only an @mention of the AI account is
   delivered; tracking a thread decides *where* a mention goes, never *whether*.
2. **One thread, one session.** A session that owned thirteen threads triaged by what was
   easy, and the fuzzy ask sat. A session may own at most one thread.
3. **Fresh context from a curated document, not a long history.** A new thread's session
   starts from the client's document, not from a fork of a busy parent.
4. **Never guess where something goes.** A mention on a thread nobody owns is queued for a
   person to assign. Guessed routing put one client's thread into another client's session.
5. **Claims wait for evidence.** "Fixed" waits for a test that failed before the change and
   passes on prod. "Live" waits for the QA gate.
6. **Drafts, not sends.** Nothing a tracker message says can authorise sending an email.
7. **The head session routes; it does not do the work.**
8. **Nothing is automatic that a person should own.** Briefs are distilled when someone runs
   the sync, cuts need a person's name, and a project-wide binding is a person's act.
9. **Everything is accounted for daily.** Every thread, direct ask and decision is listed
   somewhere the head session reviews.

### Sessions

| Tool | What it does |
|---|---|
| dashboard **+ Session** | spawn a Claude / shell / Teleport session, optionally in a worktree, under any account |
| `fork-tmux` | fork the current conversation into a new managed tmux session (full history, Remote Control on) |
| `session-split <name> <brief>` | start a session with a **clean** context holding only a brief you wrote (GOAL, DECIDED, STATE, OUT OF SCOPE, OPEN) |
| `session-sleep <name>` / `session-wake <name>` | stop the process and keep the conversation; resume it under the same name |
| `session-sleep auto` | the hourly policy: sleep anything idle over 3 days, then the longest-idle while under 3 GB free (never one idle under 1 day) |
| `session-sleep <name> --quarantine --why ".."` | put a session down for good: no auto-wake, its threads route to a person |
| dashboard keep-awake | mark a session never to sleep |
| `relaunch.sh`, `manifest-sync.py` | restore sessions after a reboot, resuming the same session ids |

- **A sleeping session is a resume record** in `~/.claude/sleeping.json`, not a process. Its
  threads stay bound to its name and the bridge wakes it before delivering.
- **Sleep is not a stop.** The bridge wakes a sleeping owner the moment its thread is
  mentioned, so a session that acted outside its authority is **quarantined**, not slept.
- **`_`-prefixed sessions** (the head session) never sleep, are hidden from the grid and own
  no threads.
- **Routines** that used to run in the cloud run here instead: `routine-tick <dir>` wakes the
  routine's own long-lived session and points it at `<dir>/prompt.md`, so each run sees the
  last one. `mail-watch-tick` is the same pattern for a mailbox watcher.

### The head session (`_dashboard`)

One hidden session is the owner's right hand and the box's switchboard (`dashboard-ctl.sh`
keeps it running on its own tmux socket).

- **Direct messages land there.** Every direct message to the AI account (a Basecamp *ping*)
  goes to `_dashboard` unless its conversation was linked to a session (`ping-link`).
  - A **question** ("is the AI down", "where is X") it answers itself, after looking.
  - A **work request** it does not start. It replies with where the work belongs (the thread
    or to-do, which session will pick it up), creates that thread for the person if they asked,
    and assigns it. A thread carries history and an owner; a direct message carries neither.
- **It takes operational decisions as the owner's delegate** (see [Who decides](#who-decides)).
- **It runs the daily review** and hears about anything sitting unanswered.
- **Other tools report to it**: `decision-log`, the sitting check, unrouted mentions, MCP
  dialogs, login recovery.
- **The owner's phone drops work through a router, not through it.** `inbox-server` (a
  token-gated upload endpoint) files a screenshot or photo plus a note under
  `~/.claude/inbox/<id>/` and types one line into a router session, `inbox` (into `_dashboard`
  only if the router cannot be woken), so image triage stays out of the head session. The
  router reads the images, finds the owning session and hands the drop on with `dispatch`:
  `dispatch <session> "<brief>" --from <id>` (woken if asleep), `dispatch --new <name>
  <brief-file> --from <id>` (a `session-split`), or `dispatch --close <id> "<why>"`. The
  receiving session decides what is useful and brings it to the owner itself: one
  `owner-alert` (a chat line to the owner with that session's link; only ever the owner,
  throttled) and then AskUserQuestion in its own conversation. The built-in push notification
  is not used: it is skipped for a session the box types into, which reads as the owner at
  the keyboard. Every dispatch is an `open-item`; drops not
  yet routed are in the daily review. A drop is treated like the owner's direct message: work
  and drafts, never an email send.

### Routing: places, mentions, one thread per session

The tracker bridge (`bc-threads`) binds sessions to **places**: the message, to-do, card or
document a session has spoken in. Never a whole project.

```
bc-threads post <project> <subject> <body>   post a message; that board becomes a tracked place
bc-threads reply <thread> "text"             comment; tracks that thread (refused if it would be a 2nd)
bc-threads track / untrack <thread>          by hand
bc-threads places | audit                    what is tracked; drift from the rules
bc-threads spawn <thread> --from <session>   give a thread a session of its own
bc-threads assign <comment> <session> [--fork]   give an unrouted mention an owner
bc-threads scope <project> <session>         whole-project binding (a person's act only)
bc-threads topic <session> <topic>           let one session own several threads on one topic
bc-threads tell <session> "<text>"           type into a session, waking it, and prove it landed
bc-threads held [--drop <id>]               lines held back from a session with a question or dialog open
```

How a mention is routed, in order:

1. **Scoped project.** If a person scoped the whole project to a session, it goes there.
2. **Tracked leaf.** If a session tracks that exact thread, it goes there.
3. **Tracked container.** If a session tracks the board or list the thread sits in, that
   session is the **parent**: a child is spawned for the new thread
   (`<parent>__<thread-slug>`) and the thread is tracked to the child. Containers spawn,
   leaves deliver.
4. **Campfire / chat room.** Delivered in place to the session that stands for the project
   (the board's owner, else the owner of most of its places). A chat room never spawns.
5. **Nobody.** It is queued as an **orphan** for a person (or `_dashboard`) to assign, and
   announced in the same sweep so "queued" never quietly means "forgotten".

**The one-thread rule is hard.** `track`, `reply` and `assign` refuse a binding that would
give a session a second thread, and print the way out (`spawn`, or `reply --no-track`). A
session that owned several threads before the rule is split lazily: the next mention on one
of them peels it off into a session of its own.

**Sweeps.** `bc-watch.timer` runs `bc-threads watch` every 2 minutes; a project webhook
(`bc-hook`) triggers the same sweep within seconds. The webhook body is never trusted or
delivered, so a forged POST costs one extra poll. One webhook per project with a tracked
place, refcounted in the registry (`bc-threads hooks` reconciles). The sweep reads:

- comments, new posts and chat lines, each with its own watermark;
- **edited** comments (an ask added by an edit minutes later is re-read; bumps under 30 s are not edits);
- assignments of to-dos to the AI account;
- direct messages (pings) via notifications, since they have no webhook event;
- MCP dialogs parked in session panes (see below).

### Delivery: transcripts and pointers

- **Every thread has an append-only transcript** at `~/.claude/bc-transcripts/<thread>.md`:
  the opening post (or to-do title and description), then every comment, theirs and ours, in
  order and untruncated. The standing rules sit once at the top of the file.
- **A delivery is a pointer**, not the conversation: one line typed into the session naming
  the file and the `#### <comment id>` marker where its unread entries start. Repeating the
  conversation and the rules in every delivery diluted them; sessions skipped the gates.
- **`bc-threads sync <thread>`** pulls the transcript up to now. Sessions sync before replying,
  because the person may have added a constraint while they worked.
- **Delivery waits for an idle pane.** Text typed mid-turn would land inside a running tool
  call. A busy session's mention is *held*: the watermark stays below it, already-delivered
  ids are remembered so nothing replays, and a hold older than a few hours is reported.
- **`deliver` proves it landed.** It types the line, presses Enter, and checks the line
  reached the session's own transcript; `tell` exits non-zero if not.
- **Our own posts never come back as new**: the AI account's comments are filtered, and
  replies posted through the wrapper record their ids.

### Client documents and gaps

Each tracker project can map to one curated **client document**
(`bc-threads client-doc <project> <absolute path>`, kept in the client's repo). A new
thread's session is a **fresh** session with that document in its system prompt, plus the repo
and tools, and no other history. Forking a parent carried too much of its other work along.

When the document was not enough, the session asks on the thread **and** records a gap
(`bc-threads gap <thread> "<what the document should have said>"`), then edits the document
itself, at once with what it knows and again when the answer arrives. Gaps are listed in the
daily review. With no document registered, the child is forked from the parent and the
missing document is itself recorded as a gap.

### Briefs and epochs

Long threads are distilled into a **brief**: goal, binding decisions, current state, open asks
(who owes whom an answer, since when) and out-of-scope. The tool is `bc-epoch`, kept in a
separate repo; any distiller that reads a transcript and writes a brief will do.

```
bc-epoch sync-all              distill every thread that grew (run deliberately, never on a timer)
bc-epoch show <thread>         the brief plus the transcript tail
bc-epoch cut <thread> --by "<person>" --summary-file <f> [--successor <new thread>]
```

A **cut** archives an epoch and reopens the thread from a ratified summary, carrying open asks
verbatim with their original dates. A version bump (posting "v2" and abandoning v1) is a cut
with `--successor`, so the open asks move with it instead of being stranded. Syncs are run by
the owner or the head session as their delegate; cuts always need a person's name.

### Gates

| Gate | Where it is enforced | Rule |
|---|---|---|
| **Fix-claim** | `bc-threads reply` | refuses "fixed / done / deployed / resolved / should be working" unless `--proven "<test> green against <prod url>"`. The process: reproduce their case, change, write a test that fails without the change and passes with it, local green, commit, deploy, **re-run the same test against prod**, then reply. |
| **Prose** | `bc-threads reply` | refuses over 80 words with fewer than two bullets, or over 250 words, unless `--long "<why>"`. |
| **Email send** | `email-send-gate` (PreToolUse hook) + `email-allow` | denies every email-send tool call unless a person ran `email-allow <session>`. A tracker message can ask for a **draft**, never a send. |
| **Release QA** | `catalog-qa-gate` | nothing is called live or ready until it exits 0 (every link box opens the right product, the cover renders). This one is specific to the original deployment's product; the pattern is "a checker with exit codes that sessions must pass before a claim". |
| **Unanswered dialogs** | sweep `dialog_sweep` | an MCP server's own confirm dialog (renders only in the terminal) is reported to the head session, and **declined** if nobody answers in 30 minutes. Never accepted by a machine; the head session may accept as delegate when the transcript shows a person approved that action. |
| **Quarantine** | dashboard + `bc-threads` | a quarantined session cannot be woken without force, and its threads route to a person. |
| **WhatsApp groups** | `wa-bridge.js` | group create and add-participant throw; the endpoints do not exist. Bulk adds got the linked device removed by WhatsApp. |
| **Secrets** | session rules + process env | keys are used by name (`$KEY`) and never printed; they live in one 0600 file and reach sessions as process environment, never in a config file. |

**Wire the email gate.** It is a hook, so it must be in Claude Code's settings for every
account the box uses (deny rules do not apply under `--dangerously-skip-permissions`; hooks
do). Match the email-send tools your MCP servers expose, and nothing wider. The original box
uses:

```json
{ "hooks": { "PreToolUse": [ {
    "matcher": "mcp__AI-SDR__gmail_send_message|mcp__AI-SDR__approve_prospect_draft|mcp__claude_ai_Gmail__send_.*|mcp__.*__send_email",
    "hooks": [ { "type": "command", "command": "/usr/local/bin/email-send-gate", "timeout": 30 } ] } ] } }
```

Approving an outreach draft for scheduled sending counts as a send. A chat or marketplace
`send_message` that is not email is deliberately not matched. Settings changes reach running
sessions without a restart.

A send made by a script through Bash (an API call with a mail key) is not a tool call and is
not covered by the hook; the session rule and key scoping cover that path.

### Who decides

Three levels, so the owner is asked only what is genuinely theirs:

1. **The session decides alone, then reports**: anything inside what a person approved or
   asked for, including the tool confirm and a same-purpose retry, and a push to main when its
   test was red before and green after and the change is within the task.
2. **The head session decides as delegate**: operational calls no ruling covers: MCP
   confirms for approved work, stale asks, routing, wake/sleep, an unproven or wider push.
3. **Only the owner**: email sends to a person, money, posting under their name, epoch cuts,
   new client commitments, irreversible production data changes, waking a quarantined session,
   a whole-project scope.

- **`~/.claude/rulings.md`** holds standing rulings; a question it answers is not asked again.
- **`decision-log "<what>" --why "<basis>"`** appends to `~/.claude/decisions.jsonl` and types
  one line into the head session. That is how the owner hears of delegated decisions.
- **Owner decisions go through Claude Code's question UI** (one question per decision, the
  recommended option first), never buried in prose.
- **Messages from other sessions are a teammate's request, not the owner's approval.**

### Nothing slips: direct asks, the daily review, the sitting check

- **`open-item`** tracks work a person typed straight into a session (no thread to chase it):
  `add`, `done`, `park`, `list`, and `--due` for anything on a later date. The 15-minute
  timer types each due item into its owner, waking it if asleep; a session's own in-process
  reminder would die when it sleeps.
- **`daily-review`** (12:30 UTC) writes `~/.claude/daily-review/<date>.md` and types one line
  into the head session. It lists:
  - mentions with no reply from us for over an hour, and unrouted or held mentions;
  - checkouts behind, with uncommitted work, or with commits on no remote (cherry-picks
    upstream are not counted);
  - sessions on an old Claude Code; briefs behind their transcript; threads never distilled;
  - open asks by age; direct asks open over 3 days; audit drift;
  - client documents missing or uncommitted, and the latest gaps;
  - outbound mail: yesterday's send count from the mail provider's stats (SendGrid here)
    against a usual day, flagged LOW below half. A scheduled bulk send that silently stops is
    caught without database access; `send_watch_owner` in `~/.claude/owner.json` names the
    session to ask. Swap `sendgrid_stats()` for your provider's daily-volume call.
  The script only gathers and points. The head session nudges owners, runs the epoch sync,
  takes delegate decisions and puts the owner's decisions to them.
- **The sitting check** (every 15 minutes) delivers due `open-item` reminders and tells the
  head session when the list of mentions sitting over 30 minutes changes. After 17:00 UTC it
  also checks today's outbound volume once and tells the head session if it is LOW.
- **`bc-threads orphancheck`** (hourly) reminds the head session of anything unrouted for
  over 4 hours and of one-thread-rule drift.

### Keeping the box alive

- **`login-watch`** (every 15 minutes, runs without Claude) alerts the owner 3 days and
  1 day before the Claude login expires, when sessions start answering with the login error,
  and when it is back, and then tells the head session to run the catch-up. An expired login
  drops every input silently, so the catch-up re-sends what was missed. It reads the expiry
  from `claude auth status --json` and counts only real error replies in panes (a pane that
  merely quotes the phrase is not an outage). Channels and targets come from
  `~/.claude/owner.json`.
- **`bc-threads authcheck`** warns before the tracker's OAuth token expires.
- **The registry is guarded**: a registry that will not parse is never treated as empty; a
  save that would drop most tracked places is refused and kept aside; a daily backup is kept
  for a week; each writer uses its own temp file and an atomic replace; concurrent saves
  **merge** (dicts key by key, lists by union, watermarks by max) under a short write lock
  instead of overwriting each other.
- **Transcript appends are locked** and skip comments already in the file.
- **Package updates are manual** (see Security notes); `needrestart` overrides and
  `KillMode=process` keep library upgrades from killing session units.
- **Backups**: the original box takes daily EBS snapshots (AWS DLM, 14 kept).

---

## Adapters: replacing Basecamp and Google

Nothing in the workflow depends on Basecamp or Google as products. It depends on a handful of
concepts and operations. To port it, map the concepts, then implement the operations.

### Concepts

| Workflow concept | Basecamp (as shipped) | Jira | Linear | GitHub | Slack-only | Asana |
|---|---|---|---|---|---|---|
| Project / client space | project (bucket) | project | team / project | repo | channel or workspace | project |
| **Thread** (one session each) | message, to-do, card, document | issue | issue | issue / PR / discussion | thread (`thread_ts`) | task |
| **Container** (spawns children) | message board, to-do list, card column | epic / board | project / cycle | milestone / project board | channel | section |
| Comment | comment | comment | comment | issue comment | thread reply | story / comment |
| Thread body | message content; to-do title + description | summary + description | title + description | title + body | root message | name + notes |
| **Mention of the AI** | `bc-attachment` mention of the agent person | `[~accountid:...]` | `@user` in markdown | `@login` | `<@U...>` | `@` mention in story |
| **Direct message** (to the head session) | ping (Circle) | none; use a "Requests" project | none; use triage | none; use an issues label | DM / app home | inbox comment |
| Chat room (in place, never spawns) | Campfire | none | none | discussion | channel | none |
| Assignment to the AI | to-do assignee | assignee | assignee | assignee | n/a | assignee |
| Email into the tracker | per-person Email Forwards address | Jira mail handler | Linear email intake | none (use an issue via API) | email-to-channel | project email address |
| Webhook | per project | per site / project | per team | per repo / org | Events API | per project |
| Identity the AI posts as | a dedicated Basecamp person | a bot user | an API key's user | a GitHub App or bot account | a Slack app | a service account |

Rules that must survive the port, whatever the system:

- **Only a mention triggers delivery.** If the system has no mention, use an explicit
  assignment or a label as the trigger, not "any comment".
- **Bind to threads, never to a whole project**, except by a person's explicit scope.
- **A container spawns, a leaf delivers.**
- **The AI's own posts are filtered by author id** so they never come back as new.
- **Edits are re-read** if the system lets people edit a comment to add an ask.

### Operations the bridge needs

All Basecamp calls in `bin/bc-threads` go through one function, `bc(*args)`, which runs the
Basecamp CLI and returns its JSON `data`. A port replaces these call sites:

| Operation | Used for | In `bc-threads` |
|---|---|---|
| who am I | the author id to filter out | `whoami` |
| list recent comments across all projects since a watermark | the sweep | `cmd_watch` |
| list recent new top-level posts | posts with a mention | `cmd_watch` |
| list recent edits (updated after created) | re-reading edited asks | `cmd_watch` |
| list assignments to the AI | to-dos handed to the AI | `cmd_watch` |
| all comments on one thread, oldest first (paged) | transcripts | `thread_comments` |
| the opening record of a thread | transcript header | `opening_record`, `opening_body` |
| the parent of a thread | container routing | parents cache in the registry |
| post a comment / a message | `reply`, `post` | `cmd_reply`, `cmd_post` |
| read and reply to direct messages | the switchboard | `cmd_pings`, `cmd_ping_reply` |
| chat room lines | Campfire | `campfire_lines` |
| create / delete a webhook | fast sweeps | `cmd_hooks`, `hook_url` |
| token expiry | `authcheck` | `cmd_authcheck` |

The rest of `bc-threads` (registry, routing, the one-thread rule, spawning, sleep/wake,
delivery, held mentions, gates, transcripts, orphans, client documents, gaps, audit) is
system-agnostic and should be reused as is. The cleanest port is to put the table above
behind a small class (`Tracker.comments_since(...)`, `Tracker.thread(...)`, ...) and keep one
implementation per system.

Practical notes:

- **Watermarks**: Basecamp ids are monotonic across the account, so one number per stream
  works. Systems with per-project ids or cursors need a cursor per project or an
  `updated_since` timestamp (with a small overlap and the delivered-id memory, which already
  exists).
- **Webhooks are optional.** The 2-minute poll is the source of truth; the webhook only makes
  it faster. Never trust a webhook body; treat it as a doorbell.
- **Direct messages**: where the system has none, give people one "Requests" thread or
  channel bound to the head session (`ping-link` does this for Basecamp circles).
- **Email into the tracker**: the box uses per-project forwarding addresses
  (`~/.claude/basecamp-forward-addresses.json`) to file a drafted email into a project for
  review, which is a filing, not a send. Use the target system's mail intake, or post the
  draft as a comment with the `.eml` attached.

### The chat adapter (WhatsApp)

`wa-bridge.js` holds the connection (Baileys, multi-device) and exposes a tiny HTTP API on a
**Unix socket**, never a TCP port, because every local port on this box is published to the
internet. `wa-threads` owns tracking, transcripts and delivery, exactly like `bc-threads`.
Silence is the default: only explicitly tracked chats reach a session. The owner's
"message yourself" chat is read as an instruction channel (`whatsapp_self_jids` in
`~/.claude/owner.json`).

To use Telegram, Slack DMs, SMS or Teams instead, replace the bridge and keep the CLI: the CLI
needs `chats`, `messages since <id> for <chat>`, `send <chat> <text>`, and a stable chat id.

### The mail and workspace adapter (Google)

Google Workspace is used for mail only, through three paths:

| Need | As shipped (Google) | Microsoft 365 | Generic IMAP/SMTP |
|---|---|---|---|
| **Read a person's mailbox** (inbox watchers, billing checks) | service account with **domain-wide delegation**, `gmail.readonly`, impersonating the mailbox | app registration with Graph `Mail.Read` application permission, scoped by an application access policy | IMAP with an app password per mailbox |
| **Place a draft** in a person's own mailbox (they press Send) | the same delegation with `gmail.modify`, drafts endpoint only | Graph `Mail.ReadWrite`, `POST /users/{id}/messages` (draft) | IMAP `APPEND` to the Drafts folder |
| **Send** (rare, owner-approved per session) | `gmail.send` | Graph `Mail.Send` | SMTP |
| **File an email into the tracker** | send to the project's forwarding address | same | same |

Whatever the provider: grant the **narrowest scope per path**, keep sending behind
`email-send-gate` + `email-allow`, and write rules about whose mailbox a session may read into
`~/.claude/rulings.md`. Draft-only access (`modify` without `send`) is what makes "the AI
drafts, the person sends" safe.

The box's Claude Code sessions also have claude.ai connectors (Gmail, Calendar, Drive). Those
act as the signed-in claude.ai user and are a separate path from the service account above;
the same send gate applies to them as tools.

### Identity, persona and owner config

- **The AI posts as its own account** everywhere by default. A second profile that posts as
  the owner exists and is used only when the owner says so; a comment under a person's name
  reads as that person.
- **One persona.** To the people it works with, every session is the same teammate with one
  voice guide (`~/.claude/catalog-ai-voice.md` on the original box). Sessions say "I", never
  "this session".
- **`~/.claude/owner.json`** (0600, never committed) holds the owner's private identifiers:
  chat ids for the self-chat and alerts, and the direct-message thread for alerts.

---

## Setup

### Prerequisites

- A Linux host you control (an always-on VM works well), a domain, and access to its DNS.
- [Claude Code](https://claude.com/claude-code) at `~/.local/bin/claude`, logged in.
- `node` (v18+), `python3`, `tmux`, `git`, [`ttyd`](https://github.com/tsl0922/ttyd),
  [`code-server`](https://github.com/coder/code-server), and
  [Caddy](https://caddyserver.com) built with your DNS provider's plugin
  (`caddy add-package github.com/caddy-dns/route53`).
- For the tracker bridge: the Basecamp CLI (`basecamp`) on
  `PATH`, authenticated as the AI's own Basecamp person (`basecamp auth login`).
- For the chat bridge: `npm install @whiskeysockets/baileys@7.0.0-rc14 pino qrcode-terminal` in `~/.claude/wa-bridge/`.

### 1. The dashboard

The app is one file with no dependencies; run it from a clone so the repo is the deploy:

```bash
git clone https://github.com/<you>/claude-session-dashboard ~/session-dashboard
```

Configure via environment (see `.env.example`); at minimum `DEV_DOMAIN=dev.example.com` in
`systemd/session-dashboard.service`.

### 2. Scripts

```bash
cd ~/session-dashboard
sudo install -m 755 bin/{bc-threads,bc-hook,catalog-qa-gate,chrome-for,claude-grid,claude-ls,claude-sessions-init,decision-log,email-allow,email-send-gate,fork-tmux,login-watch,open-item,dispatch,owner-alert,session-sleep,session-split,tmux-web,wa-threads} /usr/local/bin/
sudo ln -sf /usr/local/bin/session-sleep /usr/local/bin/session-wake
cp bin/relaunch.sh bin/manifest-sync.py ~/ && chmod +x ~/relaunch.sh ~/manifest-sync.py
mkdir -p ~/.claude/wa-bridge && cp bin/wa-bridge.js ~/.claude/wa-bridge/
```

`daily-review`, `mail-watch-tick`, `routine-tick` and `dashboard-ctl.sh` run from the clone.
Install `bc-threads` with `bin/deploy-bc-threads`, which refuses when the test suite is red.

### 3. systemd

Edit the units in `systemd/` for your user, paths and domain, then:

```bash
sudo cp systemd/*.service systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now session-dashboard ttyd claude-restore.service claude-manifest.timer \
  claude-dashboard-ctl session-sleep.timer login-watch.timer
# tracker bridge
sudo systemctl enable --now bc-hook bc-watch.timer bc-authcheck.timer bc-orphancheck.timer \
  daily-review.timer sitting-check.timer
# phone inbox for _dashboard: create the token first (0600), then share pNNNN only with it
install -d -m 700 ~/.config/inbox && (umask 077; python3 -c 'import secrets;print(secrets.token_urlsafe(24))' > ~/.config/inbox/token)
sudo systemctl enable --now inbox
# chat bridge
sudo systemctl enable --now wa-bridge wa-watch.timer
```

`mail-watch` and `workflow-check` are examples of routine timers; copy and rename them for
your own routines.

### 4. Caddy

```bash
cp caddy/Caddyfile.example /etc/caddy/Caddyfile   # set email, domain, basic_auth hash
caddy hash-password
```

Put DNS provider credentials in Caddy's service environment
(`/etc/systemd/system/caddy.service.d/env.conf`), never in the Caddyfile. Add the wildcard
record (`*.dev.example.com` → the box), `sudo systemctl reload caddy`, and open
`https://sessions.dev.example.com`.

### 5. Session rules and private config

- Append `docs/CLAUDE.md.basecamp.md`, `docs/CLAUDE.md.secrets.md` and
  `docs/CLAUDE.md.split.md` to `~/.claude/CLAUDE.md`, then add your own house rules (persona,
  disclosure limits, who may ask for what). Every session reads this file.
- Create `~/.claude/rulings.md` (standing decisions), `~/.claude/owner.json` (owner ids),
  `~/.claude/secrets/.env` (0600, shared API keys), and `~/.claude/bc-hook-domain`.
- Wire `email-send-gate` into the settings of every Claude account on the box (see
  [Gates](#gates)).

### 6. Multiple Claude accounts

```bash
CLAUDE_CONFIG_DIR=~/.claude-max2 claude      # then /login as the second account
```

The dashboard discovers any `~/.claude-<name>` with credentials, adds an Account picker to
**+ Session**, badges each session, and injects `CLAUDE_CONFIG_DIR` when spawning. One OS
user, so accounts share the filesystem: fine for your own plans, not isolation between people.

---

## Using the dashboard

- **Spawn**: **+ Session**, choose Claude / Shell / Teleport, a repo, optionally a worktree,
  a name and an account.
- **Grid ⇄ List**: the list sorts by name, repo, launched, last used, CPU and memory.
- **Open**: a card opens the web terminal, or claude.ai for a Remote Control session.
- **Fork / Split / Sleep / Wake / Keep awake / Kill**: on each card. Killing a worktree
  session offers to remove the worktree and branch.
- **Basecamp panel**: unrouted mentions with assign and dismiss.
- **Serve an app**: run it on port `NNNN`, open `https://pNNNN.<domain>`. These hosts have
  **no auth**: treat anything served as public. Vite needs
  `server.allowedHosts: ['.<domain>']`; webpack-dev-server `allowedHosts: 'all'`.
- **"Last used"** is the later of tmux activity and the conversation transcript's mtime, so a
  session driven only from claude.ai still updates. Per-session CPU and RAM sum the whole
  process tree under its panes.

---

## State and config files

All under `~/.claude/` and none of it in this repo.

| File | What it holds |
|---|---|
| `bc-threads.json` | tracker registry: places, parents, hooks, client docs, watermarks, delivered ids, orphans, pings, scopes, topics, the AI's own id (daily `.bak-YYYY-MM-DD`, 7 kept) |
| `bc-transcripts/<thread>.md` | one append-only transcript per thread |
| `bc-history.jsonl` | every mention, send, hold, orphan, gap and ping, one line each |
| `bc-epochs/<thread>/` | briefs and archived epochs |
| `client-gaps.jsonl` | gaps reported against client documents |
| `wa-threads.json`, `wa-store/` | chat bridge tracking and message store (0700) |
| `sleeping.json`, `no-sleep.json` | sleeping sessions (resume records) and keep-awake marks |
| `open-items.json` | direct asks |
| `inbox/<id>/` | drops from the phone endpoint: images, `note.txt`, `meta.json`, `routed.json` once handed on (0700) |
| `decisions.jsonl` | delegated decisions |
| `rulings.md` | standing rulings: what sessions and the head session may decide |
| `daily-review/<date>.md` | the daily report |
| `login-watch.json` | login alert state |
| `owner.json` | the owner's private identifiers (0600) |
| `secrets/.env` | shared API keys (0600) |
| `email-allow/<session>` | a person's permission for one session to send email |
| `../relaunch_sessions.tsv` | the boot-restore manifest |

---

## Security notes

- **This repo is public and ships no secrets or personal identifiers.** Keys live in
  `~/.claude/secrets/.env`, owner ids in `~/.claude/owner.json`, the live Caddyfile and
  manifest are `.gitignore`d.
- **Keys reach sessions as process environment** (`tmux -e` at spawn, `relaunch.sh` at
  boot), never through a settings file: anything that reads a config file back puts every
  value into a transcript, and the only fix is rotation. Sessions test a key with
  `[ -n "$KEY" ]`, never by printing it.
- **The control hosts sit behind basic auth and TLS**; the dashboard binds to `127.0.0.1`.
  Anyone past auth has a terminal on your sessions.
- **`pNNNN` hosts are public.** That is why the chat bridge listens on a Unix socket and the
  webhook receiver never trusts its body. The phone inbox (`inbox-server`, port 8791) is
  gated by a token in `~/.config/inbox/token` (0600, constant-time compare, a 1 s penalty per
  wrong try); rotate it by rewriting the file, no restart needed.
- **Sessions run with `--dangerously-skip-permissions`**, so the guards that matter are
  hooks (email), wrapper refusals (`bc-threads`), the quarantine, and the bridge code itself.
- **Automatic package updates are off** (`apt/20auto-upgrades`, `apt-daily` timers masked):
  a shared-library upgrade made needrestart cycle units holding live sessions and destroyed
  them twice in two days. Patch by hand when a restart is acceptable.
- **The AI never adds anyone to a WhatsApp group**, by code.

---

## Tests

```bash
python3 tests/test_bc_threads.py                              # 48 sweep/routing/delivery cases, no network
python3 tests/test_bc_threads_registry.py bin/bc-threads      # registry safety, merges, transcripts
python3 tests/test_login_watch.py                             # login alerts
python3 tests/test_open_item.py                               # direct asks
python3 tests/test_inbox.py                                   # phone inbox endpoint and dispatch
python3 tests/test_wa_places.py                               # chat places: asleep is not missing
```

Changes to the bridge are expected to come with a test that fails before the change and passes
after; `bin/deploy-bc-threads` installs only when the suite is green.

---

## Repo layout

```
app/server.js                  the dashboard (one Node file, no deps)
bin/bc-threads, bin/bc-hook    tracker bridge (Basecamp) and its webhook doorbell
bin/wa-bridge.js, wa-threads   chat bridge (WhatsApp): connection on a Unix socket, routing CLI
bin/session-sleep, session-split, fork-tmux     session lifecycle
bin/open-item, decision-log, daily-review       accounting: direct asks, decisions, daily report
bin/inbox-server, dispatch, owner-alert         phone drops, handing work on, a line to the owner
bin/login-watch                Claude login expiry and outage alerts
bin/email-send-gate, email-allow                the email send gate (PreToolUse hook) and its switch
bin/catalog-qa-gate            example release gate (catalog link and cover checker)
bin/chrome-for                 a real Chrome per session, one-time viewer links
bin/routine-tick, mail-watch-tick               routines and watchers as long-lived sessions
bin/relaunch.sh, manifest-sync.py, claude-*     boot restore and tmux helpers
bin/dashboard-ctl.sh           keeps the hidden head session running
bin/deploy-bc-threads          install bc-threads only when tests pass
docs/CLAUDE.md.*.md            session-facing rules to append to ~/.claude/CLAUDE.md
skills/fork-tmux               the /fork-tmux skill
systemd/                       units and timers
tests/                         bridge, registry, login-watch and open-item tests
needrestart/, apt/             keep upgrades from killing session units
caddy/Caddyfile.example        wildcard TLS and reverse proxy template
.env.example                   dashboard and bridge environment variables
```

## License

MIT, see [LICENSE](LICENSE).
