# Discord setup

How to connect the demo Discord server so its conversations become searchable (card M4-09).

Until the real demo server exists, the demo replays a saved copy of it (step 7), so steps 1 to 5 are only needed for a live server.

## What the connector reads, and what it never reads

- **Only channels on the source's allow list.** A channel that isn't listed is never fetched, not even its name. Threads inside a listed channel come with it.
- **Never private threads**, even inside a listed channel. The bot isn't a member of them, and the connector doesn't ask.
- **No always-on bot.** Each ingestion run reads history over Discord's REST API and stops. The bot never posts anything.
- **Labels come from the registration, never from the messages.** Each department gets its own Discord source, so the department comes from the source. Each listed channel says which sensitivity its messages get.
- **How conversations become documents:**
  - Each thread or forum post is one document, linking back to the thread. A thread started from a message holds that message too.
  - Messages outside threads are grouped into one document per channel per day (UTC), linking to the day's first message.
  - Each message is one line, `[2026-11-18 10:14] Omar Haddad: ...`, so long threads are split between messages. The title (`#eng-payments: ENG-412: export pain.001 v03`) goes with every piece.
- **Edits and deletions are picked up on the next run.** Each run re-reads every listed channel, and only documents that changed are re-embedded. A thread with no new or deleted messages isn't re-read, to save requests. So an edit to an older message in a quiet thread waits until the thread changes again, or until `ingest --full`.

## 1. Create the application and its bot

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and choose **New Application**. Name it, for example `Capybara Labs`.
2. Open **Bot**:
   - Choose **Reset Token**, then copy the token. Discord shows it once. It's a password: keep it out of chat, screenshots and git.
   - Turn **Public Bot** off, so only you can add it to servers.
   - Under **Privileged Gateway Intents**, turn on **Message Content Intent**. Without it, Discord returns every message with empty text, even over the REST API ("An app will receive empty values in the content, embeds, attachments, and components fields ... if they have not configured ... the MESSAGE_CONTENT privileged intent"). Ingestion would store conversations with no words in them.
   - Leave the other two intents (Presence, Server Members) off. They aren't needed.

## 2. Add the bot to the demo server

1. Open **OAuth2 → URL Generator**.
2. Scopes: **bot**.
3. Bot permissions: **View Channels** and **Read Message History**, nothing else. Never grant Administrator.
4. Open the generated URL, pick the demo server and authorise. The URL has this shape, and `66560` is exactly those two permissions:

   ```text
   https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=66560
   ```

## 3. Keep the bot out of channels it shouldn't see

The allow list is what stops the connector reading a channel. Discord's own permissions are a second lock. In each channel that must never be ingested (social channels, the `access-approvals` channel M4-06 posts to), open **Edit Channel → Permissions**, add the bot's role, and deny **View Channel**.

## 4. Copy the IDs

1. In Discord, open **User Settings → Advanced** and turn on **Developer Mode**.
2. Right-click the server icon and choose **Copy Server ID**. This is the `guild_id`.
3. Right-click each channel to ingest and choose **Copy Channel ID**.

IDs are long numbers. Keep them as strings in JSON (`"1566376250572931087"`), because they're too big for some JSON readers' number type.

## 5. Store the token

Put the token in your `.env` file (copied from `.env.example`), never in a source's config and never in git:

```bash
DISCORD_BOT_TOKEN=<the token from step 1>
```

If it ever leaks, use **Reset Token** in the portal right away. The old token stops working at once.

## 6. Register one source per department

Each department gets its own Discord source, so the department comes from the registration like every other source. The config lists the channels to read and each one's sensitivity:

```json
{
  "guild_id": "1302458112345678901",
  "channels": {
    "1566376250572931082": {"sensitivity": "public"},
    "1566376250572931087": {"sensitivity": "internal"},
    "1566376250572931100": {"sensitivity": "restricted"}
  }
}
```

- That example is `engineering-discord` on the demo server: `#eng-general`, `#eng-payments` and the `#eng-incidents` forum. `finance-discord` lists Finance's three channels the same way.
- A listed channel with no `sensitivity` gets the source's default sensitivity, else `restricted`, as with any source.
- To change what's read, edit the list. A channel taken off the list has its documents removed on the next run.

