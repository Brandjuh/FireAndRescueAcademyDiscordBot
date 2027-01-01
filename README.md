# Fire & Rescue Academy Discord Bot

Standalone Discord bot for the **Fire & Rescue Academy** MissionChief USA
alliance. It logs in to [missionchief.com](https://www.missionchief.com),
collects alliance data at a human pace, stores it robustly in SQLite and
surfaces it in Discord.

Designed to run 24/7 on a **Raspberry Pi 4B with Debian Bookworm**
(Python 3.11), but runs anywhere Python 3.11+ is available.

## What it does (phase 1 — data foundation)

| Data | Source | Schedule | Discord output |
|---|---|---|---|
| Members (name, role, earned credits, contribution rate, member since) | `/verband/mitglieder/<id>` (47+ pages) | hourly | join/leave/role/contribution change events |
| Applications | `/verband/bewerbungen` | every 5 min | new-application alert |
| Alliance logs | `/alliance_logfiles` | every 15 min | log feed (classified, colour-coded) |
| Alliance funds + income top lists | `/verband/kasse` (+`?type=monthly`) | every 30 min + a final capture at 23:55 UTC | daily & monthly top-10 reports after the midnight-UTC reset |
| Expense ledger (3150+ pages) | `/verband/kasse?page=N` | one resumable backfill, then incremental | — (stored for reporting/auditing) |

## What it does (phase 2 — board request automation)

The bot watches the alliance board threads and acts on member requests.
**Everything is off by default and starts in dry-run** (detect + report,
no MissionChief actions) so you can watch it before letting it act.

| Request | Thread | What the bot does |
|---|---|---|
| Trainings | 5935 | Matches the requested course, checks the requester's contribution rate, opens a free 1-hour alliance class in the right academy, verifies a classroom was actually taken, and replies |
| Hospitals / prisons | 6165 | Geocodes the shared Google Maps link, detects hospital vs prison, checks the live alliance-funds floor, builds via browser emulation (optional Playwright), and replies |
| Events | 15293 | Geocodes the location and starts a large scale alliance mission there as soon as the free-start cooldown allows (queued otherwise) |

Enable per feature in `config.yaml` under `automation:` and flip
`dry_run: false` once you trust it. `!fra automation` shows the current
switches and recent requests.

### Optional: browser emulation for building placement

Building placement drives MissionChief's JS form with Playwright. It is
**optional** — without it, building requests are geocoded and reported
for an admin to place manually. To enable automatic building on the Pi:

```bash
cd ~/FireAndRescueAcademyDiscordBot
.venv/bin/pip install playwright
.venv/bin/python -m playwright install --with-deps chromium
```

Chromium adds ~400 MB and needs memory; on a Pi 4B keep other load low.
Trainings and events use plain HTTP and need no browser.

## Design principles

* **Store first, then act.** Every scraper writes to SQLite (WAL mode,
  versioned migrations, transactions); Discord posting is driven by
  `posted_at IS NULL` rows, so restarts/crashes can never skip or
  mass-repeat announcements.
* **Human-like traffic.** One global pacer for all MissionChief requests:
  4–9 s randomized delay between requests, a hard requests-per-minute cap,
  `Retry-After`-aware backoff and a circuit breaker that pauses all
  scraping after repeated failures. Sessions are persisted to disk, so a
  restart does not re-login.
* **Fail loud, not wrong.** A page that doesn't look like what we expect
  aborts the run *without touching the database* — a truncated member list
  is never interpreted as mass departures (retention guard), and layout
  changes surface in the admin channel instead of storing garbage.
* **Look-alike rows are real.** The expense ledger and alliance logs
  legitimately contain identical-looking rows. Deduplication is done on
  row *sequences* (anchor matching) and occurrence indexes, never by
  dropping "duplicates".
* **Timezones handled once.** Storage is UTC everywhere; the MissionChief
  game day/month resets at midnight UTC; income snapshots are keyed by that
  game period, so the midnight reset can't corrupt reports.

## Installation (Raspberry Pi 4B, Debian Bookworm)

### Quick install (recommended)

One command **over SSH on the Pi** — it installs system packages, sets
up the virtualenv, asks for your Discord token / MissionChief login /
channel ids, installs the systemd service and starts the bot:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/Brandjuh/FireAndRescueAcademyDiscordBot/main/install.sh)"
```

### Non-interactive install (no terminal)

Running the installer where no terminal is available — for example via
another bot's shell command — requires passing the answers as
environment variables (and the user must have passwordless sudo, which
is the Raspberry Pi OS default for the `pi` user):

```bash
FRA_DISCORD_TOKEN=your-discord-token \
FRA_MC_EMAIL=you@example.com \
FRA_MC_PASSWORD=your-mc-password \
FRA_GUILD_ID=123 FRA_CH_ADMIN=123 FRA_CH_APPS=123 \
FRA_CH_MEMBERS=123 FRA_CH_LOGS=123 FRA_CH_REPORTS=123 \
bash -c "$(curl -fsSL https://raw.githubusercontent.com/Brandjuh/FireAndRescueAcademyDiscordBot/main/install.sh)"
```

All `FRA_CH_*`/`FRA_GUILD_ID` variables are optional (default 0 =
disabled; edit `config.yaml` later). Note: `bash <(curl ...)` does NOT
work in `/bin/sh` — use the `bash -c "$(curl ...)"` form above.

Useful afterwards:

```bash
journalctl -u fra-bot -f          # follow the logs
sudo systemctl restart fra-bot    # restart (e.g. after editing config.yaml)
./install.sh                      # run again = update to the latest version
./install.sh uninstall            # remove the service (keeps data & config)
```

The installer is idempotent: re-running it updates the code and
dependencies but never overwrites your existing `config.yaml` or `.env`.

### Manual install

```bash
sudo apt update && sudo apt install -y python3 python3-venv git

