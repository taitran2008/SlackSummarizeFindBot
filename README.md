# Slack Summary Bot

A Slack bot that reads recent conversations and DMs you a clean summary.
Built with Python (`slack_bolt`) and an OpenAI-compatible LLM. The default
configuration uses [MiniMax](https://www.minimaxi.com/) (`MiniMax-M2.7`),
but you can point it at OpenAI, Together, Groq, or any other compatible
endpoint by changing `OPENAI_BASE_URL` and `OPENAI_MODEL` in `.env`.

## What it does

Three ways to talk to the bot. Everything is private to you.

**1. Slash commands** (Slack never shows these to anyone else):
- `/summarize` → last 24 days in this channel
- `/summarize 7` → last 7 days, max 90
- `/summarize aurora migration` → topic-scoped summary across the index
- `/find auth rotation` → semantic search results

**2. DM the bot** (most private — no public footprint at all):
Open a 1:1 DM with the bot and just chat:
- `summarize #engineering 7` → time-window summary of #engineering
- `summarize #engineering` → default 24 days
- `summarize aurora migration` → topic summary across the index
- `find auth rotation` → semantic search
- `help` → full command list

**3. @mention in a channel** (the mention itself is visible, but the
summary is still DM'd):
- `@SummaryBot 14` → 14-day summary of the channel
- `@SummaryBot` inside a thread → summarizes the thread

The bot keeps the index live by listening to `message` events as people post,
edit, and delete. Run `python ingest.py` once to backfill prior history.

> **Privacy note.** Slash commands are 100% private — Slack never shows your
> command text to anyone in the channel. DMs are entirely 1:1. The only
> publicly visible interaction is `@SummaryBot` mentions, which other people
> in the channel can see. If you don't want any public trace, use the DM
> mode or slash commands.

## Project layout

```
Slackbot/
├── app.py                    # Slack event handlers + Socket Mode entrypoint
├── summarizer.py             # LLM summarization (OpenAI-compatible)
├── embeddings.py             # MiniMax embeddings client
├── rag_store.py              # Chroma persistent store + chunking + search
├── ingest.py                 # CLI to backfill Slack history into Chroma
├── requirements.txt
├── .env.example              # copy to .env and fill in
├── slack-app-manifest.yaml   # paste into Slack to create the app
├── data/chroma/              # local vector index (created on first run)
└── README.md
```

## Setup

### 1. Create the Slack app

1. Go to <https://api.slack.com/apps> → **Create New App** → **From a manifest**.
2. Pick your workspace, then paste the contents of `slack-app-manifest.yaml`.
3. Review and click **Create**.
4. In **Basic Information** → **App-Level Tokens**, click **Generate Token and
   Scopes**, add the `connections:write` scope, and save the token. This is
   your `SLACK_APP_TOKEN` (starts with `xapp-`).
5. In **OAuth & Permissions**, click **Install to Workspace**. After
   approving, copy the **Bot User OAuth Token** (`xoxb-...`). This is your
   `SLACK_BOT_TOKEN`.
6. In **Socket Mode**, confirm it's **enabled**.
7. (Optional) Invite the bot to the channels you want it to read:
   `/invite @SummaryBot` in each channel.

### 2. Get an LLM key

By default the bot uses MiniMax. Get a key at
<https://www.minimaxi.com/> and put it in `.env` as `OPENAI_API_KEY`.

To use a different OpenAI-compatible provider, change two env vars:

| Provider  | `OPENAI_BASE_URL`                  | `OPENAI_MODEL`     |
|-----------|------------------------------------|--------------------|
| MiniMax   | `https://api.minimax.io/v1`        | `MiniMax-M2.7`     |
| OpenAI    | *(unset / default)*                | `gpt-4o-mini`      |
| Together  | `https://api.together.xyz/v1`      | a Together model   |
| Groq      | `https://api.groq.com/openai/v1`   | a Groq model       |

### 3. Configure the local environment

```bash
cd /Users/tytran/VDT/slack-bot/Slackbot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# then edit .env and fill in:
#   SLACK_BOT_TOKEN, SLACK_APP_TOKEN, OPENAI_API_KEY
```

### 4. Backfill the index (optional but recommended)

This pulls history into the local Chroma store so `/find` and topic-mode
`/summarize` have something to search. Skip it if you only want time-window
summaries.

```bash
python ingest.py --days 90        # all channels the bot is in
python ingest.py --channel C0123  # one channel only
python ingest.py --stats          # show how many chunks are indexed
```

### 5. Run the bot

```bash
python app.py
```

You should see `Starting Slack summarizer bot in Socket Mode`. The bot is
now listening — try:

- `/summarize 7` in a channel → time-window summary, DM'd to you
- `/find <topic>` anywhere → top semantic matches
- `/summarize <topic>` → topic-scoped summary across the index

Live `message` events keep the index in sync as people post, edit, or
delete; new messages are embedded the moment they arrive.

## Notes

- **Privacy.** The bot only reads channels it has been invited to. Summaries
  are DM'd, so they're not visible to anyone else. `/find` results are
  filtered to channels the *requester* is a member of, so the index can't
  leak content to people who shouldn't see it.
- **History window.** Slash command and mention both accept a number of days,
  e.g. `/summarize 7` or `@SummaryBot 30`. Default is 24 days, max is 90.
  Internally there's also a 5,000-message safety cap (`MAX_MESSAGES` in
  `app.py`) so very busy channels don't blow up the prompt.
- **Threads.** Mentioning the bot inside a thread summarizes that thread
  specifically.
- **Cost.** Summaries are short OpenAI calls; with `gpt-4o-mini` they're
  fractions of a cent each.

## Deploy

The bot uses Slack **Socket Mode**, which means it only needs *outbound*
internet access — there's no inbound webhook, no public domain, no TLS to
manage. You can run it anywhere a container can run.

### Option 1 — Docker Compose (simplest, works on any host)

```bash
# 1. Make sure .env is filled in (Slack tokens + MiniMax key).
# 2. Build and start:
docker compose up -d --build

# 3. Backfill the index (one-shot):
docker compose run --rm ingest --days 90

# 4. Watch logs:
docker compose logs -f
```

The Chroma index lives in `./data` on the host (mounted into `/data` in the
container), so it survives image rebuilds and restarts. `restart: unless-stopped`
brings the bot back after crashes/reboots.

To update after pulling new code: `docker compose up -d --build`.

### Option 2 — Plain Docker

```bash
docker build -t slack-summary-bot .
docker run -d --name slack-bot \
  --restart unless-stopped \
  --env-file .env \
  -v "$(pwd)/data:/data" \
  slack-summary-bot

# One-shot ingest:
docker run --rm --env-file .env -v "$(pwd)/data:/data" \
  slack-summary-bot python ingest.py --days 90
```

### Option 3a — One-shot deploy to a remote VPS (Contabo / any SSH host)

`deploy.sh` builds the image for `linux/amd64` (so it runs on any x86_64
server even from an Apple Silicon Mac), saves it to a gzipped tarball,
SCPs the tarball + `.env` + the production compose file to the host,
loads the image there, and (re)starts the container.

**One-time setup (on your laptop):**

```bash
cp deploy.config.example deploy.config
# Edit deploy.config: SSH_HOST, SSH_USER (default root), SSH_PORT (default 22),
# REMOTE_DIR (default /root/SlackBot), and SSH_KEY if you use a non-default key.

cp .env.example .env
# Fill in real Slack tokens and your MiniMax key.
```

**Every deploy:**

```bash
./deploy.sh
```

The script:

1. Validates `deploy.config` and `.env` (catches placeholder values like
   `xoxb-...` before wasting time on a build).
2. Runs `docker buildx build --platform linux/amd64 --load`.
3. `docker save | gzip` → `slack-summary-bot.tar.gz`.
4. SCPs the tarball, `docker-compose.prod.yml` (renamed to
   `docker-compose.yml` on the server), and `.env` to `REMOTE_DIR`.
5. SSHs in, runs `docker load` and `docker compose up -d`.
6. Cleans up the local tarball.

**Prereqs on the remote host:** Docker + Docker Compose v2. Install once:

```bash
ssh root@your-vps 'curl -fsSL https://get.docker.com | sh'
```

**Post-deploy operations:**

```bash
# Tail logs
ssh root@your-vps 'cd /root/SlackBot && docker compose logs -f'

# Backfill the index after the bot is invited to channels
ssh root@your-vps 'cd /root/SlackBot && docker compose run --rm ingest --days 90'

# Restart without rebuilding
ssh root@your-vps 'cd /root/SlackBot && docker compose restart'
```

### Option 3b — Cloud VM (DigitalOcean, EC2, Hetzner, etc.)

A `$5/month` droplet is plenty. Steps:

1. SSH in, install Docker (`curl -fsSL https://get.docker.com | sh`).
2. `git clone` (or `scp`) this folder onto the VM.
3. Create `.env` on the VM (don't commit secrets — copy by hand or use
   `scp .env user@host:~/Slackbot/`).
4. `docker compose up -d --build`.

That's it. The bot establishes a WebSocket to Slack and runs forever.

### Option 4 — PaaS (Fly.io / Railway / Render)

Any Docker-friendly PaaS works because there's no public HTTP surface to
configure. Fly.io example:

```bash
fly launch --no-deploy            # creates fly.toml from the Dockerfile
fly secrets set SLACK_BOT_TOKEN=xoxb-... \
                SLACK_APP_TOKEN=xapp-... \
                OPENAI_API_KEY=sk-...
fly volumes create slackbot_data --size 1
# add to fly.toml: [mounts] source = "slackbot_data" destination = "/data"
fly deploy
```

### Test it in Slack after deploy

Once `deploy.sh` finishes, walk through this checklist to confirm the
integration is healthy.

**1. Confirm the container is running**

```bash
ssh root@your-vps 'cd /root/SlackBot && docker compose ps'
ssh root@your-vps 'cd /root/SlackBot && docker compose logs --tail 30'
```

You should see a line like `Starting Slack summarizer bot in Socket Mode`
and no Python tracebacks. If you see `auth_test failed`, your
`SLACK_BOT_TOKEN` is wrong. If you see a Socket Mode connection error,
your `SLACK_APP_TOKEN` is wrong or doesn't have `connections:write`.

**2. Invite the bot to a real channel**

In Slack, in any channel you want to summarize:

```
/invite @SummaryBot
```

Without this, every other test will return `not_in_channel`.

**3. Test the slash command (private — only you see this)**

```
/summarize 7
```

Within a few seconds you should receive a DM titled
`📝 Summary of #channel-name over the last 7 days (N messages)` with the
LLM-generated summary. If nothing happens, check `docker compose logs`
on the server.

**4. Test the `@mention` flow**

```
@SummaryBot 14
```

You'll see an ephemeral "I sent the summary to your DMs" reply in-channel,
and the actual summary lands in your DMs.

**5. Test DM mode (most private)**

Open a 1:1 DM with the bot and send:

```
help
```

You should get the help message back. Then try:

```
summarize #engineering 7
find <some real keyword from your channel>
```

(Use `#` and select a channel from Slack's auto-complete so it sends a
real channel reference, not just text.)

**6. Backfill the index, then test RAG**

`/find` and topic-mode `/summarize` only return matches that are *in the
index*. Live ingest only catches messages posted *after* deploy, so to
search history you need to backfill once:

```bash
ssh root@your-vps 'cd /root/SlackBot && docker compose run --rm ingest --days 90'
```

Then test:

```
/find aurora migration       (or any topic that's actually been discussed)
/summarize aurora migration  (topic-scoped summary across the index)
```

Confirm the index size with:

```bash
ssh root@your-vps 'cd /root/SlackBot && docker compose run --rm ingest --stats'
```

**7. Verify live sync**

Post a message in an indexed channel, then a minute later run
`docker compose run --rm ingest --stats`. The count should have increased
by one. (Edits and deletes also flow through.)

If any of these steps fail, the troubleshooting section below covers the
common cases. The single most useful debugging command is:

```bash
ssh root@your-vps 'cd /root/SlackBot && docker compose logs -f bot'
```

### Operational notes

- **One instance only.** Each Slack App-Level Token allows up to 10 Socket
  Mode connections, but for a personal bot just run a single replica —
  don't horizontally scale or you'll get duplicate handlers responding to
  the same event.
- **Persist `/data`.** That's where the Chroma index lives. Without a
  volume, every restart wipes your search history.
- **Catch-up after downtime.** Live `message` events are missed while the
  container is down. After any extended outage, run a quick backfill:
  `docker compose run --rm ingest --days 7`. Re-ingest is idempotent.
- **Secrets.** `.env` is in `.dockerignore`, so it's never baked into the
  image — `env_file: .env` injects it at runtime instead. For PaaS use the
  platform's secret store (Fly secrets, Railway variables, etc.).
- **Image size.** Multi-stage build keeps it ~400–600 MB; most of that is
  chromadb and its native deps.

## Troubleshooting

- *`channel_not_found` / `not_in_channel`* — invite the bot to the channel:
  `/invite @SummaryBot`.
- *Slash command does nothing* — check the terminal where `app.py` runs for
  errors, and make sure Socket Mode is enabled in Slack.
- *`OPENAI_API_KEY is not set`* — your `.env` isn't being loaded; confirm the
  file lives next to `app.py`.
- *`/find` returns "No matches"* — the index may be empty. Run
  `python ingest.py --stats` to confirm, then `python ingest.py --days 90`
  to backfill.
- *Embedding error mentioning model name* — MiniMax's embedding model is
  `embo-01` by default; if MiniMax has renamed it (or you're on a
  different provider), update `EMBEDDING_MODEL` in `.env`.
- *Index is stale* — live sync handles new messages, but if you suspect
  drift, just rerun `python ingest.py --days 30`. Upserts are idempotent.
