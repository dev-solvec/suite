# Mail large conversations: implementation plan

Status: proposed. Evidence inspected at `fc1ddaf`. Line numbers below are from that revision; recheck
before editing. Mail's product words are used where people would see them (**conversation**,
**message**, **folder**); code and JMAP keep `thread`, `email` and `mailbox` (see
`suite/mail/CONTEXT.md`).

## Problem

A folder's list is built by `query_threads` (`suite/mail/doctype/mail_message/mail_message.py:839`).
It collects every email id of every conversation on the page and passes all of them to
`get_messages` (`:918`). That asks JMAP for the full `EMAIL_PROPERTIES` (`:71`) with
`fetchAllBodyValues=True` and no `maxBodyValueBytes` (`:946`). Anything not already cached also goes
through classification (`Email/set` inside a GET), `format_message` (two or three BeautifulSoup
parses per message), an LMDB write, an address-index commit and an access-stamp write. Every
message's `html_body` is then sent to the browser under `row.messages`
(`suite/mail/api/mail.py:1236`).

Take one page with a 3,000-message conversation and 24 small ones, about 3,070 ids:

- **Round trips:** about seven sequential `Email/get` requests of 500 each (`chunked_get`,
  `suite/mail/jmap.py:956`), plus classification writes. Each request has a 60 s read timeout and
  there is no overall budget.
- **Payload:** about 75–150 MB from the JMAP server, and tens of MB of JSON to the browser.
- **Every refresh repeats it.** `mail_changed`, the 30 s polls and the 15 s change-sync replay each
  refetch every loaded page (`frontend/src/platform/server-state/reads.ts:355`). So once one huge
  conversation is on page 1, the folder never loads again.