git clone https://github.com/Brandjuh/FireAndRescueAcademyDiscordBot.git
cd FireAndRescueAcademyDiscordBot

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Configuration
cp config.example.yaml config.yaml   # edit: alliance id, channel ids, intervals
cp .env.example .env                 # edit: DISCORD_TOKEN, MC_EMAIL, MC_PASSWORD
chmod 600 .env

# First run (foreground, to check the logs)
.venv/bin/python -m fra_bot
```

Then install the systemd service so it survives reboots:

```bash
sudo cp deploy/fra-bot.service /etc/systemd/system/   # adjust User/paths first
sudo systemctl daemon-reload
sudo systemctl enable --now fra-bot
journalctl -u fra-bot -f
```

### Discord setup

1. Create an application + bot at <https://discord.com/developers>,
   enable the **Server Members** and **Message Content** intents.
2. Put the token in `.env`.
3. Fill the channel ids in `config.yaml` (`admin_log`, `applications`,
   `member_events`, `alliance_logs`, `reports`). Set a channel to `0` to
   disable that output.

### Geocoding (optional API key)

Address/place lookups default to free OSM Nominatim — no key needed, and
Google Maps links never need one (coordinates are read from the URL). To
use your own quota, point `geocoding.base_url` at a Nominatim-compatible
provider and put the key in `.env` as `GEOCODER_API_KEY`:

```yaml
# config.yaml
geocoding:
  base_url: https://geocode.maps.co     # maps.co
  api_key_param: api_key                # 'key' for LocationIQ
```
```bash
# .env
GEOCODER_API_KEY=your-key
```

### First start behaviour

* The first members sync stores the roster silently (no 47 pages of
  "member joined" spam). Change detection starts from the second run.
* The first logs sync backfills 25 pages and marks them as already
  posted, so history doesn't flood the feed.
* The expense backfill walks all 3150+ pages in chunks of 30 pages every
  15 minutes (roughly a day and a half); progress is stored and resumes
  automatically after a restart. Incremental expense sync takes over
  once the backfill completes. Check progress with `!fra status`.

## Live bot status

The bot's Discord presence reflects what it's doing right now, so you
can tell at a glance that it's alive:

* `🔄 syncing members…` / `checking applications…` / etc. while a job runs
* `👀 47 members · 3 applications · backfill p120` when idle
* `⚠️ paused (MissionChief cooldown)` (do-not-disturb) if the circuit
  breaker has paused scraping after repeated failures

Updates are driven by a background reconciler that stays well under
Discord's presence rate limit.

## Profile sync (the userscript)

Members can share their own MissionChief buildings/vehicles with the bot
via a Tampermonkey userscript — **`tools/fra-profile-sync.user.js`** —
which feeds `/profile`, `!hotspots`, `!infographic` and `!fleet`.

* **Install link** (shareable; also the script's auto-update source):
  `https://raw.githubusercontent.com/Brandjuh/FireAndRescueAcademyDiscordBot/main/tools/fra-profile-sync.user.js`
* **How it works**: on a sync the script reads the member's own
  `/api/buildings` + `/api/vehicles` with their own browser session and
  posts counts per type + ~100 m-rounded coordinates as a JSON attachment
  to a Discord webhook in the private intake channel
  (`discord.channels.game_sync`). The first sync is manual (the member
  confirms the exact summary); after that it refreshes automatically
  about once a day. Never sends passwords, cookies or sessions.
