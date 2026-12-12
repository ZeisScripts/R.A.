# R.A. — Security & Community Bot

R.A. is a Discord server-management bot with owner-only prefix commands, automatic moderation signals, configurable honeypots, leveling, and community tools.

## Start

- Build command: `pip install -r requirements.txt`
- Start command: `python bot.py`
- Python: 3.11 recommended

Required environment variables:

| Variable | Purpose |
| --- | --- |
| `TOKEN` | Discord bot token |
| `OWNER_ID` | Discord user ID allowed to run prefix commands |
| `SUPABASE_URL` | HTTPS URL of the Supabase project used for key storage |
| `SUPABASE_SERVICE_KEY` | Supabase service-role key; keep secret and never expose it to Discord users |

Recommended:

| Variable | Purpose |
| --- | --- |
| `LOG_CHANNEL_ID` | Private security and moderation log channel |
| `WELCOME_CHANNEL_ID` | Welcome message channel |
| `GOODBYE_CHANNEL_ID` | Goodbye message channel |
| `DATA_FILE` | Existing bot state JSON file; defaults to `bot_data.json` |
| `RA_DATA_FILE` | R.A. feature state JSON file; defaults to `ra_features.json` |
| `RA_ADVANCED_DATA_FILE` | Advanced security and management state; defaults to `ra_advanced.json` |
| `RA_STAFF_ROLE_ID` | Staff role that can view and close private support tickets; required to open tickets |
| `RA_TICKET_CATEGORY_ID` | Optional category ID where R.A. creates support tickets |
| `RA_UNVERIFIED_ROLE_ID` | Role assigned to new members while verification is active; defaults to `1580955670780444824` |
| `RA_VERIFIED_ROLE_ID` | First role assigned after verification; defaults to `1580955898724225064` |
| `RA_VERIFICATION_MEMBER_ROLE_ID` | Second role assigned after verification; defaults to `1580955998041153587` |
| `RA_AFK_PANEL_CHANNEL_ID` | Destination channel for `!afk`; defaults to `1580583137254187190` |
| `ELECTRUM_RPC_URL` | Optional Electrum JSON-RPC endpoint. When configured, AFK checkouts get a unique watch-only wallet address and are monitored for payment. |
| `ELECTRUM_RPC_USERNAME` / `ELECTRUM_RPC_PASSWORD` | Electrum JSON-RPC Basic Auth credentials; both are required with `ELECTRUM_RPC_URL`. |
| `ELECTRUM_RPC_ALLOW_INSECURE` | Defaults to `false`. Set `true` only when the endpoint uses localhost or a private Render network / secure tunnel you control. |
| `ELECTRUM_RPC_TIMEOUT_SECONDS` | Electrum JSON-RPC timeout; defaults to 10 seconds. |
| `RA_AFK_REQUIRED_CONFIRMATIONS` | Confirmations required before issuing a key; defaults to 1 (allowed 1–12). |

Optional community channels:

| Variable | Purpose |
| --- | --- |
| `SUGGESTIONS_CHANNEL_ID` | Where suggestion submissions are posted (falls back to the log channel) |
| `APPEALS_CHANNEL_ID` | Where moderation appeals are posted (falls back to the log channel) |
| `STARBOARD_CHANNEL_ID` | Destination for messages reaching 3 ⭐ reactions |
| `BIRTHDAY_CHANNEL_ID` | Birthday announcements (falls back to the welcome channel) |

Optional welcome customization:

- `WELCOME_MESSAGE_TEMPLATE`: placeholders `{user}`, `{server}`, and `{member_count}`.
- `GOODBYE_MESSAGE_TEMPLATE`: placeholders `{user}`, `{server}`, and `{member_count}`.
- `WELCOME_IMAGE_URL` and `GOODBYE_IMAGE_URL`: optional HTTP(S) image URLs.