LMDB is not the bottleneck. The bottleneck is fetching and processing bodies nobody is looking at.
LMDB stays (see [Why LMDB stays](#why-lmdb-stays)), and this plan cuts its disk use.

## Goals

1. A folder's list costs a bounded number of JMAP round trips. Body bytes must not grow with the
   length of any conversation on the page.
2. Opening an ordinary conversation stays instant, with no spinner, as today.
3. Opening a huge conversation shows its first and newest messages at once. The hidden middle loads
   in batches when it is asked for.
4. Fix the latent bugs and performance problems found on these paths (registers below), each with a
   behavioural test.

## UX invariants (must not change)

A change that breaks one of these needs a recorded decision (see [Decisions](#decisions-needed)).

- **Row content:**
  - Subject from the opening message.
  - Sender and preview from the latest written message. In Sent and Drafts, the latest message in
    that folder.
  - Date from the newest message in the folder.
  - Starred, pinned, returned, "No reply yet", unscreened and unread work as today.
- **Row identity:**
  - Participants in first-writer order.
  - Message count.
  - Stacks (`threadStacks.ts`).
  - Folder chips.
- **Reactions:** fold into chips and never become rows or previews. Reaction-only rows stay hidden.
- **Row actions:** archive, read, star, pin, snooze, move, spam, delete and Undo act on **every**
  message and copy in the conversation, as they do now.
- **Pane folding:**
  - Unread messages open.
  - The last written message and drafts are always open.
  - Seen mail between the first and the newest two folds behind "N more messages" once there are
    four or more (`utils/threadFolding.ts:26`).
  - A search opens on its match.
- **Realtime:** new mail appears, and changes made elsewhere show up, as today.

## Design

### One module owns reading a conversation

Add **proposed** `suite/mail/conversations.py`. It is the only code that turns a JMAP query into
conversations. Its interface is small: `list_page(...)`, `open_conversation(...)` and
`message_bodies(...)`. `get_threads`, `search_threads`, `get_unified_threads`, `get_thread` and
`_own_reactions_to` call it. `query_threads`, `fetch_threads` and `fetch_thread` become thin wrappers,
then go away. The choices about levels, budget and heads stay inside the module.

### Two levels of message

| Level | JMAP properties | Cached | Used for |
|---|---|---|---|
| **Skeleton** | `id, threadId, mailboxIds, keywords, receivedAt, from, messageId, inReplyTo, preview`, plus `textBody` and `attachments` with `bodyProperties: [partId, type, disposition, name, size]`, `fetchTextBodyValues: true`, `maxBodyValueBytes: 256` | No: it is cheap and mostly mutable | Every message of every conversation on the page |
| **Full** | Today's `EMAIL_PROPERTIES`, through today's `get_messages` | Yes: `Entity.EMAIL`, unchanged meaning | **Heads** (below), and bodies the pane asks for |

The skeleton level holds everything the row and the actions need:

- complete ids and copies (`mailCopies.ts`);
- `mailboxes`, `draft`, `seen`, `flagged`, `junk`, pins, returned, no-reply and unscreened (all from
  `keywords` and `mailboxIds`);
- participants (`from`);
- duplicate copies (`message_id`, mailboxes, `received_at`).

It also covers reaction detection. `read_reactions` (`suite/mail/utils/reaction.py:126`) reads
`in_reply_to`, attachment names and types, text-part dispositions and the text value. A truncated
text value means "not a reaction", because a reaction is a single emoji line.

The skeleton's `references`, `sender`, `size`, `bodyValues` of HTML parts and the classification
`headers` are not requested. `references` is never read anywhere (confirmed by grep).

Write a separate formatter, `format_skeleton`. `format_message` indexes `message[key]` directly and
would raise `KeyError` on a skeleton. Both share one helper for the mutable fields (keywords to
flags, mailboxIds to mailboxes), so they cannot drift apart. Stage 4 reuses that helper.

Serialized messages gain `has_body: 0|1`. On a skeleton, `html_body`, `text_body`, `recipients`,
`reply_to` and `attachments` are absent. Mark them optional in `suite/mail/http/message_shapes.py`
and regenerate the contract.

### Heads, and the inline budget

For each conversation, after the skeletons:

1. **Small conversations:** if the conversation has at most `INLINE_MAX_MESSAGES` (start at 20) and
   the page's inlined body bytes stay within `INLINE_PAGE_BYTES` (start at 1.5 MB, measured on the
   cached copies), fetch every message full. Behaviour is exactly as today, so the pane opens
   instantly.
2. **Large conversations:** fetch only the **heads** full:
   - the opening written message (subject);
   - the newest two written messages (preview, sender, and what the pane leaves unfolded);
   - the row's current message;
   - the newest message in the folder for Sent and Drafts;
   - every draft, up to 10 (`composeOfDraft` needs the body, `MailListItem.vue:388`);
   - the search match.

   Every other message is a skeleton.

The heads follow the pane's fold rule. So when every message has been read, a huge conversation
also opens instantly: the first message and the newest two are exactly what the pane shows unfolded.
If the server's heads and the client's fold rule ever disagree, the cost is a fetch, never wrong
content.

Round trips for a cold list:

1. `Email/query` + `Email/get(id, threadId)` + `Thread/get`, one request as today.
2. Skeleton `Email/get`, all chunks **packed into one request**, up to `maxCallsInRequest` (16 for
   Stalwart). That is 8,000 ids per request.
3. `get_messages(heads)`, mostly cache hits.

Three requests, independent of conversation length.

Classification no longer runs on skeletons inside a GET.

- Heads are still classified inline, as today. They include the query's matched message, which is
  what tab filters see.
- Inbox skeletons with no category keyword go to a **deduplicated background job** per account.

This also takes `Email/set` off most list reads.

### The pane

- `MailThread.vue` renders the bodies it has. For a skeleton it shows the message header (sender,
  date) with a body placeholder, and fetches bodies for the unfolded messages that lack one, via
  **proposed** `api.mail.messages.bodies(account, ids)`.
- Clicking "N more messages" fetches the folded bodies in batches of 25 before mounting them, then
  mounts them as they arrive.
- Bodies are immutable in JMAP (only `keywords` and `mailboxIds` change), so the bodies response
  carries **only immutable fields**: `html_body`, `text_body`, `attachments`, `recipients`,
  `reply_to`, `dsn_blob_id`. These are held per id for the session. No policy patch ever needs to
  touch them, and only a destroy evicts them.
- Today `get_thread` is used only when the row has no messages (`MailThread.vue:1339`). That gate
  changes to "fetch the missing bodies of what will be rendered".
- **Prefetch:**
  - on row hover (`MailRow.vue:66`);
  - on focus and j/k (`useListRows.ts:242`);
  - for the neighbouring conversations while the pane is open (`MailboxView.vue:857`);
  - for the swipe slots (`useThreadSwipe.ts:90`).

  Prefetch goes through `client.query`, so it shares the pane's cache record. It only fires for rows
  with `has_body: 0` messages among the unfolded ones.
- **Reply, reply-all and forward** quote the message being answered. It is open, so its body has
  already been loaded; await it if it is still in flight.
- **Print** of a conversation fetches the missing bodies first (decision D3).

### Why LMDB stays

The message cache is more than a cache of messages:

- It also holds identities, mailboxes, sync state, contacts, calendars and access stamps.
- The address index is fed from cache writes (`_cache_messages`, `mail_message.py:1636`) and rebuilt
  by scanning the cache (`suite/mail/store/__init__.py:170`).
- The `classified` marker lives on cached copies (`mail_message.py:926`).

With bodies off the list path, opening a conversation is a server round trip, so cache hits matter
more, not less.

Disk use falls in three ways:

1. Middle messages of huge conversations are never cached unless someone opens them.
2. Stage 4 compresses stored values. HTML compresses several-fold.
3. The per-account quota (`suite/mail/store/quota.py`) keeps working, now over compressed bytes.

## Decisions needed

- **D1, inline budget.** Start values: 20 messages per conversation and 1.5 MB per page. Below the
  budget behaviour is byte-for-byte today's. These become site config values (proposed
  `mail_list_inline_max_messages`, `mail_list_inline_page_bytes`). A very large message budget
  restores today's behaviour, which makes it the kill switch.
- **D2, unread floods.** Unread messages never fold today, so 3,000 unread messages means 3,000
  iframes. Proposal: when more than 30 messages would be unfolded, fold the unread middle too.
  The fold would read "N more messages (M unread)", and expanding it loads in batches. This is a
  visible change, but only for conversations above the threshold.
- **D3, printing a huge conversation.** Fetch every body first, with progress shown, or print only
  what is loaded. Proposal: fetch first, refusing above 500 messages with a message saying why.
- **D4, search-result actions.** In search, actions reach only the matched message
  (`useThreadActions.ts:140`). They don't reach its copies or the rest of the conversation, though
  `search_threads` now returns whole conversations. Decide whether that is intended before stage 5
  touches it.
- **D5, Phase B** (capping skeletons and moving thread actions to the server). Decide only after
  stage 0's numbers show Phase A falling short (see stage 8).

## Stages

Each stage is one or more reviewable PRs, with acceptance criteria a coding agent can verify. Tests
follow `AGENTS.md`: they assert observable behaviour against requirements, with no expectations
copied from the implementation.

### 0. Baseline and reproduction

- Build a fixture account on `jmap.testing.fake.FakeJMAPServer` (pattern:
  `suite/mail/tests/test_mail_push_sync.py:32`). It has one conversation of 3,000 messages with
  realistic bodies (25 KB HTML), a few reactions in the middle, one draft, one message starred
  in the middle, and 24 small conversations.
- Add structured logging for each list read (proposed event `mail-list-read`):
  - conversations;
  - messages;
  - skeletons and inlined bodies;
  - JMAP requests;
  - bytes received from JMAP and bytes in the response;
  - duration.
- Record baseline numbers for `get_threads`, `get_unified_threads`, `search_mails` and `get_thread`
  against the fixture and on a staging copy of the affected account.
- Record the frontend: time to first row, and pane open time for a small and a huge conversation
  (Playwright, `e2e/ui-states/flows/mail*.ts`).

**Acceptance:** the baseline reproduces the timeout, or the request count and size behind it, and
the numbers are recorded in `implementation.md` (**proposed**) beside this plan.

### 1. Backend: conversation reads with skeletons and heads

- Create `suite/mail/conversations.py`:
  - skeleton fetch, with chunks packed into one request;
  - `format_skeleton`;
  - head selection;
  - the inline budget;
  - the "short thread" retry moved from `query_threads` (`mail_message.py:877`) and applied to
    opening a conversation too. Today `fetch_thread` never retries a draft replaced mid-read (B9).
- Switch `get_threads`, `search_threads` and `get_unified_threads` to `list_page`.
  - `serialize_thread`, `serialize_mail`, `collapse_reactions`, `collapse_duplicate_copies`,
    `add_user_images_to_emails` and `add_reaction_refusals` must accept skeletons.
  - Refusals and avatars for thread messages are only needed for messages with bodies.
- Compute `written_messages` once per row instead of twice (`api/mail.py:417, 447`).
- Order rows by the query's id order, not by `Thread/get` result order. RFC 8620 lets `/get` answer
  in any order (B10).
- Keep the query's matched id per conversation (`matches`), which `fetch_threads` throws away today
  (`mail_message.py:836`). It is a free head.
- `_own_reactions_to` (`api/mail.py:1480`) reads skeletons, not the whole conversation with bodies.
- Classification:
  - inline for heads;
  - background job for Inbox skeletons with no category keyword (`enqueue_job` with
    `deduplicate=True`, keyed by account).
- Regenerate the contract (`suite/mail/http/message_shapes.py`, the frontend `contract.json` and
  `generated.ts`; see `frontend/AGENTS.md`).

**Acceptance:**

- With the fixture, a cold `get_threads` makes at most 3 JMAP requests (4 when a short-thread retry
  fires).
- Bytes received from JMAP don't grow when the huge conversation goes from 3,000 to 6,000 messages
  (only skeletons grow, at about 300 B each).
- The response for a page of small conversations is identical to today's apart from `has_body: 1`
  (a golden comparison against stage 0's output for the same fixture).
- Row fields for the huge conversation match the requirements in
  [UX invariants](#ux-invariants-must-not-change). Write that test from the fixture's known facts
  (who wrote first, what is starred, which message is a reaction), not from the old function's
  output.
- No `Email/set` in a warm list read.

### 2. Backend: bodies and opening a conversation

- Add `messages.bodies(account, ids)`: immutable fields only, through `get_messages` (so it is
  cached), at most 50 ids per call. It is permission-checked like `get_thread` and returns only the
  ids that belong to the account.
- Make `get_thread` return skeletons for every message plus full heads, using the same rule as the
  list. It is used for search results and for conversations not on the loaded page.
- Access stamps (`record_message_access`) are written for body reads only, not list reads. Today
  every list read stamps every member (`mail_message.py:981`), so "least recently accessed" really
  means "least recently listed".

**Acceptance:**

- `bodies` for ids in another account returns nothing for them.
- A second `bodies` call for the same ids makes no JMAP request.
- Opening the huge conversation costs at most 3 JMAP requests.

### 3. Frontend: the pane loads what it renders

- Types: `html_body` and friends become optional, with `has_body` added.
  - Audit every reader listed in the frontend audit and make each tolerate a skeleton.
  - `resummariseRow` (`utils/threadSummary.ts:46`) keeps the row's previous preview and recipients
    when the new latest message is a skeleton, until the next refresh.
- `MailThread.vue`:
  - Bodies come from the row or from `messages.bodies`, merged by id.
  - Body placeholders replace the body only. Header, sender and date render at once.
  - Batched loading on expanding the fold.
  - D2 folding.
  - The fallback gate changes as described in [The pane](#the-pane).
- Only mount iframes for messages that are expanded at least once. Today collapsed cards mount a
  hidden iframe (`MailThread.vue:655, 713`). Keep an iframe once mounted, so collapsing and
  re-expanding stays instant.
- Use one shared `message` listener for all `EmailContent` iframes, dispatching by source, instead
  of one global listener each (`EmailContent.vue:170`). This removes O(N²) handling while frames
  load.
- Prefetch as described in [The pane](#the-pane).
- Drafts: `composeOfDraft` and `opensAsDraft` read draft bodies. These are always heads, but guard
  for a skeleton by fetching before composing.
- Print (D3).

**Acceptance:**

- Unit tests (`MailThread*.test.ts`, `threadFolding.test.ts`) with a conversation where the middle
  messages are skeletons:
  - expanding the fold requests exactly the folded ids, in batches;
  - unfolded messages render without a request when the row carried their bodies;
  - reply quoting waits for a body in flight.
- A Playwright flow on the fixture:
  - a small conversation opens with no network request;
  - the huge one shows the first and newest messages without a body request when all are read;
  - expanding loads the middle.

### 4. Cache: patch instead of evict, atomic updates, compression

- **Atomic updates.** Add `DataStore.update_many(entity, keys, fn)`, which reads and writes in one
  write transaction.
  - Use it in `_cache_seen`, `set_unscreened_status` and `set_flagged_status`
    (`mail_message.py:1225, 1299, 1333`). Their read-modify-write today loses one of two concurrent
    patches (B13).
  - Keep `_note_written` before and after.
- **Patch in place.** In `fetch_changes`, ask `Email/get(#updated, [id, keywords, mailboxIds])` and
  patch cached copies through the shared mutable-fields helper, instead of dropping them
  (`mail_message.py:2036`).
  - Today one read or star on any message evicts its full body. Marking a 3,000-message
    conversation read forces every body to be fetched again, and Suite's own patched writes are
    evicted when their echo arrives (P1).
  - Keep the classification rule: a message moved from Junk or Trash into the Inbox with no category
    must have `classified` cleared, so it is classified on its next read. Today eviction does this
    by accident.
  - Ids listed in both `created` and `updated` of one batch are not dropped right after being cached
    (B18).
- **Folder names are not stored on cached messages.** `mailbox_name` is copied into each message
  (`mail_message.py:1574`) and goes stale on rename (B15). Resolve names from the cached mailboxes
  when serializing.
- **Compression.** Compress values above 4 KB with stdlib `compression.zstd` (Python 3.14 is
  pinned in `pyproject.toml`), behind a one-byte format marker. Read both the marked and the legacy
  format. The quota then measures compressed bytes. This is the disk saving originally asked for,
  without losing the cache.
- `backfill_stamps` reads `received_at` without decoding full bodies (`quota.py:118`). It can store
  `received_at` beside the stamp, or read it from a small index.

**Acceptance:**

- After a seen change on one message of a cached conversation, the next list and open make no
  full-body `Email/get` for it.
- Two concurrent patches (seen and flagged) both survive. Test this with a thread pool, as in
  `suite/tests/test_data_store.py`.
- A legacy uncompressed value still reads back.
- A compressed store of the fixture is measurably smaller (record the ratio).

### 5. Backend correctness fixes on the list paths

The register's B1–B12, each in its own PR with a test that fails before the fix. In order of user
impact:

1. Unified-view isolation (B1).
2. `has_more` (B2).
3. Unified paging gaps and quadratic re-reads (B3).
4. Limit validation (B4).
5. Starred creating folders inside a GET (B5).
6. Search count drift (B6).
7. System Manager inconsistency (B7).
8. Random `cid` (B8).

Then the rest.

### 6. Cache and sync robustness fixes

B13–B24, in the register's order. The LMDB map items (B19–B21) need a reproduction first:

- grow a test environment past 8 GiB on a sparse file;
- open it from a second process;
- assert writes keep succeeding.

### 7. Frontend fixes and performance

B25–B30 and P8–P11.

### 8. Phase B (only if D5 says so): capped rows and conversation actions on the server

Phase A still sends every skeleton to the browser: about 1 MB of JSON for a 3,000-message row.
Every cache recompute copies them (`utils/threadRows.ts:55`, the deep-copying getters in
`platform/server-state/observers.ts:145`). If stage 0 or 3 measurements show either of these, the
skeletons can be capped:

- the list response for such a row over 1 MB;
- a row recompute over 50 ms on a mid-range laptop.

Phase B needs:

- **Server-computed row aggregates:** message count, participants (ordered, first 10 plus a
  count), lone sender for stacks, and folder chips.
- **Conversation-level mutations:** for example `threads.file(account, thread_ids, view_mailbox,
  action)`. They expand ids on the server (`get_message_ids`, `mail_message.py:985`) and return the
  Undo snapshot.

  Rework every client-side expansion to use them:
  - `useThreadActions.ts:137`;
  - the copies in `UnifiedFolderView.vue:978, 1019, 1540, 1747, 1763`;
  - `mailCopies.ts`;
  - the `policy.ts` patches that require complete ids (`:486–:627`).

This is a larger change across many actions, which is why it is gated on evidence.

## Bug and edge-case register

"Confirmed" means traced in the code at `fc1ddaf`. "Suspected" needs a reproduction before it is
fixed. Items marked † were also re-checked by hand while writing this plan.

| ID | Area | Status | Where | Problem | Fix | Stage |
|---|---|---|---|---|---|---|
| B1 | Unified list, search | Confirmed† | `api/mail.py:789`, `:2089` | One failing account fails All Inboxes and the all-accounts search. Tab counts already isolate failures (`:888`). | Skip the failing account and log it, as tab counts do. Optionally return `unavailable_accounts` for a notice. | 5 |
| B2 | List paging | Confirmed† | `api/mail.py:475` | `has_more = len(rows) == limit`. A conversation missing from `Thread/get` or with no messages shortens the page, so the list stops early. | Base `has_more` on the query's id count, or on `total`. | 5 |
| B3 | Unified paging | Confirmed | `api/mail.py:785–797` | Reaction-only rows are dropped before the merge, so an account contributes fewer real rows and later pages skip newer ones. Each page re-reads every account from position 0 (quadratic, up to 500 rows), and avatars and refusals run for rows then thrown away. | Over-fetch per account to fill the window after filtering. Run avatars and refusals only for the final window. Consider per-account cursors. | 5 |
| B4 | Input | Confirmed | `api/mail.py:347`, `:1963` | `limit=0` returns no rows with `has_more` true. A negative limit is an unhandled JMAP error. `search_mails` and `get_threads` don't clamp `limit`. | Validate `1 ≤ limit ≤ max` and raise `ValidationError`. | 5 |
| B5 | Starred | Confirmed | `api/mail.py:359` | The Starred list creates Junk and Trash folders inside a GET. | Use a lookup that doesn't create, and drop the condition when a folder is absent. | 5 |
| B6 | Search | Confirmed | `api/mail.py:1985` | A matched message gone or replaced mid-read drops its row but keeps it in `total`. | Retry through the conversation module, or decrement the count. | 5 |
| B7 | Permissions | Suspected | `mail_message.py:921` | A System Manager passes `get_account_client` but `get_messages` refuses (`allow_system_manager=False`), so an empty list hides a PermissionError. | Make the two checks agree, and test both roles. | 5 |
| B8 | Formatting | Confirmed† | `mail_message.py:1600, 1612` | `cid` falls back to `random_string(10)`, so every attachment re-parses the HTML for nothing and output is non-deterministic. | Use `None` when there is no cid. Do all cid rewrites in one parse. Check the frontend for any reliance on a non-empty cid. | 5 |
| B9 | Open conversation | Confirmed | `mail_message.py:898` | `fetch_thread` has no retry for a draft replaced mid-read, unlike `query_threads`. | Use the module's shared retry. | 1 |
| B10 | Row order | Suspected | `mail_message.py:871, 893` | Rows follow `Thread/get` result order, which RFC 8620 §5.1 doesn't guarantee. | Order by the query's ids. | 1 |
| B11 | Row date vs position | Confirmed | `api/mail.py:445`, `:1199` | The server sorts by the newest matching email, reactions and junk included. The row is dated by the newest written message in the folder, so dates and positions can disagree across pages. | Investigate first, it touches sorting UX: measure how often it happens, then decide whether to date by the matched message or filter reactions out of the sort. | 5 |
| B12 | Missing `receivedAt` | Suspected | `mail_message.py:1504` | Dated "now" and cached that way for good. | Fall back to `sentAt` and don't cache a synthesized date. | 5 |
| B13 | Cache patches | Confirmed | `mail_message.py:1225, 1299, 1333` | Read-modify-write without a transaction: concurrent seen and flag patches lose one. A removal landing in between can bring back a stale copy. | `update_many` (stage 4). | 4 |
| B14 | `_start_over` | Confirmed† | `mail_message.py:1879` | `delete_all(EMAIL)` with no written-stamp guard, so reads already in flight re-cache stale copies. Re-cached messages lack the evicted mark, so old names can overwrite newer ones in the address index. | Keep a per-account epoch in Redis. A read that began before the epoch doesn't cache. | 6 |
| B15 | Folder rename | Confirmed | `mail_message.py:1574` | `mailbox_name` is stored on cached messages and goes stale on rename. | Resolve names when serializing (stage 4). | 4 |
| B16 | Written-stamp window | Confirmed | `mail_message.py:1686` | `_WRITTEN_KEEP=60`. A read over 60 s (today's huge list) sees the stamps expired and caches a copy from before the change. | Don't cache if the read began more than `_WRITTEN_KEEP / 2` ago. With bounded reads this should rarely fire. | 6 |
| B17 | Shared-account sync | Confirmed | `mail_message.py:1857`, `mail/utils/user.py:158` | The fetch lock is per (user, account) but the state is per account. `update_sync_state` reads then writes, so concurrent members can move the state backwards, which sends duplicate pushes and announcements. | Lock per account. Store the state with compare-and-set. | 6 |
| B18 | Changes batch | Confirmed | `mail_message.py:1947, 2037` | An id in both `created` and `updated` is fetched, cached, then dropped at once. | Skip removing ids just fetched in this batch (stage 4). | 4 |
| B19 | LMDB map growth | Confirmed (needs repro) | `suite/store/data_store.py:71, 176` | Growth doubles the instance's `map_size`, and every instance starts at 2 GiB, so one write can reach at most 8 GiB. Past that, writes may fail with `MapFullError` for good. | Grow from `env.info()["map_size"]`. | 6 |
| B20 | LMDB resize | Suspected | `data_store.py:180, 193` | `set_mapsize` is called while other threads may hold transactions, which LMDB forbids. `MapResizedError` from another process's growth isn't handled. | Resize only at refcount zero, under the guard. On `MapResizedError`, call `set_mapsize(0)` and retry. | 6 |
| B21 | Oversized message | Confirmed | `data_store.py:224`, `mail_message.py:1648` | A message over 25 MiB packed raises in `set_many`, outside `_cache_messages`' try, and fails the whole read every time. | Leave that message out of the write and log it; return it uncached. | 6 |
| B22 | Index failure loop | Confirmed | `mail_message.py:1664` | A failed address-index write uncaches the batch, so under steady lock contention every read refetches bodies again. | Keep the cache and mark the ids "index owed" for a background retry. | 6 |
| B23 | Classification loop | Confirmed | `mail_message.py:961`, `classification/__init__.py:66` | A classification write that keeps failing leaves the message unmarked, so it is refetched with bodies on every read. | Back off with an attempt count, then stop retrying inline. | 6 |
| B24 | Changes backlog | Suspected | `mail_message.py:2062` | `hasMoreChanges` is handled by recursion. A large backlog could hit the recursion limit. | Use a loop. | 6 |
| B25 | Pane actions | Confirmed | `MailboxView.vue:401–421`, `useThreadActions.ts:880` | A conversation opened through the fallback isn't in the list, so archive, snooze, move, trash and spam send `ids: []` and still say they worked. | Take ids from the pane's own messages, as read already does (`:570`). Refuse empty id lists on the client and the server. | 7 |
| B26 | Unified ids | Confirmed† | `UnifiedFolderView.vue:1019, 1541` | `messages?.flatMap(...) ?? [t.id]` gives `[]` for an empty array, so the fallback never applies. | Check `.length`, as `threadPinIds` does. | 7 |
| B27 | Open conversation sync | Confirmed | `MailThread.vue:1622–1669` | The open conversation never drops messages deleted elsewhere, and never updates `seen` of messages it already shows. | Remove ids gone from the source, except a draft being edited. Update `seen` without changing what is expanded. | 7 |
| B28 | Search actions | Confirmed | `useThreadActions.ts:140` | Reach only the matched message (D4). Stale comments at `MailListItem.vue:481` and `utils/participants.ts:31`. | Per D4. | 7 |
| B29 | Fold rule | Suspected | `threadFolding.ts:28` | `foldedNames` uses `mail.seen` where collapsing uses `isMailSeen`. | Confirm with a test, then align them. | 7 |
| B30 | Lost in-place writes | Suspected | `useThreadActions.ts:557, 606`, `useMailRemoval.ts:85` | Writes into computed rows are lost on the next recompute; the cache patch is what drives the UI. | Remove them once the cache patch is shown to cover them. | 7 |
| B31 | LMDB after fork | Suspected | `suite/store/data_store.py` | No after-fork hook closes environments. An environment opened before a fork would be shared illegally. | Check whether workers preload. If so, `os.register_at_fork(after_in_child=DataStore.close_all_envs)`. | 6 |

## Performance register

| ID | Where | Problem | Fix | Stage |
|---|---|---|---|---|
| P1 | `fetch_changes` | A keyword or folder change evicts the full body, which is refetched on the next read. Suite's own patched writes are evicted by their echo. | Patch in place (stage 4). | 4 |
| P2 | `chunked_get` (`jmap.py:956`) | One HTTP request per 500 ids, run in sequence. | Pack chunks into one request up to `maxCallsInRequest`, keeping the reason chunks are separate (an aborted torn read) by merging the results ourselves. | 1 |
| P3 | `get_user_for_jmap_account` (`user_account.py:35`) | Two DB queries per call, about 10 calls per list read. | Memoize per request on `frappe.local`. | 1 |
| P4 | `format_message` | Two or three BeautifulSoup parses per message, plus one per attachment (B8). | One parse per message for preview and cid rewrites. | 5 |
| P5 | `record_message_access` | Stamps every listed message, with an fsynced write on the first read of the day. | Stamp only on body reads (stage 2). | 2 |
| P6 | Classification in GET | `Email/set` and echo handling inside list reads. | Inline only for heads; the rest in the background (stage 1). | 1 |
| P7 | Quota job | `backfill_stamps` decodes full bodies to read `received_at`. One long read transaction pins old pages. | See stage 4; scan sizes in batches. | 4 |
| P8 | Refresh storms | MailboxView refreshes on events and a 30 s poll, UnifiedFolderView every 30 s unconditionally, and change-sync every 15 s. Each refetches every loaded page in sequence. | Coalesce into one refresh at a time per read. Drop the unconditional 30 s poll where push is connected. Cheap anyway once rows carry no middle bodies. | 7 |
| P9 | Row recompute | `threadRows` rebuilds every thread and message object on any cache change, re-rendering every row and re-running `syncWithSource` over every message. | Memoize per row on the cache record's identity. | 7 |
| P10 | Infinite query getters | `rows`, `hasNext` and `total` deep-copy every page on each access (`observers.ts:145–190`). | Cache the materialized pages per record version. | 7 |
| P11 | Iframes | Hidden iframes for collapsed messages, and one global listener per iframe. | Stage 3. | 3 |
| P12 | Unified view | Accounts are fetched one after another. | Run per-account reads concurrently (thread pool, bounded), or batch the queries across accounts in one JMAP request where they share a session (`get_across_accounts`, `jmap.py:979`). | 5 |
| P13 | Sender lookups | `api/mail.py:1883, 2510, 2659` fetch full messages only to read `from_email`. | Use skeletons. | 5 |

## Verification

- **Backend:** `bench --site <test-site> run-tests --module <module>` for each touched test module.
  CI runs the app suite (`.github/workflows/suite-ci.yml:257`). Also `ruff check .`,
  `ruff format --check .` and `mypy`.
- **Contract:** commit the regenerated `contract.json` and `generated.ts` with the shape change, and
  run `yarn check:contract`.
- **Frontend:** `pnpm test <file>` for the touched tests, then `yarn lint`, `yarn typecheck`,
  `yarn check:untranslated`, `yarn check:import-boundaries` and `yarn build`.
- **e2e:** `e2e/ui-states` mail flows and `yarn --cwd e2e test:unified-shell` (mail specs).
- **Before and after:** rerun stage 0's measurements and record them in `implementation.md`. The
  huge-conversation folder must load within the normal request budget. Small-conversation pages must
  not get slower.

## Rollout

1. Stages 1–3 ship together: the frontend depends on `has_body`. The inline budget is the kill
   switch (D1).
2. Watch `mail-list-read` on the affected account and on a sample of ordinary accounts.
3. Stage 4's compression needs no migration, since legacy values still read. A full rewrite isn't
   needed: values are compressed as they are rewritten, and eviction brings old ones round.
4. Each bug-fix PR in stages 5–7 is independent and can ship on its own.

## Risks

- **Fold mismatch.** The server's heads differ from the client's fold rule. The cost is one fetch,
  not wrong content. Tests in stage 3 pin the common cases.
- **Preview drift.** The JMAP `preview` keeps quoted text, while today's preview strips the quote
  trail. Skeleton previews are never shown: rows read the latest message, which is always a head,
  and folded messages get their bodies before mounting. Keep it that way, and add a test that a
  row's preview comes from a head.
- **Skeleton payload for extreme conversations** (10,000 or more messages): about 3 MB of JSON per
  row in Phase A. Phase B is the answer if this occurs.
- **Classification lag.** Old Inbox mail first seen as a skeleton is categorized by the background
  job, not inline. Its tab can change shortly after the list loads. Today it is classified only
  while its conversation is on a listed page anyway.
