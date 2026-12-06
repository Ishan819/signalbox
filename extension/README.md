# Signal for Gmail and Slack (Chrome extension)

Marks the messages in your Gmail inbox and in Slack web that signalbox scored as **needs you**
(orange stripe + badge) or **worth a look** (amber), with the one-line reason as a tooltip.

All scoring happens in your local `signalbox serve`. The extension only fetches
`http://127.0.0.1:8000/api/needs-you` and adds classes to rows. It doesn't read message text in
the page, send anything anywhere, or change your mail or messages.

## Install (unpacked)

1. Keep a Signal JSON for your Gmail up to date. `gmail-sync` is best because its thread ids match
   Gmail's exactly:
   ```bash
   python -m signalbox gmail-sync --watch          # see the main README for gmail-auth setup
   python -m signalbox serve gmail_cache.json       # http://127.0.0.1:8000
   ```
   An mbox import (`import-mbox`) also works for Gmail Takeout files, which carry `X-GM-THRID`.
2. Open `chrome://extensions`, turn on **Developer mode**, click **Load unpacked**, and pick this
   `extension/` folder.
3. For Slack, import an export and serve it next to your mail (one server, one feed):
   ```bash
   python -m signalbox import-slack ./slack-export --me U0123ABC --name "Your Name" --out slack.json
   python -m signalbox serve gmail_cache.json slack.json
   ```
   Slack data only comes from an export for now, so only messages in your last export get marked.
   There's no live Slack sync yet.
4. Open Gmail or Slack web. Rows refresh every minute. If `serve` runs on another port, set it in the
   extension's **Options**. Only `127.0.0.1` and `localhost` addresses are accepted.

## How rows are matched

Gmail rows expose the thread id as `data-legacy-thread-id` (hex, the same as the Gmail API
`threadId`) and `data-thread-id="#thread-f:<decimal>"` (the same as `X-GM-THRID`). `match.js`
normalizes both to hex. That's the only logic with tests (`node --test extension/tests/*.test.js`).
The DOM side (`tr.zA` rows) depends on Gmail's markup, which Google changes without notice. If
highlights stop appearing, the selectors in `content.js` are the first thing to check.

### Slack

Slack web puts each message's `ts` (`1763139600.000200`) on its row as `data-item-key`, in the
channel, DM and thread panes. A signalbox Slack id is `<channel folder>-<ts>` and its `thread_id` is
the parent's ts, so `match.js` matches on the ts. If a thread reply needs you, its parent row is
marked too ("needs you · thread"), because the reply itself is hidden until you open the thread.
Feed items carry a `channel`, so Slack items never match Gmail rows and email items never match
Slack rows. As with Gmail, the DOM side (`[data-item-key]` and the badge targets in `slack.js`)
depends on Slack's markup and is the first thing to check if highlights stop appearing.

## Permissions

| permission | why |
|---|---|
| `https://mail.google.com/*` (content script) | to add highlights to inbox rows |
| `https://app.slack.com/*` (content script) | to add highlights to Slack messages |
| `http://127.0.0.1/*`, `http://localhost/*` | to read the feed from your local signalbox |
| `storage` | to remember the server address you set in Options |