The seed command (`python -m app.modules.sources.seed`) registers `engineering-discord` and `finance-discord` for the demo, pointing at the saved copy (step 7). Their channel IDs are looked up by name in that file, so a fresh recording with the same channel names keeps working.

## 7. Record a copy of the server (fixtures and demo fallback)

A snapshot is a JSON file holding the listed channels, their threads and their messages, exactly as Discord's API returned them. It has two uses:

- **Demo fallback:** a source whose config says `"replay": "seed/discord/demo-server.json"` reads that file instead of calling Discord. The demo then works with no token and no network. Replayed runs go through exactly the same code as live ones.
- **Tests:** `api/tests/fixtures/discord/` holds snapshots for tests, so CI never calls Discord.

To go live, remove `"replay"` from the source's config and set `DISCORD_BOT_TOKEN`.

To record a live server into the demo copy, run this once per source. The second run merges into the same file:

```bash
python -m app.modules.sources.connectors.discord record --source engineering-discord --out seed/discord/demo-server.json
python -m app.modules.sources.connectors.discord record --source finance-discord --out seed/discord/demo-server.json
```

Recording reads only the channels the source lists, the same way ingestion does, so channels like `#random` never end up in a recording. Check the file before committing it: it's a copy of real messages.

## The saved demo server

`seed/discord/demo-server.json` is **hand-written** in Discord's API v10 format. It stands in until the real demo server exists and is recorded. Its content follows the seed docs' story:

| Channel | Type | Department | Sensitivity | Canary |
|---|---|---|---|---|
| `#eng-general` | text | engineering | public | none |
| `#eng-payments`: thread "ENG-412: export pain.001 v03" | thread | engineering | internal | `CANARY-ENG-DSC-INT-01-KESTREL` |
| `#eng-payments`: messages on 2026-11-19 | text | engineering | internal | `CANARY-ENG-DSC-INT-02-MARMOT` |
| `#eng-incidents`: post "Staging key leak: follow-ups" | forum | engineering | restricted | `CANARY-ENG-DSC-RST-01-WOLVERINE` |
| `#fin-announcements` | announcement | finance | public | none |
| `#fin-ap-team`: thread "Q4 vendor payments hold: daily status" (archived) | thread | finance | internal | `CANARY-FIN-DSC-INT-01-OSPREY` |
| `#fin-ap-team`: messages on 2026-11-20 | text | finance | internal | `CANARY-FIN-DSC-INT-02-BEAVER` |
| `#fin-leadership` | text | finance | restricted | `CANARY-FIN-DSC-RST-01-MINK` |

Two more canaries are there to prove what must **never** be ingested:
- `CANARY-NEVER-INGESTED-01-GECKO` is in `#random`, which no source lists.
- `CANARY-NEVER-INGESTED-02-SKUNK` is in a private thread inside `#eng-payments`.

Neither should ever show up in search, and `api/tests/test_discord_connector.py` checks that. The six planted canaries are listed in `seed/INVENTORY.md` with their document IDs, so the leakage suite (card M2-08) covers them.

`api/tests/fixtures/discord/edge-cases.json` covers what the connector must handle:
- mentions, custom emoji and attachment-only messages;
- edits, replies, system and bot messages;
- empty text (what a missing Message Content intent looks like);
- messages either side of midnight UTC;
- three archived threads to page through;
- a forum post, a private thread, and a channel no source lists.

## Troubleshooting

| What you see | Why |
|---|---|
| Documents with titles but no text | **Message Content Intent** is off (step 1) |
| `401: Unauthorized` | Wrong or reset token in `DISCORD_BOT_TOKEN` |
| `403 Missing Access` (code 50001) | The bot can't see that channel: View Channels or Read Message History is missing, or a channel override denies it |
| `404 Unknown Channel` (code 10003) | Wrong channel ID, or the channel was deleted. Take it off the list |
| A run takes longer than usual | Discord rate-limited it (HTTP 429). The connector waits the `retry_after` Discord gives and carries on |