For persistent deployments, put all three JSON files on the host's persistent disk. For example, if the Render disk is mounted at `/var/data`, set `DATA_FILE=/var/data/bot_data.json`, `RA_DATA_FILE=/var/data/ra_features.json`, and `RA_ADVANCED_DATA_FILE=/var/data/ra_advanced.json`. Ticket mappings, named Bitcoin panels, verification permission backups, and the AFK panel message ID are added to the existing `ra_advanced.json` format; existing ticket IDs and other state are retained.

## Commands

All prefix commands are restricted by the global `OWNER_ID` check. Members can still use the public buttons on suggestion, appeal, and birthday panels, react to giveaways/reaction roles, and earn XP.

### Key generation

- `!genkey` — DM the owner an interactive key generator, or use `/genkey` for an ephemeral panel. Select `Standard`, `Plus`, or `Premium`, then `7 Days`, `30 Days`, `90 Days`, or `Lifetime`. R.A. inserts the generated `SUNSET-STD-XXXX-XXXX`, `SUNSET-PLUS-XXXX-XXXX`, or `SUNSET-PREM-XXXX-XXXX` key into the Supabase `keys` table (`key_code`, `tier`, `expires_at`). Lifetime keys use `expires_at: null`. The owner ID is checked for both command entry and menu interactions.

Configure `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` in Render's environment settings. The Supabase table must have `key_code`, `tier`, and nullable `expires_at` columns; make `key_code` unique. The service-role key is server-only and must never be placed in a client, message, or repository. The command requires network access to Supabase; it uses the existing `aiohttp` dependency.

For automatic AFK key delivery, add a nullable unique payment reference to the existing `keys` table so retries after restarts cannot issue a second key for the same payment. Run this once in the Supabase SQL editor:

```sql
alter table public.keys add column if not exists payment_ref text;
create unique index if not exists keys_payment_ref_uidx
    on public.keys (payment_ref) where payment_ref is not null;
```

### Electrum-backed AFK payments

The `!afk` plan amounts remain the configured prices, while each tracked checkout receives a new, unique address from an Electrum merchant wallet. The Electrum requests do not expire, which prevents Electrum from reusing an old checkout address and attributing a later payment to the wrong order. After the selected number of confirmations, R.A. creates a key in the same Supabase `keys` table and sends it to the buyer by Discord DM. Payments are linked to an AFK order in the existing `ra_advanced.json` state file. Keep that file on persistent storage, for example `/var/data/ra_advanced.json` on a Render disk.

Electrum should run continuously with a **watch-only wallet** restored from the master public key (xpub) of a dedicated merchant wallet. Keep the seed/private keys only in the wallet on your protected PC. The watch-only wallet can derive receiving addresses and see payment status, but it cannot spend funds. For always-on monitoring, run the watch-only Electrum daemon as a separate Render private service in the same workspace and region as the bot, attach a persistent disk for its wallet, and connect over Render's private network. Configure the daemon to listen on its private interface (`rpchost`, for example `0.0.0.0`) and a fixed port (`rpcport`); its default RPC host is localhost, which is not reachable from the bot service. Restrict that service to Render private networking. The bot expects Electrum's authenticated JSON-RPC API; set its URL and credentials in the bot service environment. Electrum's RPC password is sent using HTTP Basic Auth, so do not expose the RPC endpoint publicly. If using HTTP between services, set `ELECTRUM_RPC_ALLOW_INSECURE=true` only for your private network. A PC-hosted daemon is also possible through a secure persistent tunnel, but the PC and daemon must stay online.