* **Member panel** (`discord.channels.profile_sync_panel`): explains the
  above and carries 📥 install, 🔑 get sync link (hands out the webhook
  URL), ℹ️ how it works, and 🗑️ delete my data (self-service deletion of
  the member's `game_sync` row). Repost with `!fra syncpanel`.
* **Webhook URL**: stored in the state table, never in git (public
  repo!). `!fra syncwebhook` shows a masked status, `!fra syncwebhook
  <url>` stores one (and deletes the invoking message), `!fra
  syncwebhook clear` falls back to auto-discovery: the 🔑 button reuses
  or creates a webhook named "FRA Profile Sync" on the intake channel
  (needs Manage Webhooks).
* **In the game** the script adds its entries (🔄 Sync to FRA, 🔑 Change
  sync link) to the shared **FRA** menu in the navbar — see below. It runs
  on both `www.missionchief.com` and `missionchief.com`; the stored sync
  link is per host (browser storage), so a member who switches host is
  asked for it once more.

## The shared FRA menu

Every FRA userscript puts its entries under one **FRA** dropdown in the
game's navbar instead of adding its own buttons: public entries first
(Profile), private ones below (Admin). A userscript cannot import
another, so the menu code is one block copied verbatim into each script
(between the `FRA menu (shared block)` markers);
`tests/test_userscript_menu.py` fails when the copies drift. A new FRA
userscript copies that block and calls `fraMenuAdd({...})` — public
scripts use `order` < 50, private ones ≥ 50.

## Auto-build (the private userscript)

**`tools/fra-auto-build.user.js`** is an admin-only Tampermonkey script for
bulk-building your OWN buildings with your OWN credits. It is not linked
from any member panel and sends nothing anywhere — it only drives
missionchief.com in your own browser.

* **Toggle + settings panel** (bottom right; open/close it via **FRA →
  🏗️ Auto-Build** in the navbar — the entry shows ● dry run / ● LIVE while
  the builder runs, so a hidden panel never hides a running builder):
  which building types (a tick list of the game's own types — tick one,
  several or **All**, and they are built in turn), location mode (random
  worldwide / around a place / both), radius, interval, a per-run cap and a
  credit floor. The type list is read from the game's build form on first
  use, so it needs no id table and survives the game adding a type. The
  toggle survives page loads; only one browser tab ever drives.
* **Named by OSM**: when OpenStreetMap knows a real station/hospital/prison
  of that kind near the chosen spot, the build **moves onto it** and takes
  **its OSM name** verbatim. Otherwise the name falls back to OSM's name for
  the spot, and only then to `<town> <type>` — with the town OSM reports for
  the actual spot, never the city the script aimed at (which can be tens of
  kilometres away). Nothing is invented.
* **Per building**: pick a spot with a real street address (the game's own
  `/reverse_address` lookup, OpenStreetMap as second opinion) → post the
  game's own build form as a **personal** building with your own credits,
  with the region's dispatch center filled in → save the **staff amount**
  (`building[personal_count_target]`, 400 by default) on
  `/buildings/<id>/edit` → raise the **level** to the maximum the credit
  floor allows (`/buildings/<id>/expand`) and buy every **storage slot** →
  keep it on a finish list, because the next storage room only unlocks
  when the previous one finishes building (days). Fire stations pick the
  **Quint** as the free starting vehicle and refuse to build without it.
  Extensions are **off by default**.
* **No frame, no clicking**: `/buildings/new` is a bare HTML fragment that
  only works inside the game's map page (no jQuery or map of its own), so
  every step is a plain same-origin request with your session and the
  page's CSRF token. The build form is sent the way the game sends it —
  `$(form).serialize()`, so no button value goes along.
* **Dispatch centers are per region, not "the nearest one"**: a center is
  matched by name against the country/region/city of the spot, with your
  own rules on top (`Netherlands = Rotterdam Dispatch`, one per line). A
  country where you have no center is never built in — it lands on a
  "needs a dispatch center" list in the panel instead.
* **Never coins**: the game decides credits vs coins only by the hidden
  `build_with_coins` field; the script leaves it empty, as the game does for
  a credits build, and only uses the personal `build_credits_<type>` button.
  Purchase links that mention coins or ask for a confirmation are skipped.
  The credit floor is read from `/api/credits` and checked before every
  build and every level/storage purchase.
* **Dry run is the default**: it does everything except the posts that
  spend credits, and reports what it would have bought.
* **Purchases** (read live, Nov 2026): storage is
  `POST /buildings/<id>/storage_upgrade/credits/<slug>`, extensions
  `POST /buildings/<id>/extension/credits/<n>`, levels
  `GET /buildings/<id>/expand_do/credits?level=<n>` (one link per target
  level with the summed price, so the highest one is max level). A purchase
  shown greyed out (`disabled`, still under construction) is left for the
  finish list.
* **Self-test** reads the live build form and prints what it found — the
  building types with their personal credits button, the starting
  vehicle, the address lookup, your dispatch centers, and the
  level/storage/staff controls on one of your fire stations. That is the way to
  check the script against a game update, since none of it can be verified
  from CI. `tests/test_autobuild_userscript.py` guards only what is
  checkable statically (coins, defaults, the world pool, no secrets).

## Dispatch builder (the second private userscript)

**`tools/fra-dispatch-builder.user.js`** (FRA → 🛰️ Dispatch Builder) gives
every US state one dispatch center named `Z. USA - TEXAS (TX)` and every
other country one named `Z. BRAZIL` (both templates are settings).

* **Scan first**: a state or country counts as covered when one of your
  dispatch centers *stands* there (asked once per center from
  OpenStreetMap's Nominatim, then cached) or its *name* claims the state
  (`KANSAS (KS) / MISSOURI (MO)` covers both). Mutual-aid centers
  (`[MUTAL AID] …`) are ignored. **Copy report** lists every target with
  the center that covers it.
* **Build**: at the capital (state capital for US states), on the first
  spot near it where the game's `/reverse_address` knows an address; the
  build form is posted the way the game posts it, credits only (a dispatch
  center is free — anything above **Max price** stops the run). The exact
  name is checked right before every build, so nothing is built twice.
* **Every new center** gets **Disable this dispatch center** and **Create
  your own coverage area** ticked on its edit page (`building[active]`,
  `building[generate_own_missions]`), and the save only counts once the
  page shows both ticked.
* **Dry run is the default**, 25 per run, one every 20 s. Territories
  (Bermuda, Greenland, …) are off unless ticked.
* **Rules → Auto-Build** writes one dispatch rule per covered country and
  US state into FRA Auto-Build: `[cc:cz] = #5792738 Z. Tsjechië`,
  `[iso:us-mo] = #274343 Z. USA - KANSAS (KS) / MISSOURI (MO)`. The codes
  do not depend on the browser's language, and `#id` points at exactly one
  center. Your own rules are kept above the generated block and still win;
  the block is replaced on every press. Auto-Build 1.7.2+ reads these (and
  skips a rule whose center no longer exists instead of giving up).
* The place list is embedded: 50 state capitals and the capitals of the
  [mledoze/countries](https://github.com/mledoze/countries) list, geocoded
  with Nominatim (Nov 2026). `tests/test_dispatch_builder_userscript.py`
  guards the defaults, the coin/complex brakes and the list.

## Member commands under `!fra`

Everything under `!fra` is admin-only, **except** the commands in
`PUBLIC_FRA_COMMANDS` (`fra_bot/cogs/admin.py`):

| Command | Description |
|---|---|
| `!fra profile [member]` (alias `!fra profiel`) | Post a profile card **publicly** in the channel — your own, or someone else's (the same card `/profile` shows privately). 20 s cooldown per user, no pings, not in DMs |
| `!fra alliance` (aliases `!fra overview`, `!fra alliantie`) | **Every player's data added up**: roster totals (members, joins/leaves in 30 days, credits total + median, average contribution) plus the profile-sync totals (buildings, vehicles, top types) with the snapshot card. Says how many members the game data covers. 60 s cooldown per user |

The alliance cards are public too (aggregates only, no single member's
numbers; 60 s cooldown per user, one render at a time):

| Command | Description |
|---|---|
| `!infographic [cell-km]` | The alliance snapshot card |
| `!fleet` | The alliance fleet card |
| `!hotspots [cell-km]` | Where the alliance's buildings cluster, with a map |

## Admin commands

Requires Discord administrator permission or a role listed in
`discord.admin_role_ids`.

Roles in `discord.decision_role_ids` may use the buttons on application cards
(Accept / Deny / Cancel) and failed-request cards (Approve / Deny), open
`/dossier`, and give, review, edit and revoke sanctions (`!sanction` included).
They get no `!fra` admin commands, settings or Discord unlinking.
**Cancel** removes an application card without touching the game, for an
applicant who no longer exists.

| Command | Description |
|---|---|
| `!fra status` | Data counts, backfill progress, circuit breaker, recent sync runs |
| `!fra sync <members\|applications\|logs\|treasury\|expenses\|backfill>` | Run a sync now |
| `!fra synccommands [global]` | Re-sync the slash commands with Discord (guild by default; rate-limited to once/10 min) |
| `!fra balance` | Latest known alliance funds |
| `!fra top10 [daily\|monthly]` | Current income top-10 |
| `!fra report list` | List every registered report and its periods |
| `!fra report <name> [period]` | Render any report (`period`: today/yesterday/week/month/prev-month/year/prev-year/all; `daily`/`monthly` alias the income top-10) |
| `!fra year [2026]` | Admins only: a whole year in one report (donations of every member as a file, joins, kicks, bans, mutes, warnings, credits, courses, missions, buildings, treasury). Finished months are read back from the game once. Posted in the channel where it is typed |
| `!fra reports [add <report> <period> <cadence> <#channel> \| remove <nr> \| reset]` | Manage the scheduled report posts at runtime (stored override on top of `reports.scheduled`) |
| `!fra logroutes [keys \| add <#channel> <type…> \| remove <#channel> [type] \| reset]` | Duplicate alliance-log types into extra channels (see below) |
| `!fra automation` | Board automation switches, dry-run state, recent requests |
| `!fra sync <trainings\|buildings\|events>` | Poll a board thread now |
| `!fra sync missions` | Advance the mission/event queue + rotation now |
| `!fra missionpanel` | Force-repost the mission panel (panels also place/refresh themselves automatically) |
| `!fra requestpanel` | Force-repost the training/building request panel |
| `!fra classpanel` | Force-repost the class-availability panel with fresh numbers |
| `!fra classes <count> <course>` | Override: open `<count>` classes of one course right away (no cap of 4, no queue); stops when the classrooms run out and reports how many opened. MC users listed in `automation.training.unlimited_requesters` get the same override from the training board: post e.g. `x10 HazMat` |
| `!fra dmpanel` | Force-repost the message panel (configured channel, else the current one) |
| `!fra rankroles [sync\|dryrun]` | Credit rank roles: status, run a sync now, or preview without changes |
| `!membersync` | MemberSync health: link count, retry queue, verified-role config |
| `!dossierpanel` | Force-repost the member dossier panel (`!memberpanel` still works) |
| `/dossier <member>` | Staff console, also behind the button on the dossier panel: find someone by Discord id, Discord name, in-game id or in-game name, see everything on record, and warn, mute, kick or ban from there. See *One command per member* |
| `!fra missions [limit]` | List recent scheduled missions and their status |
| `!fra cancelmission <id>` | Cancel a not-yet-started scheduled mission |
| `!fra deletemission <id\|all>` | Delete a mission row (any status); `all` clears finished ones |
| `!fra coinmission <location> [\| …] [\| confirm]` | Owner-only: start using **coins** (ignores the free cooldown). Previews unless `\| confirm` |
| `!fra nextmission` | Show which mission/event is up next and where (also shown in eventpinger pings) |
| `!fra rotation` / `list` | Show the auto-start rotation list and which entry is next |
| `!fra rotation add <location> [\| kind: event] [\| preset: Pile-up] [\| custom: need_lf=25 …] [\| saved: <name>] [\| name: <caption>]` | Add a location to the rotation |
| `!fra rotation remove\|on\|off <id>` | Remove, pause or resume a rotation entry |
| `!fra testbuild <hospital\|prison> <location>` | Test the building flow for a location (dry-run drives the form without submitting) |
| `!fra dailybuild` | Run the daily worldwide auto-build now (works with the schedule off; dry-run only reports) |
| `!fra taxwarnings [scan]` | List members below the 5% donation minimum with their warning count; `scan` runs a warning pass now |
| `!fra missionsforum` | Missions-database forum status (tracked posts, schedule, announcements) |
| `!fra missionsforum sync [limit\|force]` | Sync einsaetze.json into the forum now; a number caps this run's posts, `force` re-renders everything |
| `!fra missionsforum adopt` | Rebuild the mission→post mapping from the forum's thread titles (DB-loss recovery, prevents duplicates) |
| `!fra missionsforum stop` | Stop the running missions-forum sync/wipe after the current post |
| `!fra missionsforum wipe CONFIRM` | Delete every mission post from the forum and forget the mapping (paced; a later sync reposts fresh) |
| `!fra vehiclesforum` | Vehicles-database forum status (tracked posts, schedule, announcements) |
| `!fra vehiclesforum sync [limit\|force]` | Sync the LSSM vehicle catalog into the forum now; a number caps this run's posts, `force` re-renders everything |
| `!fra vehiclesforum adopt` | Rebuild the vehicle→post mapping from the forum's thread titles (DB-loss recovery, prevents duplicates) |
| `!fra vehiclesforum stop` | Stop the running vehicles-forum sync/wipe after the current post |
| `!fra vehiclesforum wipe CONFIRM` | Delete every vehicle post from the forum and forget the mapping (paced; a later sync reposts fresh) |
| `!fra dmmirror` | In-game DM mirror status (forum, tracked conversations, scan schedule) |
| `!fra dmmirror scan` | Scan the in-game PM inbox now and mirror conversations to the forum |
| `!fra dm <username> \| <subject> \| <body>` | Start a new in-game PM (roster-matched username); the conversation is mirrored to the DM forum immediately |
| `!fra dump <path> [rendered]` | Upload a MissionChief page's HTML for inspection (CSRF tokens redacted; `rendered` runs it through Playwright) |
| `!fra update` | Pull the latest code, install deps and restart the bot |
| `!fra restart` | Restart the bot to reload `config.yaml` / `.env` (no code update) |

Members request missions with the **/mission** slash command or the panel
button (see below); trainings and buildings have their own panel plus the
matching **/training** and **/building** slash commands, which open the
exact same flows.

### Discord request intake checks

Every Discord-sourced request (panel button or slash command) is checked
**at intake**, before anything queues:

* **contribution gate** — the member's approved `!verify` link resolves
  their MissionChief account; the roster contribution rate must meet the
  feature's minimum
  (`automation.<training|building|events|mission>.min_contribution_rate`).
  No verified link → the request is refused with instructions to verify
  first.
* **building requests** additionally resolve the Google Maps pin right
  away: the location must geocode and must be detected as a real hospital
  or prison. A good request queues (the funds floor is still checked at
  build time); a bad one is rejected on the spot **with the reason**.
* every refusal still writes a request row (status `skipped`/`cancelled`
  with a `rejected at intake: …` detail), announced in the admin log — so
  there is always a log entry.

Accepted requests carry the resolved MC identity (`requester_mc_id`), so
the services' execute-time contribution checks keep working as a second
line of defence, exactly like board requests.

**Trainings run first.** An accepted Discord training request executes
IMMEDIATELY (the intake kicks the queue, sharing the poll's job lock) —
no waiting for the next scheduled pass — and every board poll now runs
member requests before guide upkeep; the slow academy availability walk
runs as low-priority bulk traffic. That same walk **harvests the live
course list** from every academy's education dropdown, so the training
chooser's course menu always matches what the game actually offers (the
built-in catalog is only the bootstrap fallback) and pages past Discord's
25-option select cap when needed. The training chooser (panel button or
`/training`) opens with the cached free-class counts per agency, and lets
the member request up to **4 classes** of the same course in one run
(each class holds **10 people**); if not every copy fits right away, the
remainder is retried automatically as classrooms free up.

**Mission panel = the kind menu.** The panel carries two buttons —
**Alliance event** and **Large scale alliance mission** — each opening a
flow with only its own options. Events pick a schedule and fill the
event options in the modal; large missions pick the mission data: a
**preset**, or one of the game's **saved missions** picked from a list
(the Saved Missions dropdown is cached from the mission form — refreshed
on every large-mission start and by a 6-hourly job; DB history of
successfully used names is the fallback). **Custom Own missions are
deliberately not requestable through Discord** — the required-unit
values don't fit its forms; the in-game mission board carries the
copy-paste template. A bare **/mission** shows the same two-way menu;
`/mission location:…` queues directly.

**Outcome notifications** for Discord requests go to the member as a
Discord DM; if DMs are closed the bot sends an in-game PM instead
(mirrored into the DM forum) — it never mentions the member in the
request channel.

**In-game PMs are optional.** Three ways to switch them, all stored on
the member's MissionChief account (so board requests honour it too):

* the **🔔 Notifications** button on the request panel (verified members);
* `/ingame-pms off` / `/ingame-pms on` (no argument shows the setting);
* **in the game**, for members without Discord: reply **PM OFF** or
  **PM ON** to any message from the bot. The DM-mirror scan picks it up
  within one interval, confirms in the same conversation and leaves a
  note in the mirrored thread. Only the bare command counts — a sentence
  that merely contains it is left for staff. Every notification PM ends
  with a line explaining this.

Off means no "training/event/building started" PMs, no closed-DM fallback
PMs and no in-game reminder fallback. Alliance-donation warnings and
removal notices are always sent. Recurring event/mission requests never
send a PM — not on the first start either.

**Rank announcements are optional too.** The same Notifications button
lets a member turn off the congratulation in the promotion channel; their
credit-rank role is still updated.

### Missions & events

One system handles every mission/event request. A request has four choices:

* **location** — a place name ("Grand Rapids", "Wal Amsterdam") or a maps
  link; it's geocoded;
* **kind** — an alliance **event** or a **large** scale alliance mission;
* **large-mission data** — a **preset**, a **custom** Own mission (you supply
  the required-unit values, e.g. `need_lf=25 need_elw1=6 water_needed=15000`;
  each field caps at 100 except water/foam at 1,000,000), or one of the
  game's **saved** missions picked by name;
* **event options** — the event **type** (Storm, Civil Unrest, Storm Surge,
  Fall/Winter/Spring/Summer weather, Sports Event, or **Random** — which picks
  a standard one and skips seasonal currency events like Soccer Game), plus
  **Area** (small/medium/large), **Shape** (rectangle/circle) and **Call
  volume** (30/45/60 s);
* **schedule** — one-time, or **recurring** (it joins the rotation list).

Requests arrive three ways:

* the **/mission** slash command (with `kind` / `schedule` / `preset` /
  `saved` / `custom` / event options), or the button on the mission panel
  (channel set by `automation.mission.panel_channel_id`);
* a **board post** — just a location, no command word needed. Each request
  board has a default kind: the **events board** (`automation.events.thread_id`,
  enabled by `automation.events.enabled`) starts an alliance **event**; the
  **mission board** (`automation.mission.thread_id`, enabled by
  `automation.mission.board_enabled`) starts a **large scale mission**. A
  member just posts e.g. `New York City`, `Amsterdam, Netherlands`, or a maps
  link. Optional refinement lines fine-tune it — events: `event: Storm`,
  `area: large`, `shape: circle`, `call: 30`; missions: `custom: need_lf=25
  need_elw1=6`, `saved: <name>`, `name: <caption>`; either: `schedule:
  recurring`. The bot maintains a how-to-request guide post on each board,
  confirms accepted requests, and asks for clarification when a post can't be
  used. Event posts with no refinements default to a random type at
  Large / Circle / 30s.
* an **Own mission template** — the mission-board guide carries a
  copy-paste list of every Own-mission field (same labels and order as the
  in-game form). A member copies it, fills in the location, a name and
  their numbers, and posts it; deleted or 0 lines count as 0, transport
  probability defaults to 50, and the hospital department is picked by
  name (General Internal by default). The bot maps it straight onto the
  game's form.

The **rotation list** is an admin-managed set of locations the bot starts
automatically and keeps cycling forever — one per free slot, oldest-started
first. **Member requests come first**; the rotation only fills a free slot
when nothing is queued. `!fra nextmission` reports which mission/event is up
next and where. Recurring member requests are promoted into the rotation
once they first start.

Everything queues in `scheduled_missions` and starts **one at a time at the
next free slot** (cooldown-aware), with a hard free-only guard — the bot
never spends coins. The scheduler only runs when `automation.mission.enabled`,
and a real start only happens when `automation.dry_run` is off; in dry-run
each request is recorded as *skipped* with what would have been started.
Outcomes are announced back in Discord (never on MissionChief while in
dry-run). The `missions` report (`!fra report missions`) summarises requests
and outcomes.

MissionChief silently refuses a start while another alliance mission/event
is still running (the POST is accepted but no mission appears). The bot
treats that as *waiting*, not a failure: the request stays queued, all free
starts back off for an hour (the bot knows what it started, so it doesn't
hammer doomed attempts), and only a request that keeps being refused for
48 hours is surfaced as failed. Owner coin starts bypass the backoff.

### One channel for everything an admin has to do

`discord.channels.admin_actions` gets every message an admin has to act
on; the admin log keeps the summaries nobody has to do anything with.

* **To decide**: applications the bot did not accept itself, training and
  building requests that failed, sanctions to review, escalation steps.
* **To do by hand**: a kick or mute that did not work, a member who could
  not be told about their sanction, donation warnings where a kick is due,
  missions that failed to start, a daily build that went wrong.
* **To repair**: a sync job that failed three times in a row, a stuck
  queue, a wrong channel or role setting, and any other error the bot
  writes to its log. Turn that last group off with
  `!fra set error_alerts off`.

The same problem is repeated at most once a day (a stuck queue every six
hours). When the channel is unreachable the message goes to the admin log.
For developers: `log.error` / `log.exception` means "an admin has to look"
and ends up here, `log.warning` does not (`fra_bot/core/admin_alerts.py`).

### Member tax warnings (5% donation)

The old bot's warning system, ported. Every 6 hours (when
`automation.tax_warnings.enabled` is on) the bot walks the freshly synced
roster: a member below the minimum donation (default 5%) gets an in-game
PM — a friendly reminder first, then two official warnings, at least 7
days apart, capped at three. Brand-new members get a 24h grace period.
After the third unresolved warning the member is flagged **KICK DUE** in
the admin-action channel; the kick only happens automatically when
`tax_warnings.auto_kick` is switched on (off by default). Warnings sent
and resets are posted to the admin log.

**A member who fixes their donation is reset immediately** — warnings
stop the moment the roster shows the rate at/above the minimum, and a
later dip starts the ladder over at warning 1 instead of jumping straight
to a kick.

**A member who had the minimum and lowers it** skips the friendly
reminder: warning 1 goes out as an official warning right after the
hourly member sync that shows the drop. Warnings 2 and 3 and the kick
follow the normal schedule. When more than 25 members drop in one sync,
nobody is warned immediately and the admins are told, because that points
to a misread member list.

Honours the global `dry_run` (reports what it would send).
`!fra taxwarnings` lists everyone below the minimum with their warning
count; `!fra taxwarnings scan` runs a pass on demand. All knobs are
live-settable via `!fra set` (`tax_warnings.min_rate`, `min_days_between`,
`grace_hours`, `max_per_run`, `auto_kick`, `interval_hours`).

### One command per member (`/dossier`)

`/dossier <member>` and the button on the **dossier panel**
(`discord.channels.dossier_panel`; it replaced the member-management
panel) open the same screen. `/member` and the sanction commands still
exist unchanged. Everything opens privately.

* **Finding**: Discord id or @mention, Discord name, in-game id, in-game
  name. Several matches give a list to pick from. Someone who is only on
  Discord can be opened and warned; mute, kick and ban need a verified
  game account.
* **Full history** puts everything on file in a text file, visible only
  to you: details, every sanction with notes and changes, all requests
  and missions, and the complete timeline.
* **Warn** records any warning type. Verbal warnings given here are on
  file but never count towards removal.
* **One incident, one offense**: when a mute follows a warning (or the
  other way round) within 24 hours, a button says whether they are about
  the same incident. It starts on *yes* when the Code of Conduct rule is
  the same. Together they then count once.
* **Mute / Kick / Ban** always ask for confirmation. A kick or ban really
  removes the member and is only recorded when the game accepted it; the
  member list then has to confirm it, otherwise the sanction is revoked
  and the admins are told. A mute is only set in the game while
  `sanctions.mute_execution_enabled` is on; the confirmation says so when
  it is off. With `dry_run` on, none of the three does or records
  anything.
* **Manage sanction** (admins only) edits the reason and notes, changes a
  warning's type, or revokes.
* **Unlink Discord** (admins only) breaks the link between the Discord
  account and the in-game id and takes the verified role off, like
  `!unlink`.

A ban given **in the game** ("not allowed to apply", also for somebody
who already left) is imported from the alliance log as an unverified Ban,
dated when it happened, and shown on the dossier straight away. "Allowed
to apply" lifts it again.

### Leave feedback ("why did you leave?")

Members who **leave the alliance on their own** (alliance log "Left the
alliance" — never a kick, including the tax auto-kick) get one English
in-game PM asking why, with a short multiple-choice list (other alliance,
not enough missions/events, the 5% contribution/rules, training/buildings,
stopped playing, something else). Their replies arrive as normal in-game
PMs, so they show up in the **DM-mirror forum** where staff can read and
answer them; every PM sent is listed in the admin channel (👋 Leave
feedback) and in the member's history.

* sent `automation.leave_feedback.delay_minutes` (default 60) after the
  leave — and **not** when the player has rejoined by then;
* **one PM per leave**: someone who comes back and leaves again is asked
  again, never twice about the same leave (two leaves within one delay
  window get a single PM); skipped when the player turned bot PMs off
  (`/ingame-pms off`);
* never retroactive: only leaves after the feature was first enabled, and
  never for a leave older than 48 h (outage / late log sync);
* at most 3 PMs per pass (every 10 min); honours `dry_run`.

On by default; `!fra set leave_feedback.enabled off` stops it (live).
The text lives in `fra_bot/services/leave_feedback.py`.

### Important Alliance Announcements (in-game line above the chat)

The one-line "Important Alliance Announcements" text (alliance text page,
`/veband/text/edit`, **max 200 characters**) is managed from Discord:

* `!fra announce` — what the game shows now, the saved text, auto-refresh
  status and the placeholder list;
* `!fra announce set <text>` — save a text and put it in the game at once,
  e.g. `!fra announce set 📚 Free classes: {free_classes} • {tip}`;
* `!fra announce preview [text]` — render without saving;
  `!fra announce refresh` — re-render the saved text and save it now;
* `!fra announce auto on|off [minutes]` — automatic refresh
  (`automation.announcements.enabled` / `.interval_minutes`, default off /
  60, both live): the text is re-rendered — with the next tip — and saved
  only when it changed. While it is on the bot owns the line; an edit made
  in the game is overwritten at the next refresh;
* `!fra announce tips`, `tips add <tip>`, `tips remove <n>` — the tips
  `{tip}` rotates through. A tip may use the other placeholders, so a
  template of just `{tip}` alternates whole lines (e.g. a fixed info line
  and `📚 Free training classes right now: {free_classes}`). A text that
  comes out empty is never saved.

Placeholders: `{free_classes}` (e.g. `Fire 4 · EMS 32`, only types with a
free class), `{free_total}`, `{free_fire}`, `{free_police}`, `{free_ems}`,
`{free_water}` (from the hourly class-availability walk), `{members}`,
`{tip}`, `{updated}` (e.g. `20:15 UTC`). A text is checked against the 200
characters with today's numbers and the longest tip before it is accepted.

The page saves ALL alliance texts at once (description, rules, welcome PM,
Discord webhook), so every save resends the others exactly as the game
shows them and re-reads the page afterwards: a save only counts when the
game shows the new line, and any other text that changed is reported
(🚨). Honours `dry_run`. The save code (`fra_bot/mc/alliance_text.py`)
already knows the other fields, for later features.

### Built-in eventpinger

Because the bot starts every alliance mission/event itself, it doesn't need
to watch a channel for MissionChief announcements. Each **confirmed** start
is recorded in an outbox and posted as a role ping in
`discord.channels.event_pings`: always the Notify-Event role
(`discord.notify_event_role_id`), plus the region role when the mission's
coordinates resolve to one — roles named like `Michigan (MI)` /
`Bermuda (BM)` / `Germany (DE)`, using the old eventpinger cog's logic
(reverse geocode first, then US state names, ZIP ranges, place aliases and
Bermuda postal codes as text fallbacks). The embed shows what started,
where, the region, and the next queued/rotation location with its expected
start time. Dry-run starts never ping; stale pings (>24h) are dropped.
Both settings can be changed live with `!fra set`.

### Self-maintaining panels

The Discord panels (mission requests, training/building requests, member
dossier) place and replace themselves — no manual reposting. On startup
and every half hour the bot makes sure each configured panel channel holds
exactly **one** current panel: a missing/deleted panel is posted, a panel
whose text changed with an update is **edited in place** (it keeps its
position), a panel whose channel changed in config moves along, and stray
old copies are cleaned up. Channels: `automation.mission.panel_channel_id`
(mission), `discord.channels.request_panel` (training/building),
`discord.channels.dossier_panel` (member dossier) and
`discord.channels.class_panel` (free training classes per agency — an
hourly job refreshes the counts and the panel is edited in place, so the
channel always shows current numbers) — all settable live with
`!fra set`; 0 disables a panel. The manual commands still exist for a
forced repost.

### Routing alliance logs to extra channels

Every alliance-log line is classified into a *type* (`building_constructed`,
`building_destroyed`, `extension_started`, `expansion_finished`,
`added_to_alliance`, `contributed_to_alliance`, … 33 in all). Besides the
single `alliance_logs` feed, you can **duplicate** chosen types into other
channels — e.g. all building logs into `#construction`, all admin changes
into a staff channel:

```
!fra logroutes keys                        # list the types + group aliases
!fra logroutes add #construction building  # a whole group…
!fra logroutes add #staff admin moderation # …or several at once
!fra logroutes add #audit all              # everything (incl. future types)
!fra logroutes                             # show the current routes
!fra logroutes remove #construction building_destroyed   # drop one type
!fra logroutes remove #construction        # or the whole channel
```

A *type* is an exact key, a **group alias** (`building`, `member`, `admin`,
`moderation`, `course`, `mission`), `all`, or `unknown` (unclassified
lines). The log still posts to the main `alliance_logs` channel; the route
is an extra **copy** — routing at the main channel itself is suppressed so
nothing double-posts there. Routes are stored in the database and applied
live (no restart). Enabling routing never replays history: existing logs are
marked already-routed, so only logs arriving *after* you add a route are
mirrored. Routing is best-effort — the main feed is the source of truth, so
a copy lost to a transient Discord error is not retried (it's still in the
main channel).

### Missions-database forum

Every mission MissionChief can generate (from the game's own
`einsaetze.json`) gets its **own forum post**, fully in English: credits,
generating building, vehicle/equipment requirements, trainings, unlock
prerequisites, patients (count, transport chance, hospital departments),
prisoners, vehicles to tow, POIs and expandable missions. The bot manages
the forum itself — it creates the tag set (9 disciplines like Fire/EMS/
Police/Water, plus attributes like Patients, Prisoners, Extension Needed
and High Credits, max 5 per post) and turns "require a tag" on.

Point it at a forum with `!fra set missions_forum <forum channel id>` and
enable the daily check with `!fra set automation.missions_forum.enabled on`
(runs at `sync_time`, default 04:00). New missions are posted; a mission
whose data changed gets its existing post **edited in place** (no
duplicate — dedup lives in SQLite, and `!fra missionsforum adopt` can
rebuild that mapping from the thread titles after a database loss). When
the **game** changes a mission, the thread additionally gets a new
message with the full current card (readable change history, and the post
bumps in the forum) — a bot-side re-render after an update never does
this, so a format change can't spam 1,200 threads.
Missions removed from the game keep their post. The initial backfill
(~1,200+ missions) is paced (2 s between posts, at most
`max_posts_per_run` per run, default 100) and continues **hourly** until
it is complete — an interrupted run (restart, crash) is caught up within
the hour instead of waiting for the next day's sync. Every post is
archived right after writing: Discord caps a guild at 1000 *active*
threads, which the catalog alone would exceed — archived forum posts stay
visible, searchable and tag-filterable, and a member's reply re-opens
one automatically. `!fra missionsforum sync` runs a pass on demand, and
`!fra missionsforum` shows the backfill progress.

Optionally (`!fra set announce_new on`, default **off**) each brand-new
mission is announced in `discord.channels.mission_announce` (default
`1524842963316773036`) with a link to its forum post, and game-side
mission changes get **one bundled announcement** per sync (however many
missions a balance patch touched — never a ping storm). Set
`!fra set mission_announce_role @role` to ping a role on those
announcements (default: no ping). The initial backfill never announces.

### Vehicles-database forum

The same treatment for **vehicles**: every vehicle in the game gets its own
forum post — price (credits/coins), crew, the buildings that can buy it,
water/foam tanks and pump, required trainings, trailer flag and any special
notes. The catalog comes from the community **LSS-Manager** project (the
authoritative machine-readable list; MissionChief exposes no clean vehicle
endpoint), fetched from GitHub, so this sync never touches the game and runs
regardless of `dry_run`. The bot creates the tag set itself (8 tags:
Fire/EMS/Police/Water Rescue plus Water/Pump, Training required, Trailer and
Other, max 5 per post) and turns "require a tag" on.

It points at `1525985400521490607` by default; change it with
`!fra set vehicles_forum <forum channel id>` and enable the daily check with
`!fra set automation.vehicles_forum.enabled on` (runs at `sync_time`,
default 04:30). Everything else mirrors the missions forum: new vehicles are
posted, a changed vehicle's post is **edited in place** (dedup in SQLite,
`!fra vehiclesforum adopt` rebuilds the mapping after a database loss), a
real data change also drops an "updated" card in the thread while a bot-side
re-render stays silent, posting is paced and archived-after-write, and the
backfill continues **hourly** until complete. `!fra vehiclesforum sync` runs
a pass on demand and `!fra vehiclesforum` shows progress. New/changed
vehicles can optionally be announced in `discord.channels.vehicle_announce`
(`!fra set automation.vehicles_forum.announce_new on`, default **off**; the
initial backfill never announces).

### In-game DM mirror

Every MissionChief PM conversation gets its own thread in the
`discord.channels.dm_mirror` forum (default `1517694938501087342`). The
inbox is scanned every `automation.dm_mirror.interval` minutes (default
15, off by default — `!fra set automation.dm_mirror.enabled on`): incoming
messages land in the matching thread, and conversations the bot account
itself started (tax warnings, requester DMs, or a PM sent by hand in the
game) are mirrored too — any conversation the mirror doesn't know yet is
picked up whole, both directions (📥 member / 📤 us, with real timestamps).

**Replying happens in Discord**: staff (admins, `admin_role_ids` or
`staff_role_ids`) simply type in the thread and the bot posts it into the
game conversation — ✅ means the game confirmed delivery, ⚠️ means it
refused (with the reason). Messages starting with `!` are ignored so bot
commands can be used inside a thread. Replies honour the global `dry_run`
(the scan itself is read-only and always runs). Duplicates are prevented
by a per-conversation timestamp marker, and a reply sent via Discord is
not mirrored back on the next scan.

There is also a **message panel** with buttons (like the old bot):
✉️ Send message (form), 📥 Check inbox, ↩️ Reply by conversation number —
self-maintained in `discord.channels.dm_panel` (default the event-pings
channel, `0` disables it), staff-gated, results shown privately.

### Updating from Discord

`!fra update` fetches the latest code on the bot's branch, installs any
new dependencies into its virtualenv, and restarts in place (no SSH, no
sudo needed). It reports the changelog and restarts within ~15 seconds.
If there's nothing new it just says "Already up to date". Configuration
(`config.yaml`, `.env`) and the database are never touched. You can
still update over SSH by re-running `install.sh`.

## Development

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

Project layout:

```
fra_bot/
├── config.py            # YAML + .env configuration
├── bot.py               # discord.py bot, job scheduling
├── core/                # pacing (rate limits), scheduler
├── mc/                  # MissionChief client (login, cookies, retries)
│   └── parsers/         # one defensive parser per page type
├── db/                  # aiosqlite + migrations + repositories
│   └── migrations/      # numbered .sql files
├── geo/                 # Google Maps link parsing + geocoding
├── services/            # sync + board automation services
└── cogs/                # Discord layer (publisher, reports, admin, automation)
```
