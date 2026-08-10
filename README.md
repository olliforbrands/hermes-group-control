# group-control (Hermes plugin)

Turns any Hermes install into a WhatsApp business assistant, with **hard
isolation between chats**.

- Answers customers from your own business notes (plain `.md` files)
- Private chats answer by default, groups stay silent until you switch them on
- Archives every message and media file to `~/.hermes/group-control/`
- **The Hermes agent is never dispatched for WhatsApp**, so its global
  cross-session memory never sees a customer and cannot leak one chat into
  another

## Why the isolation is structural

Hermes keeps one profile-wide memory shared by every session
([NousResearch/hermes-agent#34352](https://github.com/NousResearch/hermes-agent/issues/34352)),
and memory operations bypass the plugin hook system — so it cannot be filtered
from a plugin. This plugin removes the problem instead of patching it:

1. `pre_gateway_dispatch` fires before auth and before the agent. Every
   WhatsApp message is archived and then **skipped**, so the agent never runs.
2. Replies are generated here, from a `ChatStore` that is locked to one
   `chat_id` at construction. No method on it accepts a chat id, so no code
   path can read another chat.
3. `tests/test_isolation.py` plants a secret in one chat and asserts it never
   appears in another chat's assembled prompt — group↔group, DM↔DM and
   DM↔group — and does the same for summaries, facts and notes.

Four more tests stop it eroding as features are added: `sqlite3` may not be
imported outside `storage.py`; nothing on `ChatStore` may take a chat id; the
reply path may not reference any cross-chat read; and no logging call in the
reply path may pass message content, since logs are shared across every chat.

Three places cross chats **on purpose**, each guarded: the business knowledge
pack (shared by design — never put customer details in it), the admin console
(`/gc list`, admins only, private chat only, metadata only), and the single
SQLite file (one SQL surface, guarded by the tests above).

Other platforms (CLI, Telegram, …) are untouched — Hermes still works as your
own assistant there.

## Setup

1. Install:

```bash
git clone https://github.com/olliforbrands/hermes-group-control.git \
  ~/.hermes/plugins/group-control
```

2. Copy `examples/config.yaml.snippet` into `~/.hermes/config.yaml` and edit
   the admin numbers and the `llm` block (any OpenAI-compatible endpoint).

3. Put your business notes in the knowledge folder — one `.md` file per topic:

```bash
mkdir -p ~/.hermes/group-control/business
cp examples/business/*.md ~/.hermes/group-control/business/
```

Every `.md` file in that folder is sent with each reply. It is shared by all
chats on purpose: it is the catalogue and FAQ, the same answers you would give
anyone. Never put customer-specific notes there.

4. In `~/.hermes/.env`:

```bash
WHATSAPP_ALLOWED_USERS=*
```

Required so **all** senders reach the plugin, not just allowlisted ones.

5. Enable and restart:

```bash
hermes plugins enable group-control && hermes gateway restart
```

## Modes

| Mode | Effect |
|---------|--------|
| `observe` | Record only, never reply |
| `mention` | Reply only when tagged |
| `support` | Reply to every message |

Defaults: **DMs start in `support`**, **groups start in `observe`**. Change
either with `default_mode_dm` / `default_mode_group`.

## Admin console

**Who can run `/gc`:** only the numbers in `group_control.admins`, in groups
and DMs alike. If that list is empty, nobody can change anything. Anyone
else's `/gc` is ignored and treated as an ordinary message. WhatsApp LID
senders (`…@lid`) are resolved to phone numbers via the bridge session
mappings.

Inside any chat you are in:

```
/gc on              reply to every message here
/gc off             record only
/gc mode mention    reply only when tagged
/gc status          what mode is this chat in
/gc doctor          health check — see "Surviving a Hermes upgrade"
```

From **your own chat with the bot**, to manage every other chat remotely:

```
/gc list                        every chat, its type, mode and message count
/gc on 919999900000             turn one chat on, by number
/gc off Retail Buyers           turn one chat off, by name
/gc note 919999900000 wants bulk pricing
```

Targets match on phone digits or on part of the chat/customer name; an
ambiguous match lists the candidates instead of guessing.

Cross-chat commands are refused inside a group — otherwise `/gc list` would
print your customer list into that group. The chat list carries metadata only
(name, type, mode, counts) and never message content, which is asserted by
`TestAdminConsole` in the isolation suite.

Notes set with `/gc note` are injected into that one chat's prompt, and no
other's.

## Bursts, loops and voice notes

**Bursts.** People send "hi" / "do you have hoodies" / "size L" as three
messages. Every message is archived the moment it arrives, but the *reply* is
debounced per chat: a newer message cancels the pending answer and restarts a
`reply_delay_s` wait. When the wait completes the context is rebuilt from the
archive, so the whole burst gets one reply that has seen all of it. This holds
whether or not the gateway batches upstream.

A debounce alone starves — someone typing steadily every few seconds would
reset the timer forever. `reply_max_wait_s` caps the total hold from the first
message of the burst, so a non-stop typist is still answered.

If another message lands while the model is already generating, that pending
answer is cancelled too: it was composed before the newest message existed, so
sending it would be stale. The in-flight request is abandoned (one wasted
call) and a fresh reply is built.

**Loops.** If the bridge ever hands back something we just said, answering it
would start a loop and a looping number gets banned. Rather than trusting the
envelope's flags, the guard compares the incoming text against our own last
reply in that chat and skips it.

**Throttle.** `max_replies_per_chat` and `max_replies_overall` are rolling
per-minute caps. Deliberately minimal — rolling counters in memory, reset on
restart. Extend `ratelimit.py` for per-hour caps, backoff or quiet hours.

**Voice notes and photos.** A voice note with no transcript, or a photo with no
caption, used to reach the model as nothing at all — so it answered as if
nothing had arrived. Non-text messages now render as `[voice message, not
transcribed]` or `[photo]`, and the system prompt tells the bot to apologise
and ask them to type it. When Hermes does supply a transcript, the text is
used normally.

## Token cost

Each reply sends five things, in this order — stable first so prefix caching
can reuse it, volatile last:

1. **Business knowledge** — byte-identical between calls.
2. **Chat profile** — name, phone, first contact, `/gc note`. Built from the
   message envelope at no token cost, and it replaces repeating the customer's
   name on every history line in DMs.
3. **Known facts** — exact values extracted from the conversation (see below).
4. **Rolling summary** — everything older than the verbatim window.
5. **The last `history_limit` messages**, verbatim.

### Memory: facts and summary

A background call keeps two things per chat, written together so they cannot
drift apart:

- **`facts`** — a JSON row of exact values: name, city, address, email,
  language, products, sizes, quantity, quoted prices, stage, objections, and
  `open_items` (promises made, questions unanswered). Exact, never
  paraphrased, and it survives long after the messages age out.
- **`summary`** — prose covering everything older than the window.

The call runs **after** the reply has been sent, once `summary_batch` new
messages have arrived. The customer never waits for it, and a failure is
logged and skipped — the messages simply stay in the window for next time.
Card numbers, CVV, PIN, OTP and passwords are stripped before either field is
written (see `redact.py`); the raw archive keeps what was actually said.

### The ceiling

`context_budget_tokens` (default 90,000) is a hard limit enforced when the
prompt is assembled. Over budget, the oldest verbatim messages are dropped
first, then the knowledge pack is truncated. Never dropped: the system prompt,
profile, facts, summary, and the customer's newest message. Every trim is
logged — a silent cap looks exactly like "everything was included".

Exact token counts come back from the API and are stored on each reply row
(`tokens_in`, `tokens_out`), so you can measure real cost per chat instead of
estimating.

Measured on a 200-message conversation with the sample knowledge pack:

| Setup | Tokens per reply |
|---|---|
| last 100 messages verbatim, no summary | ~2,050 |
| summary + facts + last 20 messages | ~690 |

Both remember the whole conversation; the second costs a third as much.

## Data layout

- `~/.hermes/group-control/data.db` — SQLite archive (all chats, one row per message)
- `~/.hermes/group-control/media/` — copied media files
- `~/.hermes/group-control/business/` — your `.md` knowledge pack

## Surviving a Hermes upgrade

The dangerous failure is silent: an upgrade stops our hook being called,
Hermes answers WhatsApp itself out of its shared memory, and everything still
looks fine. Three defences, in the order they fire:

**At load** — `preflight.py` checks the Hermes APIs we build on. If any have
moved, the plugin raises and refuses to load rather than run half-wired, so it
shows as errored in `hermes plugins` instead of quietly misbehaving.
Configuration gaps (no admins, no LLM, empty knowledge folder) are warnings,
not fatal.

**At runtime** — send `/gc doctor` from an admin number. Getting a reply at
all is the real signal: it means the plugin still owns WhatsApp dispatch. The
report also shows whether replies are on, how many chats are answering, and
any configuration warnings.

**In CI** — the isolation suite runs anywhere, with no Hermes checkout:

```bash
pytest tests/test_isolation.py -q
```

The full suite needs a Hermes runtime:

```bash
./scripts/run_tests.sh
```

After every upgrade: run both suites, then send `/gc doctor`. **If `/gc
doctor` gets no reply, stop the gateway** — the hook is not firing and Hermes
is answering customers itself. Pinning the Hermes version on the production
box is recommended so upgrades happen when you choose.

## Limits

- Media/voice handling depends on what the bridge delivers; stickers,
  locations and polls are not captured today.
- Group `chatName` from the bridge may be a JID prefix, not the real title.
- The knowledge pack is sent whole, truncated at 24k characters.
- Outbound-first conversations (messaging a customer who has gone quiet) are
  not implemented.
