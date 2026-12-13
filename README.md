# MCP write tools with a human in the loop

A working example of letting an AI agent **change real data safely**: a hotel
booking assistant whose write tools (`create_booking`, `cancel_booking`) can
never book, charge or cancel anything until a human clicks **Approve**.

The rule is simple, and it is enforced in code, not in the prompt:

> **Nothing is written unless a human approves it.**

A system-prompt line like "always ask before making changes" guarantees
nothing. The model can skip it, a prompt injection can tell it to skip it, and
another MCP client may never send your prompt at all. So this project puts the
rule in the server.

```
preview  →  approve  →  commit
```

- **Preview.** The write tool returns what *would* change. Nothing is written.
- **Approve.** The user sees a card and clicks Approve, using their own login.
- **Commit.** The server checks everything again, then writes exactly once.

---

## Contents

- [Quick start](#quick-start)
- [Chat with Claude](#chat-with-claude)
- [How it works: one booking, start to finish](#how-it-works-one-booking-start-to-finish)
- [Why the model can never approve](#why-the-model-can-never-approve)
- [Commit once, and safe retries](#commit-once-and-safe-retries)
- [Threats and what stops each one](#threats-and-what-stops-each-one)
- [Project layout](#project-layout)
- [Adding your own write tool](#adding-your-own-write-tool)
- [Settings](#settings)
- [Try it with curl](#try-it-with-curl)
- [Before you use this in production](#before-you-use-this-in-production)
- [Automatic approval, later](#automatic-approval-later)

---

## Quick start

Python 3.10 or newer.

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Run the guided demo. It needs no API key: it starts the server and plays the
model's part with a script, so you can see every safety rule fire.

```bash
python demo.py
```

You will see, in order:

1. Which callers can see which tools.
2. A booking preview, with the database still empty.
3. The user typing `/approve` in the chat, which approves nothing.
4. Four ways to try to approve without the user, each refused.
5. The user clicking Approve, which books and charges once.
6. Five approve requests at the same time, which give one booking and one charge.
7. The price changing after the preview, so the approve is refused.
8. An expired approval, refused.
9. A `cancel_booking` preview where the user clicks Cancel, so nothing changes.
10. The audit log.

Run the tests:

```bash
pytest -q
```

---

## Chat with Claude

Start the server in one terminal:

```bash
python -m hotel_mcp.server
```

In a second terminal, sign in to the Claude API, then start the chat:

```bash
ant auth login   # or set ANTHROPIC_API_KEY
```

```bash
python -m chat_service.cli --user alice
```

Try:

- "Which rooms are free at Seaview Hotel from 12 to 14 March 2027?"
- "Book me a double room there for 2 people."
- Type `/approve <id>` instead of pressing `a`, and see that nothing is booked.
- "Cancel my booking BK-10001."
- Run with `--user carol`. Carol may read but not book, so she gets no write tools.

The terminal plays the part of your app's UI: when a card appears, you press
`a` (Approve) or `c` (Cancel), and that becomes the structured decision.

The chat CLI uses `claude-opus-5-5`; change it with `--model`.

---

## How it works: one booking, start to finish

```mermaid
sequenceDiagram
    participant U as User
    participant C as Chat service
    participant M as Model
    participant S as MCP server
    participant DB as Hotel platform
    U->>C: "Book me a double room..."
    C->>M: message + tools
    M->>S: create_booking(args)  [mcp token]
    S->>DB: read rooms and prices (no writes)
    S-->>M: confirmation_required + preview
    C-->>U: approval card
    U->>C: clicks Approve (structured decision)
    C->>S: POST /approvals/{id}/approve  [user's web token]
    S->>DB: check again, then book + charge (once)
    S-->>C: committed + result
    C->>M: "the user approved; outcome: ..."
    M-->>U: "Done, BK-10001"
```

**a) The user asks, and the model calls the tool**

```json
{
  "tool": "create_booking",
  "args": {"hotel": "Seaview Hotel", "room_type": "double",
           "check_in": "2027-03-12", "check_out": "2027-03-14", "guests": 2}
}
```

**b) The server returns a preview and writes nothing**

```json
{
  "status": "confirmation_required",
  "confirmation_id": "c_2e710758ec15",
  "expires_at": "2026-12-12T06:48:47Z",
  "preview": {
    "title": "Book a double room at Seaview Hotel",
    "changes": [
      {"field": "Hotel",  "after": "Seaview Hotel"},
      {"field": "Room",   "after": "Double, sea view"},
      {"field": "Dates",  "after": "12 Mar 2027 → 14 Mar 2027 (2 nights)"},
      {"field": "Guests", "after": "2"},
      {"field": "Total",  "after": "€240.00"}
    ],
    "side_effects": ["Your saved card ending 4242 will be charged €240.00"],
    "warnings": ["Free cancellation until 10 Mar 2027; after that, 1 night (€120.00) is not refunded"]
  }
}
```

The model can see the `confirmation_id` and describe the preview. But the id
is not a key: on its own it can't approve anything.

**c) The user sees a card and clicks Approve**

```
┌──────────────────────────────────────────────────────────────┐
│ Book a double room at Seaview Hotel                          │
│                                                              │
│ Hotel    Seaview Hotel                                       │
│ Room     Double, sea view                                    │
│ Dates    12 Mar 2027 → 14 Mar 2027 (2 nights)                │
│ Guests   2                                                   │
│ Total    €240.00                                             │
│                                                              │
│ • Your saved card ending 4242 will be charged €240.00        │
│ ⚠ Free cancellation until 10 Mar 2027; after that, 1 night   │
│   (€120.00) is not refunded                                  │
│                                                              │
│ [ Approve ]   [ Cancel ]     expires 2026-12-12T06:48:47Z    │
└──────────────────────────────────────────────────────────────┘
```

The button sends a structured decision to the chat service
(`ChatService.decide(confirmation_id, approved=True)`). Typed text never
approves anything.

**d) The chat service calls the approve route with the user's own login**

```
POST /approvals/c_2e710758ec15/approve
Authorization: Bearer <the user's web-app token>
```

The server then:

1. checks that this user is the one who saw the preview;
2. checks that the approval hasn't expired or been cancelled;
3. builds the preview again. If the price changed or the room sold out, it refuses;
4. claims the approval exactly once, books the room and charges the card in one transaction.

**e) The model is told only the outcome**

```json
{"status": "committed", "confirmation_id": "c_2e710758ec15",
 "result": {"booking_id": "BK-10001", "hotel": "Seaview Hotel", "total": "€240.00"}}
```

**f) The audit log**

```
actor=alice  action=preview  object=create_booking    cid=mcp-ai:c_2e710758ec15
actor=alice  action=commit   object=Booking#BK-10001  cid=mcp-ai:c_2e710758ec15
```

The actor is the human who approved. The `mcp-ai:` tag shows the AI proposed it.

---

## Why the model can never approve

The rule is enforced in three places.

**1. Tools can't carry an approval.** Every tool's schema sets
`additionalProperties: false`, and a tool can't even be declared with a
`confirmation_id` field
([`contracts.py`](hotel_mcp/framework/contracts.py)). The dispatcher also
refuses any call that contains one
([`dispatcher.py`](hotel_mcp/framework/dispatcher.py)).

**2. Approval needs a different token.** Tokens have an audience. The MCP
endpoint accepts only `mcp` tokens. The approve route accepts only `web`
tokens, which are the user's own login
([`auth.py`](hotel_mcp/auth.py), [`server.py`](hotel_mcp/server.py)). The
model and its MCP client only ever hold an `mcp` token, so they can't approve.

**3. Only the person who saw the preview can approve it.** The approval stores
the user id, and the approve route checks it.

On top of that, **write tools are hidden from callers that can't approve.**
Write scope is given only when writes are switched on *and* the token was
issued to a client on the `WRITE_CLIENTS` list (by default just
`chat-service`, which can show the card). Claude Code, Cursor or a mobile app
get read tools only. They can't see the write tools, and calling one is
refused.

```
alice  via chat-service  -> search_rooms, list_my_bookings, create_booking, cancel_booking
alice  via claude-code   -> search_rooms, list_my_bookings
alice  via mobile-app    -> search_rooms, list_my_bookings
carol  via chat-service  -> search_rooms, list_my_bookings
```

---

## Commit once, and safe retries

Users double-click, networks time out, clients retry. **One approval commits
at most once.**

The guard is an atomic claim in [`approvals.py`](hotel_mcp/framework/approvals.py):

```python
def claim(self, approval_id: str, now: float) -> bool:
    try:
        with self.db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO commits (approval_id, status)"
                " SELECT ?, 'in_progress' WHERE EXISTS ("
                "   SELECT 1 FROM approvals WHERE id = ? AND status = 'pending' AND expires_at > ?)",
                (approval_id, approval_id, now),
            )
            return cur.rowcount == 1      # 0 rows: cancelled or expired meanwhile
    except sqlite3.IntegrityError:        # someone else already claimed it
        return False
```

`approval_id` is the primary key, so only the first insert can win.

The claim also checks, **in the same statement**, that the approval is still
pending and not expired. An earlier version checked the status first and
claimed later. A reader found that a Cancel landing between the two was
ignored: Cancel said "cancelled", but the booking was still made and the card
charged. Cancel and the claim now take the same write lock, so exactly one of
them wins. The rule: **the check and the claim must be one atomic step.**

With Redis, the same idea is a small Lua script, or a `WATCH`/`MULTI`
transaction, that sets `commit:<id>` only if the approval's status is still
`pending`. A bare `SET ... NX` stops double commits, but not this race.

There's a second layer: the approval id is passed to the payment as an
**idempotency key** with a `UNIQUE` constraint. If the process crashed after
charging but before saving the result, a later attempt still couldn't charge
twice.

Three more rules:

- **A failed commit is never retried automatically.** If the result is
  unknown (for example a timeout), the server says "unknown", never "nothing
  was changed", and a retry returns that same answer instead of running again.
- **Approvals expire** after 5 minutes (`APPROVAL_TTL_SECONDS`).
- **The preview is checked again at commit.** Each preview has a
  `fingerprint()`: a hash of everything the user agreed to, including the
  total. If anything changes, the commit is refused. The booking itself also
  checks the approved total inside its transaction.

**A trap to watch for:** any retry layer between the model and your server.
A helper that "retries every tool call once, because no tool writes" quietly
breaks this the day you add write tools. The chat service here never retries
a tool call ([`service.py`](chat_service/service.py)).

---

## Threats and what stops each one

| Threat | What stops it |
|---|---|
| A prompt injection tells the model to approve its own change | No tool can approve; `confirmation_id` is refused |
| The model calls the approve route directly | It has no `web` token, so it gets a 401 |
| A `web` token is pasted into an MCP client | The MCP endpoint accepts only `mcp` tokens, so it gets a 401 |
| The user (or a pasted document) types "/approve c_123" | Typed text is a normal message; only `decide()` approves |
| Bob approves Alice's booking | The approval is tied to Alice, so Bob gets a 403 |
| Double-click, or a retry after a timeout | One claim, one booking, one charge |
| The user clicks Cancel while Approve is still checking | The claim needs the approval to still be pending, so Cancel wins and nothing is written |
| The price changes between preview and click | The fingerprint doesn't match, so a 409 |
| The room sells out between preview and click | The preview is rebuilt and refused, so a 409 |
| An approval is left open overnight | It expired after 5 minutes, so a 410 |
| The model invents extra fields, like `price: 1` | The schema rejects unknown fields; the handler only uses named ones |
| Claude Code, Cursor or a mobile app tries to write | No write scope: the tools are hidden and refused |
| Someone flips a write tool to "no approval" | `Tool` refuses to load it, and a test checks every write tool |

Every row has a test in [`tests/`](tests/).

---

## Project layout

```
hotel_mcp/
  booking_api.py        The hotel platform: rooms, bookings, payments. Knows nothing about AI.
  auth.py               Tokens (mcp vs web audience), users, scopes.
  config.py             Every setting that affects safety.
  db.py                 SQLite schema and seed data.
  server.py             MCP endpoint + approve/cancel routes (one Starlette app).
  framework/
    contracts.py        Tool, Preview, Change, Refused. Declaration checks.
    dispatcher.py       The one path for every tool call and every approval.
    approvals.py        Pending approvals + the commit-once claim.
    audit.py            Audit log with the mcp-ai:<id> tag.
  tools/
    bookings.py         search_rooms, list_my_bookings, create_booking, cancel_booking.
chat_service/
  service.py            Holds pending approvals, turns button clicks into approve calls.
  model.py              Claude (Anthropic SDK) and a scripted model for tests.
  cli.py                Terminal chat with approval cards.
demo.py                 Guided offline walkthrough.
scripts/make_token.py   Print demo tokens for curl or other MCP clients.
tests/                  The safety rules as tests.
```

**Who stores what.** The MCP server owns the tools, the approval records, the
commit records and the audit log. It is the only part that writes, and only
through the approve route. The chat service holds the pending cards for the
conversation and the user's web token, which it never sends to the model. The
UI only draws the card and sends the decision.

---

## Adding your own write tool

Once the dispatcher and approve route exist, a new write tool is just a
**preview** and a **handler**. Here is the shape, from
[`tools/bookings.py`](hotel_mcp/tools/bookings.py):

```python
def _preview_create_booking(args, ctx) -> Preview:
    ...                                   # read only: check, price, describe
    return Preview(
        title=f"Book a {room_type} room at {room.hotel}",
        changes=[Change("Room", after=room.description), Change("Total", after=api.euros(total))],
        side_effects=[f"Your saved card ending {last4} will be charged {api.euros(total)}"],
        warnings=[...],
        commit_checks={"total_cents": total},   # checked again at commit
    )

def _create_booking(args, ctx) -> dict:
    booking = api.create_booking(
        ctx.db,
        user_id=ctx.caller.user_id,           # named fields only, never **args
        hotel=args["hotel"], room_type=args["room_type"], ...,
        expected_total_cents=ctx.approved.commit_checks["total_cents"],
        idempotency_key=ctx.idempotency_key,  # the approval id
    )
    return {"object": f"Booking#{booking.ref}", "booking_id": booking.ref, ...}

CREATE_BOOKING = Tool(
    name="create_booking",
    input_schema={..., "additionalProperties": False},
    preview=_preview_create_booking,
    handler=_create_booking,
    mutation=True,                 # approval is required for every write
    destructive=False,
    required_scope=WRITE_SCOPE,
    required_permission="bookings:write",
)
```

Rules for every write tool:

- **The preview must not write.** Not even "hold the room for 5 minutes". If
  you need a hold, make the hold its own write tool.
- **Pass named fields to your platform, never `**args`.** Otherwise the model
  could set any field, such as `price` or `user_id`.
- **Put what must not change in `commit_checks`.** It becomes part of the
  fingerprint and can be checked again inside the write.
- **Pass `ctx.idempotency_key` to anything that must not happen twice.**

The same shape works for almost any write: `create_project`,
`update_car_listing`, `invite_user`, `cancel_order` (set `destructive=True`).

---

## Settings

All read from environment variables (see [`.env.example`](.env.example)).

| Variable | Default | What it does |
|---|---|---|
| `HOTEL_DB` | `hotel.db` | SQLite file |
| `JWT_SECRET` | demo value | Signs the demo tokens. Change it. |
| `WRITES_ENABLED` | `true` | Master switch. `false` hides and refuses every write tool. |
| `WRITE_CLIENTS` | `chat-service` | Clients (token `azp`) that may use write tools. Keep this to clients that can show the card. |
| `APPROVAL_TTL_SECONDS` | `300` | How long an approval stays valid |
| `PUBLIC_URL` | `http://127.0.0.1:8000` | Where the server listens, and where the chat CLI connects |

---

## Try it with curl

```bash
python -m hotel_mcp.server
```

```bash
MCP=$(python scripts/make_token.py alice mcp chat-service)
WEB=$(python scripts/make_token.py alice web web-app)
```

Ask for a preview (this writes nothing):

```bash
curl -s http://127.0.0.1:8000/mcp \
  -H "Authorization: Bearer $MCP" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"create_booking","arguments":{"hotel":"Seaview Hotel","room_type":"double","check_in":"2027-03-12","check_out":"2027-03-14","guests":2}}}'
```

Then approve it with the user's web token (put in the `confirmation_id` from the answer):

```bash
curl -s -X POST http://127.0.0.1:8000/approvals/<confirmation_id>/approve -H "Authorization: Bearer $WEB"
```

Try the same approve with `$MCP` instead of `$WEB`, and you get a 401. Send
the approve twice with `$WEB`, and you get the same booking back both times.

---

## Before you use this in production

This is a teaching example. Keep the design; replace the demo parts:

- **Tokens.** Verify tokens from your identity provider (JWKS, issuer,
  audience) instead of the shared demo secret. Give the MCP server and the web
  app different audiences, as here.
- **Storage.** Keep approvals and commits in Redis or your database, and use
  your platform's real booking and payment APIs. Pass the approval id to your
  payment provider as its idempotency key.
- **Permissions.** Ask your platform for the user's permissions on each call
  instead of a hard-coded user list.
- **Limits.** Add rate limits per user and per conversation.
- **Observability.** Send `preview`, `approved`, `cancelled` and `committed`
  events to your analytics. A high cancel rate means the model misunderstands
  requests.
- **External clients.** If you want Claude Code or Cursor to write later, send
  the user to your own web app to approve (an approval link, or URL-mode
  elicitation). Client-side prompts are useful, but they run on the client and
  guarantee nothing.

---

## Automatic approval, later

Some writes will eventually run without a human, for trusted agents doing
low-risk work. In this example, `Tool` refuses to load a write tool without
approval, on purpose. When you add automatic approval, keep the setting on
each tool, but **let the server decide for each call**. A call should commit
without a card only if all of these pass:

1. the tool is marked as allowed for automatic approval;
2. automatic approval is switched on, with its own flag, for this tenant;
3. the calling client is on an allow-list;
4. the user has a separate "allow automatic changes" permission;
5. the call is within a rate limit.

If any check fails, fall back to the card. Automatic writes also need an
idempotency key from the caller and their own audit tag (for example
`mcp-auto:`), so you can tell them apart from human-approved ones. Start with
changes that are easy to undo, and never with ones that move money or delete
data.

---

## License

MIT. See [LICENSE](LICENSE).
