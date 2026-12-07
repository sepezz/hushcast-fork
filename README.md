<p align="center">
  <img src="frontend/public/icon-512.png" alt="Hushcast logo" width="120" />
</p>

<h1 align="center">Hushcast</h1>

Hushcast is a self-hosted podcast ad remover. Add a show and Hushcast transcribes new episodes, finds ads and sponsor reads, cuts those sections, and publishes the finished episodes to a private RSS feed. Subscribe in a podcast app that accepts custom RSS URLs.

<p align="center">
  <img src="docs/screenshots/dashboard.png" alt="Hushcast podcast library showing four sample shows, processed episode counts, and private RSS copy buttons" width="1000" />
</p>

## What you can do

- **Manage your library.** Search for shows by name or paste an RSS URL. Queue older episodes on demand and [automatically exclude episodes by title](#automatically-exclude-episodes).
- **Follow episode processing.** See each stage and expand the latest step logs. Compatible Whisper servers can report detailed, resumable transcription progress.
- **Review and correct ad cuts.** Jump between flagged blocks in the transcript, mark missed ads, and restore show content that was flagged by mistake. Choose **Reprocess → Re-remove ads** to apply corrections to the audio. Review distilled hints before applying them to future episodes of that show.
- **Choose your AI providers.** Use OpenAI-compatible transcription and chat services. Choose candidate detection with optional verification or scan the entire transcript in one structured request. Configurable Gemini quota safeguards can defer work and resume automatically.
- **Keep feeds private.** Finished episodes appear in token-protected feeds with their original episode IDs. The web account supports optional authenticator-based two-factor authentication. SMTP alerts can report failures, outages, and recoveries. [Two-factor setup](docs/two-factor-authentication.md) · [Email alerts](docs/email-notifications.md)

### Episode progress and transcript review

Screenshots use sample podcast data.

<p align="center">
  <img src="docs/screenshots/episode-progress.png" alt="Episode page showing original and processed duration, time removed, and the processing stages" width="1000" />
</p>

<p align="center">
  <img src="docs/screenshots/transcript.png" alt="Transcript with flagged ad blocks and an overview for jumping to each block" width="1000" />
</p>

## Getting started

### 1. Build and start the fork

Clone or download this repository and open its directory.

Docker Compose builds the fork from this checkout. Open the web UI at `http://localhost:4874` for a local trial. For a remote HTTPS deployment, copy `.env.example` to `.env` and set `HUSHCAST_PUBLIC_URL` to the URL your podcast app will use. Set `HUSHCAST_ALLOWED_ORIGIN` to the external browser origin, including any non-default port, and set `HUSHCAST_SECURE_COOKIES=true`. Keep `/config` and `/data` on persistent storage for the database, settings, audio, and transcripts.

```bash
docker compose up -d --build
```

The container defaults to UID and GID 1000. Set `PUID` and `PGID` in the Compose environment if your host volumes need a different owner. If you change those values later, update ownership of existing files on the host.

### 2. Configure transcription and ad detection

Open the web UI and create your account. In **Settings**, configure **Transcription** and **Ad detection** independently.

| Setting | What to enter |
|---|---|
| Transcription | An OpenAI-compatible transcription base URL, model, and API key if required. Enable word timestamps if your provider supports them. |
| Legacy detection | An OpenAI-compatible chat completions base URL, model, and API key if required. You can enable candidate verification for a second pass before cutting. |
| Whole episode inventory | The provider's base URL and model. If it needs an API key, mount it as a read-only file and enter its container path in **Ad detection**. For Gemini, set the local quota safeguards to match your project's limits. |

Use **Test connection** where available to check the provider settings.

### 3. Add a podcast and subscribe

1. From **Podcasts**, search by name or paste the show's RSS URL.
2. Wait for a new episode to finish or queue a back-catalogue episode from the show's page.
3. Choose **Copy feed URL** and add the private URL in your podcast app.

### Automatically exclude episodes

1. In **Podcasts**, open the show and expand **Feed settings**.
2. In **Exclude episode titles containing**, enter one phrase per line. For example, put `Bonus episode` and `Trailer` on separate lines.
3. Click **Save**.

A title containing any of those phrases matches, regardless of capitalisation. Hushcast skips matching episodes during processing and hides them from the private RSS feed, including episodes it already processed. The rules apply to existing and future episodes of that show. Remove a phrase and save to allow those episodes again.

## Details

### Authentication

The web UI and API require a login (created on first visit, changeable under **Settings → Account**). If a reverse proxy already authenticates the UI, disable the built-in login with `HUSHCAST_AUTH=disabled`.

### Reverse proxy

Podcast clients can't log in, so if your proxy adds its own auth layer, these routes must be reachable **without** it:

- **`/p/*`**: the served feeds and episode audio. They're self-protected by the secret token in the path (shown in Settings, regenerable). Pass `Range` request headers through untouched. Clients use them to stream and seek.
- **`/healthz`** (optional): only if you point external uptime monitoring at it.

Keep the UI and API behind your authentication layer. For HTTPS, set `HUSHCAST_ALLOWED_ORIGIN` to the external browser origin and enable `HUSHCAST_SECURE_COOKIES`.

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `HUSHCAST_PUBLIC_URL` | `http://localhost:4874` | External base URL, baked into feed/enclosure URLs |
| `HUSHCAST_CONFIG_DIR` | `./config` (`/config` in Docker) | SQLite DB + settings |
| `HUSHCAST_DATA_DIR` | `./data` (`/data` in Docker) | Audio, transcripts, scratch |
| `HUSHCAST_PORT` | `4874` | Listen port inside the container (Docker only) |
| `HUSHCAST_AUTH` | `enabled` | Set to `disabled` only when a reverse proxy already protects the app |
| `HUSHCAST_LOG_LEVEL` | unset | Debug override. Normally change the log level from the UI instead |
| `HUSHCAST_ALLOWED_ORIGIN` | `http://localhost:4874` | Browser origin allowed to make state-changing API requests |
| `HUSHCAST_SECURE_COOKIES` | `false` | Mark session cookies secure for HTTPS |
| `HUSHCAST_TOTP_KEY_FILE` | unset | Path to the mounted encryption key for two-factor authentication |
| `HUSHCAST_SMTP_PASSWORD_FILE` | unset | Path to the mounted SMTP password file |

Everything else is runtime settings, edited in the web UI and stored in the database.

### Development

Install [uv](https://docs.astral.sh/uv/), Node 24 (see `.node-version`), and ffmpeg. Set `HUSHCAST_ALLOWED_ORIGIN=http://localhost:5173` for the backend when opening the Vite frontend at that address.

```bash
uv sync                       # install backend deps
uv run pytest                 # unit tests
uv run uvicorn hushcast.main:app --reload --port 4874   # backend

cd frontend
npm install
npm run dev                   # Vite dev server, proxies /api and /p to :4874
```

Config comes from `HUSHCAST_*` env vars or a `.env` file (see `.env.example`).

The database migrates itself to head on startup. After changing `models.py`, generate a migration against an up-to-date dev database and commit it with the model change:

```bash
uv run alembic revision --autogenerate -m "describe the change"
uv run alembic upgrade head        # or just restart the app
```

## Upstream

This fork is based on [msitt/hushcast](https://github.com/msitt/hushcast). The [public mirror](https://github.com/sepezz/hushcast-fork) is updated from checked source after CI passes.

## License

[AGPL-3.0](LICENSE)