Use the Electrum merchant instructions to create the protected wallet, export its master public key, restore a watch-only wallet, start the daemon, and create a test request: [Electrum merchant guide](https://electrum.readthedocs.io/en/latest/merchant.html). Configure Electrum's RPC host, port, and authenticated credentials as described in [Electrum JSON-RPC](https://electrum.readthedocs.io/en/latest/jsonrpc.html). Configure these Render environment values on the **bot service**:

```text
ELECTRUM_RPC_URL=http://<electrum-private-service-host>:<rpc-port>
ELECTRUM_RPC_USERNAME=<electrum-rpc-user>
ELECTRUM_RPC_PASSWORD=<electrum-rpc-password>
ELECTRUM_RPC_ALLOW_INSECURE=true
RA_AFK_REQUIRED_CONFIRMATIONS=1
```

Use the actual private hostname and port shown by Render; do not copy the placeholder values. The Electrum daemon must have the intended watch-only wallet loaded before the bot can create payment requests. If Electrum is not configured, `!afk` retains its existing static-address behavior and does not monitor payments or issue keys. Existing orders continue to be monitored after restart when the saved state file and Electrum wallet are persistent. A confirmed payment whose Discord DM is closed still has its generated key saved in Supabase; the bot logs that delivery failed.

### Security

- `!security` — dashboard and 24-hour threat score.
- `!security_profile relaxed|balanced|strict` — select monitoring sensitivity.
- `!security_events [count]` — recent security event archive.
- `!lockdown on|off` — lock or restore public send permissions across text channels.
- `!watchlist_add @user [note]` / `!watchlist_remove @user` — monitor a known user ID if it rejoins.
- `!security_help` — full feature command reference.

The automatic raid detector counts joins over a rolling 30-second window. Profiles use different thresholds. When the threshold is reached, R.A. logs a possible raid and automatically locks public text-channel sending permissions. `!lockdown off` restores the saved @everyone send-message values.

### Honeypots

- `!honeypot` — enable a honeypot in the current channel.
- `!honeypot_edit delete|softkick|softban` — choose the channel's action.
- `!honeyput_edit` is supported as a spelling alias.
- `!unhoneypot` — disable the current channel's honeypot.
- `!honeypot_exempt add|remove @user` — exempt a trusted account from honeypot actions.
- `!honeypot_cooldown [seconds]` — inspect or set a 0–86400 second repeat-trigger cooldown.

The cooldown always deletes repeat messages, but suppresses repeated kick/ban actions and duplicate alerts for the same member during the selected interval. It defaults to 0 (disabled). Exemptions and the cooldown setting are saved in `bot_data.json`.

Actions:
- `delete`: delete the triggering message and log it.
- `softkick`: kick the triggering member; they may rejoin.
- `softban`: ban then immediately unban, deleting that user's messages from the prior 24 hours. If unban fails, the log warns that a manual unban may be required.

### Moderation

- `!warn @member [reason]`
- `!warnings @member`
- `!clearwarnings @member`
- `!case <case_id>`
- `!tempban @user <duration> [reason]` — maximum 365 days.
- `!tempmute @member <duration> [reason]` — maximum 28 days.

Durations support values such as `30m`, `12h`, `7d`, `1w`, and combinations such as `1d12h`.

### Community

- `!suggestion_panel` — post a button-based suggestion panel.
- `!appeal_panel` — post a private moderation appeal form.
- `!birthday_panel` — let members set their own birthday privately.
- `!birthday_list` / `!birthday_remove @member`
- `!reactionrole @role [emoji]` — create a reaction-role post.
- `!giveaway <duration> <prize>` — create a reaction-entry giveaway.
- Starboard reposts a message after it receives 3 ⭐ reactions, if `STARBOARD_CHANNEL_ID` is set.


### R.A. Advanced Control Panel and Security

- `!ra` — open the interactive R.A. control panel. Buttons provide the overview, read-only permission audit, recent event archive, and honeypot analytics.
- `!ra_audit` / `!permission_audit` — inspect risky role permissions and public channel overwrites. This is read-only.
- `!ra_nuke_exempt add|remove @member` — exclude a trusted administrator from anti-nuke burst alerts.
- `!ra_nuke_autolockdown on|off` — opt this server into automatic reversible lockdown after a detected burst. It is **off by default**.
- `!ra_trust_bot add|remove @bot` and `!ra_bots` — maintain and review the trusted bot list.
- `!ra_webhooks` — list webhook names, IDs, creators, and channels. Secret URLs and tokens are never displayed or stored.
- `!ra_invites` — inspect active invite codes and usage.
- `!ra_decoy_invite [#channel]` / `!ra_decoy_invites` — create and review 24-hour decoy invites; a use produces an alert, not an automatic punishment.
- `!ra_case_review <case_id> confirmed|dismissed|revised [note]` — record an owner review without silently reversing the original sanction.
- `!ra_incident_report [title]` — bundle recent security events and moderation cases into a JSON incident summary.
- `!ra_export` — export R.A. security events, staff notes, and staff submissions as JSON.
- `!server_snapshot` — export a read-only server inventory of roles and channels. This is not an automatic restore script.
- `!member_stats`, `!honeypot_stats`, `!honeypot_export`, `!staff_activity [@member]` — server, honeypot, and moderation activity summaries/exports.

Anti-Nuke watches audit-log actions such as channel/role deletion, bans, webhook changes, role/channel edits, overwrites, and bot additions. Three sensitive changes by the same actor within 25 seconds generate a warning. R.A. does **not** automatically ban, kick, or strip the actor's roles. The optional auto-lockdown setting only attempts the existing reversible channel lockdown and should be enabled only after reviewing the server's admin workflow. The bot owner is excluded from burst triggers; use the exemption command for additional trusted administrators.

Webhook Guard, role/channel tamper monitoring, unknown-bot alerts, invite create/delete/use signals, mass-mention signals, suspicious executable-attachment signals, and voice-join burst signals all log alerts without automatically punishing members. Invite attribution is best-effort and depends on invite permissions and available invite data.

### Staff, Tickets, and Server Utilities

- `!staff_report_panel` — post a button that lets members send a private staff report.
- `!staff_application_panel` — post a staff application form.
- `!staff_duty_panel` — post a button for approved staff to toggle on/off duty.
- `!staff_duty` — list members currently marked on duty.
- `!staffnote @member note` / `!staffnotes @member` — save and review internal staff notes.
- `!ticket_panel` — post a panel that creates private support channels. The opener and the configured `RA_STAFF_ROLE_ID` can close tickets with the close button.
- `!ticket_close` — request closure of the current ticket; confirmation saves a transcript to `LOG_CHANNEL_ID` before deleting the channel.
- `!afk` — post or refresh a persistent AFK plan panel in `RA_AFK_PANEL_CHANNEL_ID` (default channel `1580583137254187190`). Members choose a duration and tier privately. With Electrum configured, R.A. creates a unique payment request and DMs a Supabase key after confirmation; without it, the old static-address display remains available without automated payment handling.
- `!add_verification` — in the chosen text channel, set up a green Verify panel and require image CAPTCHA verification for new members. The bot assigns the unverified role on join, denies that role channel visibility everywhere except this panel channel, then removes it and grants both verified roles after a correct CAPTCHA. It also applies the restriction to channels created while verification is active.
- `!remove_verification` — restore the saved unverified-role channel overwrites and remove the panel. If cleanup reports failed channel IDs, restore the bot's Manage Channels permission and rerun the command.
- `!setup_bitcoin` — post an owner-only setup workflow. Click its button to open a modal for a unique panel name, HTTPS payment URL or Bitcoin address/URI, display price, and optional title and description.
- `!edit_bitcoin <panel name>` — open the edit workflow for a saved panel in the current server. Panel names are matched case-insensitively after conversion to a safe slug.
- `!autoreply_add keyword | response` / `!autoreply_remove keyword` — configure simple keyword replies.
- `!schedule_message 30m #channel message` — schedule a message up to 30 days ahead.
- `!poll 1h | question | option 1 | option 2` — start a reaction poll with two to five choices, up to seven days.

All prefix commands, including these setup and management commands, remain owner-only through the existing global `OWNER_ID` check. Prefix commands post a button workflow because Discord only accepts a modal as the direct response to an interaction; clicking the setup or edit button opens the modal. Payment panel buttons are public; AFK plan selections and payment details are ephemeral and tied to the member who opened them. Bitcoin create/edit form actions check `OWNER_ID` again.

For tickets, configure `RA_STAFF_ROLE_ID`, `LOG_CHANNEL_ID`, and give the bot Manage Channels, View Channel, Send Messages, Read Message History, Attach Files, and Embed Links permissions. Tickets are private to the requester and configured staff role (server administrators can still bypass channel overwrites). Duplicate open tickets are blocked, ticket records and persistent buttons survive restarts, and a close confirmation creates a text transcript with message text and attachment links in the log channel before the bot deletes the ticket. Transcripts include up to the most recent 1,000 messages or 800,000 characters. If transcript logging or channel deletion fails, R.A. leaves the ticket open. `RA_TICKET_CATEGORY_ID` is optional.

For verification, enable the Server Members Intent in the Discord Developer Portal. The bot needs Manage Roles and Manage Channels, and its highest role must be above all three verification roles. The configured unverified role must be assigned only to members who should remain gated; existing members are not bulk-assigned when setup runs. Discord's Administrator permission bypasses channel overwrites, so members with Administrator will not be gated. The bot stores the previous unverified-role overwrite for each channel before changing it, so `!remove_verification` can restore those saved values. Verification panels use an unbranded embed. The image challenge expires after five minutes, permits five attempts, and then pauses new attempts for five minutes. CAPTCHA images are rendered with Pillow.

Payment destinations accept HTTPS URLs or validated Bitcoin mainnet addresses and BIP21 `bitcoin:` URIs. Other URL schemes are rejected. HTTPS destinations use a Discord link button. For an address or Bitcoin URI, Discord does not accept `bitcoin:` as a link-button URL, so the **Buy** button returns a private, copyable Bitcoin URI; opening or handing that URI to a wallet/provider depends on the user's device. R.A. only posts the destination and does not verify payments or issue refunds.

The AFK panel's 12 duration/tier combinations use the exact BTC amounts configured in `ra_advanced.py`. With Electrum configured, each checkout gets its own address from the watch-only merchant wallet and the buyer receives the generated key by DM after the required confirmations. Without Electrum configuration, the panel uses the legacy static addresses and does not monitor payments. Wallet/provider handling for opening a Bitcoin URI depends on the member's device. Subscription expiration remains encoded in the generated key's `expires_at` field; the bot does not change Discord roles automatically.

Staff applications and reports are sent to `LOG_CHANNEL_ID`. Keep that channel private and restrict access to trusted staff. The JSON state file can contain support data, AFK order records, Discord IDs, and issued key codes; `!ra_export` may contain staff notes and submissions. Store and share both carefully.

## What the automated detections mean

- **Anti-raid:** join-rate heuristic; automatic lockdown is reversible with `!lockdown off`.
- **Anti-spam:** message-rate and repeated-text heuristics; deletes a triggering message and attempts a temporary timeout based on the active profile.
- **Suspicious links:** lightweight URL + scam-phrase heuristics; deletes and logs matches. It is not a live threat-intelligence feed and can have false positives.
- **New accounts:** logs accounts younger than the active profile's age threshold. Young account age alone is not proof of abuse.
- **Ghost pings:** logs cached deleted messages that contained user mentions; uncached deletions may not be visible to the bot.
- **Ban-evasion watchlist:** alerts when a manually watchlisted user ID rejoins. Discord does not provide reliable identity linking between separate accounts, so R.A. does not claim to identify alternate accounts.

## Discord permissions and intents

Enable **Server Members Intent** and **Message Content Intent** in the Discord Developer Portal. R.A. also enables the Moderation, Invites, and Voice States gateway intents in code for audit-log, invite, and voice monitoring.

Recommended bot permissions:
- View Channels, Send Messages, Embed Links, Read Message History
- Manage Messages, Add Reactions
- Kick Members, Ban Members, Moderate Members
- Manage Channels and Manage Roles (lockdown, tickets, and role features)
- View Audit Log (anti-nuke/audit monitoring)
- Manage Webhooks (webhook inventory and change monitoring)
- Manage Server (invite inventory and invite-use attribution, where available)

For reaction roles and level roles, move the bot's highest role above every role it needs to assign. For softban/temporary bans it needs Ban Members; for timeouts it needs Moderate Members.

## Validation

GitHub Actions installs requirements, compiles all bot modules, imports the bot and feature modules with a non-production test token, and runs the unit tests on pushes to `main` and pull requests.
