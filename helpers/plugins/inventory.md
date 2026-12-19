# Plugin & Extension Inventory

Snapshot from `hermes plugins list --json` on 2026-12-19 for Hermes Agent
`v1.0.7` (upstream `364f6582`, Python 3.14.9, install dir `/opt/hermes`).
Full machine-readable list: [`plugins.json`](plugins.json).

## Installed official-catalog plugins (enabled)

Configured in `$HERMES_HOME/config.yaml` under `plugins.enabled`:

| Plugin | Version | Catalog pin | Purpose | Env vars (names only) |
|---|---|---|---|---|
| `google` | 1.1.1 | `official@4ddf7c2c` | Google Gemini model provider (Google AI Ultra plan or Gemini API key). | `GOOGLE_API_KEY` or `GEMINI_API_KEY` |
| `hermes-mobile-app-connector` | 2.0.3 | `official@b9edfe2e` | Push notifications (APNs/FCM via relay, encrypted previews) and paired mobile device capabilities (calendar, reminders, health, contacts, location, alarms, timers). | `HERMES_MOBILE_PUSH_RELAY_URL`, `HERMES_MOBILE_PUSH_INSTALL_KEY` |
| `memory-wiki` | 1.1.4 | `official@a2cd37a6` | Memory Wiki dashboard tab and opt-in native Desktop page: browsable session-history wiki plus read-only Persistent Memory audit panel. | none |
| `qqbot` | 2.0.1 | `official@a2cd37a6` | QQ Bot gateway adapter (official QQ Bot API v2): DMs, groups/guilds, text/media, voice transcription, home-channel cron delivery. | `QQ_APP_ID`, `QQ_CLIENT_SECRET`, `QQ_STT_API_KEY` |
| `weixin` | 2.0.2 | `official@53b5b5b5` | Weixin (personal WeChat) gateway adapter over Tencent iLink Bot API: long-poll inbound, encrypted CDN media. | `WEIXIN_ACCOUNT_ID`, `WEIXIN_TOKEN` |

Desktop extension: `memory-wiki` `v1.1.4` (`/opt/data/desktop-plugins/memory-wiki`,
package source `/opt/data/plugins/memory-wiki/desktop`).

## Enabled bundled plugins (53)

| Category | Plugins (version) | Purpose |
|---|---|---|
| Browser backends (3) | `browser-browser-use` (1.0.0), `browser-browserbase` (1.0.0), `browser-firecrawl` (1.0.0) | Cloud browser backends for the `browser` toolset. |
| Dashboard auth providers (5) | `basic` (1.0.0), `drain` (1.0.0), `nous` (1.0.0), `self-hosted` (1.0.0), `session-token` (1.0.0) | Authentication for the Hermes dashboard / drain-control endpoint. |
| Delegation (1) | `default` (1.0.0) | Default `delegate_task` subagent strategy (inherits config/parent model). |
| Image generation (8) | `deepinfra` (1.0.0), `fal` (1.0.0), `krea` (1.1.0), `meta-ai-image-gen` (1.0.0), `openai` (1.0.0), `openai-codex` (1.0.0), `openrouter` (1.1.0), `xai` (1.0.0) | Image generation backends for the `image_gen` toolset. |
| Platform adapters (21) | `a2a-platform` (1.0.0), `bluebubbles-platform` (1.0.0), `buzz-platform` (1.0.0), `discord-platform` (1.0.0), `email-platform` (1.0.0), `google_chat-platform` (1.0.0), `irc-platform` (1.0.0), `line-platform` (1.0.0), `matrix-platform` (1.0.0), `mattermost-platform` (1.0.0), `ntfy-platform` (1.0.0), `photon-platform` (0.3.0), `raft-platform` (1.0.0), `signal-platform` (1.0.0), `simplex-platform` (1.1.0), `slack-platform` (1.0.0), `sms-platform` (1.0.0), `teams-platform` (1.0.0), `telegram-platform` (1.0.0), `whatsapp-platform` (1.0.0), `whatsapp_cloud-platform` (1.0.0) | Messaging gateway adapters (only configured platforms run). |
| Video generation (4) | `deepinfra` (1.0.0), `fal` (1.0.0), `openrouter` (1.0.0), `xai` (1.0.0) | Video generation backends for the `video_gen` toolset. |
| Web search/extract (11) | `web-brave-free` (1.0.0), `web-ddgs` (1.0.0), `web-exa` (1.0.0), `web-firecrawl` (1.0.0), `web-keenable` (1.0.0), `web-openai-native` (1.0.0), `web-parallel` (1.0.0), `web-perplexity` (1.0.0), `web-searxng` (1.0.0), `web-tavily` (1.0.0), `web-xai` (1.0.0) | Search/extract providers for the `web` toolset (provider selected by key/config). |

## Disabled bundled plugins (not active)

| Plugin | Version | Purpose |
|---|---|---|
| `chronos` | 1.0.0 | NAS-mediated managed cron provider for scale-to-zero hosted agents (inert unless `cron.provider` selects it). |
| `disk-cleanup` | 2.0.0 | Auto-track and clean up ephemeral files created during Hermes runs. |
| `security-guidance` | 0.1.0 | Append security warnings to file-write results for known-dangerous patterns. |

## Notes

- Counts: 58 enabled = 5 official-catalog + 53 bundled; 3 bundled disabled.
- Plugin env vars are listed by name only. Set values in `$HERMES_HOME/.env`
  or via the secret store; never commit them.
