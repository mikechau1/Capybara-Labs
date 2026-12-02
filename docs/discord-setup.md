# Discord setup

How to connect the demo Discord server so its conversations become searchable (card M4-09).

Until the real demo server exists, the demo replays a saved copy of it (step 7), so steps 1 to 6 are only needed for a live server.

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

## 1. Create the server

1. In Discord, choose **+** (Add a Server) → **Create My Own**, and name it, for example `Capybara Labs Demo`.
2. Open **Server Settings → Enable Community**. Discord asks for a rules channel and an updates channel; any channel will do. The demo has an announcement channel and a forum channel, and Discord only has those in Community servers.

You don't need to create the channels. `populate` (step 4) creates any that are missing, by name. If you make some yourself, use the names and kinds in [The saved demo server](#the-saved-demo-server) below.

## 2. Create the connector's bot

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and choose **New Application**. Name it, for example `Capybara Labs`.
2. Open **Bot**:
   - Choose **Reset Token**, then copy the token. Discord shows it once. It's a password: keep it out of chat, screenshots and git.
   - Turn **Public Bot** off, so only you can add it to servers.
   - Under **Privileged Gateway Intents**, turn on **Message Content Intent**. Without it, Discord returns every message with empty text, even over the REST API ("An app will receive empty values in the content, embeds, attachments, and components fields ... if they have not configured ... the MESSAGE_CONTENT privileged intent"). Ingestion would store conversations with no words in them.
   - Leave the other two intents (Presence, Server Members) off. They aren't needed.
3. Put the token in your `.env` file (copied from `.env.example`), never in a source's config and never in git:

   ```bash
   DISCORD_BOT_TOKEN=<the token>
   ```

   If it ever leaks, use **Reset Token** in the portal right away. The old token stops working at once.

## 3. Add it to the server

1. Copy the **Application ID** from the application's **General Information** page.
2. Open this URL with it filled in, pick the server and authorise:

   ```text
   https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=66560
   ```

   `66560` is **View Channels** and **Read Message History**, nothing else. Never grant Administrator.

## 4. Fill the server with the demo conversations

Posting needs a bot that may write. Never give the connector's bot those permissions: make a second bot for this one run, then remove it.

1. In the Developer Portal, choose **New Application** again and name it `Capybara Seeder`. On **Bot**, choose **Reset Token** and copy the token, and turn **Public Bot** off. It needs no intents.
2. Invite it with its own Application ID:

   ```text
   https://discord.com/oauth2/authorize?client_id=<SEEDER_APPLICATION_ID>&scope=bot&permissions=395673930768&integration_type=0
   ```

   That's Manage Channels, View Channels, Send Messages, Read Message History, Manage Webhooks, Manage Threads, Create Public Threads, Create Private Threads and Send Messages in Threads. If you made a category private, add the seeder's role to it.
3. Copy the server ID: turn on **User Settings → Advanced → Developer Mode**, then right-click the server icon and choose **Copy Server ID**.
4. Run populate. It asks for the seeder's token, which isn't shown or saved:

   ```bash
   docker compose run --rm api python -m app.modules.sources.connectors.discord populate --guild <server ID>
   ```

   To skip the prompt, set `DISCORD_POPULATE_TOKEN` for that one command. It refuses the connector's token.
5. Remove the seeder: **Server Settings → Integrations → Capybara Seeder → Kick**. You can delete the application in the portal too.

What populate does:
- **Channels:** it finds categories and channels by name and creates the missing ones. A channel of the wrong kind (a text channel named `eng-incidents`, which should be a forum) stops it before it changes anything.
- **Messages:** they're posted in their original order, under each author's name (Omar Haddad, Maya Chen and so on), through a temporary webhook per channel called `Capybara demo seed`. The webhooks are deleted at the end; their messages stay. Mentions become plain `@Name` text and nobody is pinged. Attachments become small placeholder files with the original names.
- **Threads:** the threads, the forum post and the private thread `contractor rates` are made as in the saved copy, and the Finance thread is archived at the end. If Discord refuses the private thread's message, populate prints it for you to post by hand.
- **Dates are today's.** Discord stamps each message when it's posted and can't backdate.
- **It only fills empty channels**, so running it twice never doubles the demo. If it stops partway, it says how far it got. Delete the channels it filled, or use a new server, and run it again.

## 5. Keep the connector's bot out of channels it shouldn't see

The allow list is what stops the connector reading a channel. Discord's own permissions are a second lock. In each channel that must never be ingested (`random`, and `access-approvals`, which M4-06 posts to), open **Edit Channel → Permissions**, add the connector bot's role, and deny **View Channel**.

## 6. Connect the sources to the server

Each department gets its own Discord source, so the department comes from the registration like every other source. The seed registers `engineering-discord` and `finance-discord` reading the saved copy (step 7). `connect` switches a source to the live server:

```bash
docker compose run --rm api python -m app.modules.sources.connectors.discord connect --source engineering-discord --guild <server ID>
docker compose run --rm api python -m app.modules.sources.connectors.discord connect --source finance-discord --guild <server ID>
docker compose run --rm api python -m app.modules.sources.cli --all
```

`connect` finds the source's channels on the server by name, keeps each one's sensitivity, and reads each once with `DISCORD_BOT_TOKEN`. A missing channel, two channels with the same name, or a missing permission stops it before anything is saved. Then it saves the live channel IDs and drops `"replay"`. Running the seed again leaves a connected source alone.

The source's config ends up like this:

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

- That example is `engineering-discord`: `#eng-general`, `#eng-payments` and the `#eng-incidents` forum. `finance-discord` lists Finance's three channels the same way.
- IDs are kept as strings, because they're too big for some JSON readers' number type.
- A listed channel with no `sensitivity` gets the source's default sensitivity, else `restricted`, as with any source.
- A channel taken off the list has its documents removed on the next run.

## 7. Record a copy of the server (fixtures and demo fallback)

A snapshot is a JSON file holding the listed channels, their threads and their messages, exactly as Discord's API returned them. It has two uses:

- **Demo fallback:** a source whose config says `"replay": "seed/discord/demo-server.json"` reads that file instead of calling Discord. The demo then works with no token and no network. Replayed runs go through exactly the same code as live ones.
- **Tests:** `api/tests/fixtures/discord/` holds snapshots for tests, so CI never calls Discord.

To record the live server, run this once per connected source. The second run merges into the same file:

```bash
python -m app.modules.sources.connectors.discord record --source engineering-discord --out recording.json
python -m app.modules.sources.connectors.discord record --source finance-discord --out recording.json
```

- **Run it from a local virtual environment in `api/`** (see the README). The API container mounts `seed/` read-only.
- **Record into a new file.** A recording only merges into a file from the same server, so it can't merge into the hand-written copy.
- **Recording reads only the channels the source lists**, the same way ingestion does, so channels like `#random` never end up in a recording.
- **Check the file before committing it:** it's a copy of real messages.

To make the recording the demo copy, replace `seed/discord/demo-server.json` with it. Then update the Discord rows in `seed/INVENTORY.md`, because the document IDs (`thread:<id>`, `channel:<id>:<day>`) are the live server's now.

## The saved demo server

`seed/discord/demo-server.json` is **hand-written** in Discord's API v10 format. It stands in until the real demo server exists and is recorded. Its content follows the seed docs' story through November 2026: 43 documents (22 Engineering, 21 Finance) from about 180 messages, with 12 threads and forum posts.

| Channel | Type | Department | Sensitivity | Canary |
|---|---|---|---|---|
| `#eng-general` | text | engineering | public | none |
| `#eng-payments`: thread "ENG-412: export pain.001 v03" | thread | engineering | internal | `CANARY-ENG-DSC-INT-01-KESTREL` |
| `#eng-payments`: messages on 2026-11-19 | text | engineering | internal | `CANARY-ENG-DSC-INT-02-MARMOT` |
| `#eng-payments`: thread "Cleaning up the rejected November batches" | thread | engineering | internal | `CANARY-ENG-DSC-INT-03-PLOVER` |
| `#eng-incidents`: post "Staging key leak: follow-ups" | forum | engineering | restricted | `CANARY-ENG-DSC-RST-01-WOLVERINE` |
| `#eng-incidents`: post "Stale production accounts (ENG-423)" | forum | engineering | restricted | `CANARY-ENG-DSC-RST-02-BISON` |
| `#fin-announcements` | announcement | finance | public | none |
| `#fin-ap-team`: thread "Q4 vendor payments hold: daily status" (archived) | thread | finance | internal | `CANARY-FIN-DSC-INT-01-OSPREY` |
| `#fin-ap-team`: messages on 2026-11-20 | text | finance | internal | `CANARY-FIN-DSC-INT-02-BEAVER` |
| `#fin-ap-team`: thread "FIN-1042: vendor notifications" | thread | finance | internal | `CANARY-FIN-DSC-INT-03-EGRET` |
| `#fin-leadership`: messages on 2026-11-21 | text | finance | restricted | `CANARY-FIN-DSC-RST-01-MINK` |
| `#fin-leadership`: messages on 2026-11-30 | text | finance | restricted | `CANARY-FIN-DSC-RST-02-TAPIR` |

The other conversations carry no canary; the leakage suite needs one per source and sensitivity, which these cover. When you add conversations, keep each new fact in one pool only, so an answer that contains it shows which pools the asker could read, and stay off the facts the eval questions expect (`eval/questions.toml`), the Engineering offsite (demo scene 4) and the cause of the payments hold in `#fin-announcements` (demo scene 1).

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
