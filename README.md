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

Recommended:

| Variable | Purpose |
| --- | --- |
| `LOG_CHANNEL_ID` | Private security and moderation log channel |
| `WELCOME_CHANNEL_ID` | Welcome message channel |
| `GOODBYE_CHANNEL_ID` | Goodbye message channel |
| `DATA_FILE` | Existing bot state JSON file; defaults to `bot_data.json` |
| `RA_DATA_FILE` | R.A. feature state JSON file; defaults to `ra_features.json` |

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

For persistent deployments, put both JSON files on the host's persistent disk. For example, if the Render disk is mounted at `/var/data`, set `DATA_FILE=/var/data/bot_data.json` and `RA_DATA_FILE=/var/data/ra_features.json`.

## Commands

All prefix commands are restricted by the global `OWNER_ID` check. Members can still use the public buttons on suggestion, appeal, and birthday panels, react to giveaways/reaction roles, and earn XP.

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

## What the automated detections mean

- **Anti-raid:** join-rate heuristic; automatic lockdown is reversible with `!lockdown off`.
- **Anti-spam:** message-rate and repeated-text heuristics; deletes a triggering message and attempts a temporary timeout based on the active profile.
- **Suspicious links:** lightweight URL + scam-phrase heuristics; deletes and logs matches. It is not a live threat-intelligence feed and can have false positives.
- **New accounts:** logs accounts younger than the active profile's age threshold. Young account age alone is not proof of abuse.
- **Ghost pings:** logs cached deleted messages that contained user mentions; uncached deletions may not be visible to the bot.
- **Ban-evasion watchlist:** alerts when a manually watchlisted user ID rejoins. Discord does not provide reliable identity linking between separate accounts, so R.A. does not claim to identify alternate accounts.

## Discord permissions and intents

Enable **Server Members Intent** and **Message Content Intent** in the Discord Developer Portal.

Recommended bot permissions:
- View Channels, Send Messages, Embed Links, Read Message History
- Manage Messages, Add Reactions
- Kick Members, Ban Members, Moderate Members
- Manage Channels and Manage Roles (lockdown and role features)

For reaction roles and level roles, move the bot's highest role above every role it needs to assign. For softban/temporary bans it needs Ban Members; for timeouts it needs Moderate Members.

## Validation

GitHub Actions runs `python -m py_compile bot.py ra_features.py`, installs requirements, and imports the R.A. feature module on pushes to `main`.
