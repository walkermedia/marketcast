# marketcast

Splits one network feed (e.g. ChannelQ over Icecast, or Livewire straight off
the satellite receiver) into many localized market streams. Each market gets its
own legal IDs, liners and local commercial breaks, driven by cues in the
stream metadata or by the satellite receiver's relay closures. Each market
comes out as its own HLS stream for an Optimod 5950 (or any HLS consumer),
and/or is pushed to a mount on an Icecast server.

```
                       ┌──────────── one container ─────────────────────────────┐
 ChannelQ Icecast ──►  │ ingest: HTTP + ICY metadata ─► ffmpeg decode           │
   or Livewire RTP ──► │      or native Livewire/AES67 receiver (L24 multicast) │
 sat. relays → GPIO ─► │ LWRP GPIO listener   │ cues (sample-stamped)  │ PCM 48k │
                       │              ▼                        ▼                │
                       │        jitter buffer ──► 50 ms real-time mix loop      │
                       │                            │  │  │ ... ×45             │
                       │      per market:  network bus (duck / mute)            │
                       │                 + break bus (spots → fill)             │
                       │                 + overlay bus (liners, legal IDs)      │
                       │                            ▼  ▼  ▼                     │
                       │             ffmpeg AAC → HLS   /hls/<market>/index.m3u8│ ──► 5950s
                       │  HTTP :8080  status · health · cue API · HLS files     │
                       └────────────────────────────────────────────────────────┘
```

This repository also holds **onair**, a separate container for music automation. It plays
a music library from disk to a Livewire channel, from GSelector logs or its own category
scheduler. See [onair/README.md](onair/README.md); it deploys as its own stack from
`docker-compose.onair.yml`.

One installation can run **several networks** at once, each with its own feed,
cues, clocks and markets (see [Several networks](#several-networks)).

The network audio is decoded **once** and shared by every market. Per market,
the only costs are a few numpy operations per 50 ms block and one AAC encoder.
Measured mix cost for 45 markets is about 1.4% of one core, so the encoders
are nearly all of the CPU.

## What it does

| Network cue in metadata | Every market does |
|---|---|
| `LINER` (opt. `cat=weather`) | Ducks the network (‑12 dB default), plays the next liner from its rotation over it, then unducks. Ignored during a break. |
| `LEGAL_ID` | Same as a liner, but plays the market's legal ID first in the queue. During a break it plays right after the current spot. With `legal_id_mix: under`, the network stays at full level and the ID plays beneath it instead (see below). |
| `BREAK_START` (opt. `id=B dur=120`) | Fades and mutes the network, then plays the local break. |
| `BREAK_END` | Rejoins the network. `cut` (default) rejoins on the cue. `finish` lets the current spot end first. |

**Legal IDs under the network.** By default a legal ID plays over the network,
which ducks. To have IDs play quietly beneath the network audio, set this in
**Market defaults → Legal ID & failsafes → How legal IDs mix** (or for one
market under Markets → Other overrides):

```yaml
mix:
  legal_id_mix: under       # over (default) | under
  legal_id_under_db: -12    # ID level beneath the network; raise toward 0 if it's too quiet
```

The ID starts at once (there's no duck lead), the network keeps playing at full
level, and liners keep ducking as before. It applies live.

How a local break gets its content:

1. It finds the **program clock slot** that the break belongs to: by `id=` if
   the network sends one, otherwise the slot nearest in time within `window_s`.
   Each market uses its own time zone.
2. If a **traffic log** exists for that day/hour/slot, it plays those spots in
   that order.
3. If there is no log, it plays the slot's clock items from the category
   rotations (`spots ×3, promos ×1`...).
4. If the spots run out before the network rejoins, it plays the **fill**
   rotation. If there is no slot or no spots, the network stays muted and fill
   plays.
5. The break ends on `BREAK_END`, after `dur=` seconds, or after
   `max_break_s` (default 360 s) as a safety net.
6. If the market has audio in its **rejoin** folder (`<market>/rejoin`, or
   `_shared/rejoin` for every market), one cut plays as the break ends, how
   ever it ends. Upload rejoin cuts on the **Audio** tab. If both folders are
   empty, the break ends straight back to the network.
   - **Over the network's rejoin** (default, `mix.rejoin_mix: over`): the
     network comes straight back, ducked, and the cut plays over its rejoin
     music or bed. Then the network rises to full level.
     `mix.rejoin_duck_db` sets how far the network ducks (default: same as
     under liners).
   - **In the clear** (`mix.rejoin_mix: clear`): the cut is the break's last
     item, with the network still muted. The network comes back when it ends,
     so its return is delayed by the cut's length.
   - With the `finish` policy, the current spot ends first either way.
     `mix.rejoin_db` sets the cut's level.

Safety nets:

- **Legal ID failsafe:** if no ID aired from :55 to :02, one is forced over the
  network at :02 and flagged `FAILSAFE` in the as‑run log.
- **Network loss:** after 10 s of no network audio, each market plays its
  `fallback` rotation until the feed returns. The ingest reconnects
  automatically and rotates through the backup URLs.
- **Encoder crash:** each encoder runs in its own thread and restarts by
  itself. A stalled encoder drops its own audio without holding up the other
  markets.
- **As‑run log** per market per day, in `/data/asrun/<market>/YYYY-MM-DD.csv`,
  for affidavits. Rotation positions persist across restarts.

## Inputs

| Network feed | Config | Where cues come from |
|---|---|---|
| Icecast / Shoutcast | `source.type: icecast`, `urls: [...]` | ICY `StreamTitle` metadata, GPIO and/or the cue API |
| Livewire / Livewire+ / AES67 from the satellite receiver | `source.type: livewire`, `channel: 1234` (or `address:`), `interface:` | GPIO (the receiver's relays) and/or the cue API |
| Anything else ffmpeg can open | `source.type: ffmpeg` | GPIO and/or the cue API |

**Icecast streams that need a sign-in.** Set **Username** and **Password** on
Input & cues (`source.username` / `source.password`). They're sent to every
URL in the list, and the password may contain any characters. You can also
put `user:password@` in a URL; that URL's own sign-in then wins, and it works
even with `@ # / ? :` in the password, but the fields keep it out of sight.
The password never appears in the logs, on Status or in the inspector.

If the feed won't connect, Status says why in plain words:
- the server wants a sign-in, or refused the username/password (401);
- it refused the account or the mount is full (403);
- there's no such mount (404; mount names are case-sensitive);
- the server name can't be looked up, the port refused or didn't answer;
- https failed.

**Diagnose a stream.** **Diagnose stream** on Input & cues (or **Diagnose** next
to a feed error on Status) checks each URL from the marketcast server, step by
step, and says where it stops and what to do:

1. **URL** — http(s)://, port, mount.
2. **Address** — name lookup. It also tells a private address (LAN or VPN only)
   from a public one.
3. **Route** — whether a Docker network overlaps the address.
4. **Connect** — on a timeout, it probes other ports to tell "machine
   unreachable" from "port blocked".
5. **Secure** — the https certificate.
6. **Request** — sign-in, redirects, the server's headers. It spots a web page,
   a playlist (.m3u/.pls) or HLS (.m3u8) given instead of the stream.
7. **Audio** — a few seconds of data: rate vs bitrate, and metadata.
8. **Decode** — ffmpeg decodes what arrived.

It uses the URLs, username and password as typed, saved or not. From the
container's console (Portainer → Container → Console):

```sh
python -m marketcast.diagnose http://server:8000/mount [username password]
```

**Livewire.**
- marketcast receives the multicast RTP stream itself (L24 or L16, 48 kHz),
  with no ffmpeg in the input path. A Livewire channel number is converted to
  its standard‑stream group `239.192.<hi>.<lo>:5004`.
- Lost packets are replaced with silence, using the RTP timestamps, so the
  timing never slips.
- After `timeout_s` with no packets it rejoins the group, then tries the backup
  channels.
- Use a Livewire **standard stream** (5 ms packets) or an AES67 stream rather
  than a low‑latency livestream: livestreams send 4000 packets per second for
  no benefit here.
- The container must be on the Livewire VLAN. Use `network_mode: host` or a
  macvlan network, and set `interface:` to that NIC's IP.
- Set `engine.prebuffer_s` down to about 0.5 s for LAN audio.

**Clock drift.**
- An Icecast encoder or a PTP‑locked Livewire source never runs at exactly the
  server's clock rate.
- The jitter buffer holds its latency on target by reading one sample more or
  fewer per 50 ms block and resampling. That is a 0.04% speed change, which is
  inaudible.
- It skips ahead or re‑primes only in an emergency.
- `/status` reports `drift_corrections` and the packet loss counts.

**Satellite receiver relays (GPIO).**
- Wire the receiver's relay outputs into an Axia GPIO node. marketcast
  connects to the node's LWRP port (TCP 93), subscribes with `ADD GPI`, and
  watches the `GPI <port> <pins>` state reports (`l` = closed).
- The receiver **pulses** its relays, so each rule fires on the closure
  (`when: closed`) and the reopening is ignored. Use the key `when:`, not
  `on:`, because YAML reads a bare `on` as `true`.
- Contact bounce inside `debounce_ms` (default 250 ms) counts as one pulse.
- A pulse only marks a moment, so a break needs one of these ways to end:

| Receiver's relay scheme | Mapping |
|---|---|
| Separate start and rejoin pulses (preferred) | `break_start` on one relay, `break_end` on another |
| No rejoin pulse; each relay means a break of a set length | `break_start` with `duration: 60` (one relay per length) |
| One relay pulses at both the start and the end of the break | `break_toggle`, with a `duration:` as a safety cap |

- **Start pulse with no rejoin** (some syndicators): map only `break_start`.
  The break then ends after the first length found, in this order:
  1. a `duration:` on the relay rule (or `dur=` in the metadata);
  2. the matched clock slot's `duration_s`;
  3. the feed's `mix.default_break_s`.
  
  Set `mix.rejoin_after_spots: true` to rejoin as soon as the local spots run
  out. With no length from any of these, the break runs to `max_break_s`.
  marketcast warns at startup about clock breaks that have no length, and the
  as‑run log records where each break's length came from (`length_from`).
- **Each trigger does one job.** A break starts only on `break_start` (or a
  toggle). A feed that sends rejoins ends each break on its rejoin. The clock's
  `duration_s` and `default_break_s` don't cut those breaks short; they only
  give the length for feeds with no rejoin. `max_break_s` still ends a break
  whose rejoin never comes. A `legal_id` plays the ID and nothing else: over
  the network program, or inside the break if one is running. It never starts
  a break.
- **Legal IDs from their own trigger.** When the feed's relay, UDP or metadata
  map has a `legal_id` rule, IDs play only from that trigger, for example at
  59:50. A clock slot's `legal_id: start|end` then doesn't add a second ID to
  the break. The as-run log shows `"legal_id": "own trigger"` for those breaks.
  Set `engine.legal_id_from_trigger: false` to have the clock add them anyway.
  The legal ID failsafe still plays one if no ID aired near the top of the hour.
- **Take or skip breaks, per market.** Each market row on the Status page has
  a **Take breaks / Skip** switch (operator role). With Skip, a break cue
  leaves that market on the network audio instead of muting it: no local
  spots, no silence, and the spot rotations don't advance. Legal IDs and
  rejoins still play, over the network:
  - legal IDs from their own trigger (59:50) play as usual;
  - a clock slot's `legal_id: start` plays when the break starts, and
    `legal_id: end` plays at the rejoin;
  - the rejoin cut plays when the network rejoins, ducking the network as it
    does after a taken break (even with `rejoin_mix: clear`, since the network
    is on the air). On a feed that sends no rejoin, it plays when the break's
    length (cue `dur=`, clock `duration_s` or `default_break_s`) runs out.

  Switching to Skip during a break ends it
  and brings the network straight back. The status shows "Skipped break A ·
  on the network m:ss" until the network's rejoin, and the as-run log records
  `BREAK_SKIPPED` / `SKIPPED_END`. The switch is saved in the market's state
  file, so it survives restarts and redeploys.
- **ID and rejoin messages win.** When one message matches more than one rule
  (for example `BREAK ID` against both `^BREAK` and `ID`), a `legal_id` rule
  wins, then a `break_end` rule, so an ID or rejoin is never read as a break
  start. This applies to metadata triggers and UDP messages. The default
  metadata rules also read `BREAK END` / `BREAK-END` as a rejoin and
  `BREAK ID` / `STATION ID` as a legal ID.
- **Per syndicator.** Each syndicator's feed runs as its own config and
  container, with its own source, relay map, clocks and break lengths, so
  different syndicators can use different relay schemes.
- `break_toggle` has an inherent risk: one missed pulse would leave every
  later break inverted, muting network program and airing it during the
  breaks. To limit this, a toggle pulse that arrives after a break already
  ended on its timer is treated as that break's late end, not as a new break,
  if it comes within `toggle_holdoff_s` (60 s) of that end or within
  `max_break_s` of that break's start. Every break is also
  capped by `duration` / `max_break_s`. Separate start and rejoin relays don't
  have this problem.
- The first report after connecting is only a baseline, so reconnecting never
  starts a break by itself.
- A GPIO cue is stamped onto the network audio that arrived at that same
  instant. That is the audio the relay belongs to, so the break lines up even
  with a jitter buffer in between.
- `/health` reports an error if the GPIO node is disconnected.

## Cue format: agree on this with the network

The default rules expect the cue word at the start of the ICY `StreamTitle`,
with optional `key=value` tokens after it in any order:

```
StreamTitle='BREAK_START id=B dur=120';
StreamTitle='BREAK_END';
StreamTitle='LEGAL_ID';
StreamTitle='LINER cat=weather';      -> plays from category liners_weather if the market has it
```

- If ChannelQ already sends something different, change the regexes under
  `triggers:` in the config. Nothing else in the code depends on the cue
  wording.
- To see what the network actually sends, use the **Icecast inspector** (Input
  & cues tab, under the metadata patterns). It lists every metadata change from
  the feed, newest first, with all its ICY fields and what it cued: which
  pattern matched and whether it fired. It also shows when the same metadata
  was sent again, which doesn't cue again. A "Your patterns" column shows what
  the patterns would do with your unsaved edits. "Make a pattern…" on any row
  turns that title into a pattern (edit it, pick the action, then Save; it
  applies live). You can also type a title to see what it would cue. The
  inspector keeps the last 300 changes per network, in memory, and starts empty
  after a restart.
- A cue fires when the title **changes**. The network should go back to normal
  song metadata between two identical cues, or add a sequence token
  (`LINER seq=812`).
- A cue that is already in the title when the system connects is ignored by
  default (`fire_initial_cue: false`). This avoids starting a full local break
  in the middle of a network break after a restart.
- The system maps the byte position of each metadata block to the decoded
  sample it belongs to, so cues land with the audio, not when the metadata
  arrived. If the network's cues run early or late, adjust `cue_offset_ms`.

For a source without ICY metadata (HLS, SRT, RTP…), use `source.type: ffmpeg`
and send cues to the HTTP API instead.

## Media layout

```
/media/
  _shared/promos/  _shared/fill/  _shared/fallback/
  kabc/
    liners/      *.wav|mp3|flac|m4a…   (rotation, shuffle)
    legal_ids/
    spots/
    traffic/2026-12-11.csv             (optional; see below)
```

Files are rescanned every 60 s, so new media can be dropped in with rsync or
SMB without a restart. Everything is decoded ahead of time on background
threads. Upcoming breaks are preloaded 3 minutes before their clock time.

**Traffic log** (`<market>/traffic/YYYY-MM-DD.csv`), exported from your
traffic system:

```
hour,slot,file
14,A,spots/acme_tires_30.wav
14,A,spots/bobs_furniture_60.mp3
14,B,-                         # intentionally empty break (fill plays)
```

`slot` is the slot name from the program clock. File paths are relative to
`<market>/spots`.

## Config

See [config/station.yaml](config/station.yaml). It is fully commented and
covers the source, triggers, HLS, clocks, schedule, per‑market defaults and
markets. Every value under `market_defaults` can be overridden per market. To
manage 45 markets, either list them in short form or set `markets_dir:` and
put one YAML file per market in that folder.

### Several networks

One installation can run more than one radio network. Each network has its
own feed (Icecast or Livewire), cue inputs (metadata, GPIO, UDP), clocks,
schedule, market defaults and markets. The web UI, user accounts, HLS, the
media folder and the audio cache are shared.

The easy way is the **Networks** tab → **Add a second network**. It names the
network you have now and moves its settings into the first network unchanged.
The new network can start from a copy of the current network's clocks,
schedule, market defaults and cue rules. Then set its feed on **Input & cues**,
add its markets on **Markets**, and save and restart. A menu at the top of the
Clocks, Schedule, Markets, Audio, Market defaults, Input & cues and Output tabs
picks the network you're editing. Status groups markets by network, with cue
buttons for each network.

In YAML:

```yaml
media_root: /media          # shared by every network: media_root, data_dir,
http: {port: 8080}          # output_dir, http, hls, cache
market_defaults:            # anything else at the top is a default every
  timezone: America/Chicago #   network inherits (a network's own value wins)
networks:
  - id: channelq            # letters, digits, - and _
    name: ChannelQ
    source: {type: icecast, urls: ["https://example.com/channelq"]}
    udp: {port: 5005, map: [...]}
    clocks: {...}
    markets: [wsmw-hd2, kabc-hd3]
  - id: talk
    name: Talk network
    source: {type: livewire, channel: 4321}
    udp: {port: 5006, map: [...]}   # each network needs its own UDP port
    markets: [wsmw-hd4]
```

- **Market ids must be unique across all networks.** They name the streams
  (`/hls/<market>/index.m3u8`) and the media folders, which stay the same.
- A file without `networks:` is one network, exactly as before.
- Adding or removing a network, or changing a network's feed, needs a restart.
  Everything that applied live before still applies live, per network.
- `POST /api/cue` takes `"network": "<id>"` to cue every market of one network.
- With Livewire, all networks share the container's host networking, so each
  network just names its own channel.

## Web UI

Open `http://<host>:8080/` in a browser. The ◐ / ☀ / ☾ button at the top
switches the theme: Auto (follows the computer), Light or Dark. It's remembered
in each browser. Tabs:

| Tab | What you do there | Takes effect |
|---|---|---|
| Status | live view of the feed, buffer, GPIO and every market (mode, next break and its length, encoder); manual Liner / Legal ID / Break / Rejoin buttons per market or all; Restart engine | now |
| Clocks | break positions in the hour on a timeline: time, **length** (what ends a break when the feed sends no rejoin), break ID, legal ID before/after, and the local content (category × count) | live |
| Schedule | default clock and day/hour rules, with a week-at-a-glance grid | live |
| Markets | add (one at a time or pasted in bulk), rename, time zone, per-market overrides, and **Legal IDs → Pick…** | names/zones/audio live; adding or removing a market needs a restart |
| Market defaults | mix levels, break policy, default break length, legal ID failsafe, category folders | live |
| Input & cues | Icecast / Livewire / ffmpeg source, jitter buffer, GPIO node and relay map, metadata patterns, whether the feed sends a rejoin | restart |
| Output | HLS settings, port, automation key, audio cache | restart |
| Users | (admins) add users, set roles and passwords, sign people out | now |
| YAML | the config file itself | as above |

Changes collect in a bar at the bottom. **Check** validates without saving
(bad times, unknown time zones, missing categories, clock breaks with no length
when the feed sends no rejoin, markets with no audio for a category). **Save &
apply** writes the file, keeping its comments, with a timestamped backup in
`config/.backups/` (the last 30 are kept), and applies it without interrupting
the streams. If a change needs a restart, the UI asks first: all streams drop
for a few seconds during one.

**Uploading audio.** The **Audio** tab shows, for the market you choose, one
card per category: legal IDs, liners, spots, promos, fill, fallback and any you
add. Each card shows the folder the market plays from and its files. To add audio,
drop files onto a card (or click it to choose). Tick **Upload to every market's
folder** to put the same file in every market's folder for that category, for
example a network-wide liner. New files go on air at the next rotation, with no
save or restart. ▶ plays a file in the browser. ✕ removes it: the file moves to
`.trash` in the media folder, so a mistake can be undone by moving it back.
**Shared folders (all markets)** shows folders every market plays from, such as
`_shared/fill`.

**Picking legal IDs (or any audio) per market.** In Markets, click **Pick…**
in the Legal IDs column. You can browse the media folder, play any file in
the browser, upload files from your computer into the current folder, and tick
the ones this market should play (order them with ↑, or add a whole folder).
**Use selection** then **Save** applies it live. The market then plays only
those files, in its category's rotation order. Clear the selection to go back
to playing everything in the market's own `legal_ids` folder. The Category
menu in the same window does the same for liners, spots, fill and the rest.
In YAML this is just a list of paths under the media root:

```yaml
markets:
  - id: kxyz
    categories:
      legal_ids: { path: [kxyz/legal_ids/KXYZ ID 1.wav, kxyz/legal_ids/KXYZ ID 2.wav] }
```

The config folder (`/config`) and media folder (`/media`) are mounted
read-write in `docker-compose.yml` so the UI can save and upload. Add `:ro` to
either mount to lock that down: the UI then shows the config as read-only, or
reports that uploads aren't allowed.

## Users and sign-in

Everyone signs in with their own username and password. Each user has a role,
and each role can do everything the roles above it in this table can:

| Role | Can |
|---|---|
| viewer | see Status |
| operator | fire manual cues (liner, legal ID, break, rejoin) |
| editor | change every setting, pick and upload audio, restart the engine |
| admin | add and remove users, set roles and passwords |

**First run.** With no accounts yet, the server prints a one-time setup code in
its log:

```
docker compose logs marketcast | grep "setup code"
```

Open the web UI, enter the code and create the first admin. Admins then add
everyone else from the **Users** tab. You can also manage accounts from the
command line (handy for recovery):

```bash
docker compose exec marketcast python -m marketcast users add alice --role editor
docker compose exec marketcast python -m marketcast users passwd alice
docker compose exec marketcast python -m marketcast users role alice operator
docker compose exec marketcast python -m marketcast users list
docker compose exec marketcast python -m marketcast users signout alice   # end their sessions
docker compose exec marketcast python -m marketcast users remove alice
```

**How it's stored.** Accounts live in `/data/users.json`, not in the station
config, so the config can be copied or committed without credentials.
Passwords are hashed with scrypt. A session is a signed cookie that lasts 12
hours and renews while the UI is open. HttpOnly and SameSite=Strict are always
set; Secure is set when a proxy sends `X-Forwarded-Proto: https`. Sessions
survive an engine restart. Changing someone's password or role, or "Sign out
everywhere", ends all their sessions. After five wrong passwords, sign-in for
that name from that address pauses for five minutes. Sign-ins, config saves,
uploads, cues and restarts are logged with the username.

**Put HTTPS in front of it** (nginx, Caddy, Traefik) if the UI is reachable
beyond a trusted network: the built-in server speaks plain HTTP.

**Automation key.** Scripts and other systems (traffic, a playout system
firing cues) can skip sign-in: set `API_TOKEN` (or `http.token`) and send
`Authorization: Bearer <key>`. The key acts with the role in `http.token_role`,
`operator` by default (cues only).

## Run it

```bash
docker compose up -d --build
curl localhost:8080/status
# point each 5950 at  http://<host>:8080/hls/<market>/index.m3u8
```

Validate the config and media before going live:
`docker compose run --rm marketcast --check`.

**Density / sharding.** One container can run all 45 markets. To spread them
across cores or hosts, run several containers with `MARKETS=a,b,c` set to a
different subset each. Each container pulls the network feed once. HLS
segments go to a tmpfs. At scale, put nginx in front of `/hls` (or serve the
`/hls` volume directly) instead of the built‑in server.

### Deploy with Portainer

The repository is private, so Portainer needs a GitHub token to read it.

1. **Make a token on GitHub.** Go to Settings → Developer settings → Personal
   access tokens → Fine-grained tokens. Give it access to
   `walkermedia/marketcast` only, with **Contents: Read-only**, and set an
   expiry.
2. **Folders on the Docker host:** nothing to prepare. Docker creates
   `/srv/marketcast/{config,media,data}` on first deploy. On every start the
   container takes ownership of them for its own user (uid 10001), then drops
   root before doing anything else. Audio goes in `/srv/marketcast/media`
   (`<market>/liners`, `<market>/legal_ids`, `<market>/spots` …; see Media
   layout), or upload it from the web UI. Files copied in later are picked up
   as they are; if the media folder itself is replaced, the next start takes
   ownership again.
   - **SELinux hosts** (RHEL, Rocky, Alma): if the log says it couldn't change
     owners, run `sudo chcon -Rt container_file_t /srv/marketcast` on the host once.
   - **Network shares** (NFS/SMB) mounted as media may refuse the change of
     owner: give uid 10001 read access (write access for uploads) on the share.
3. **Add the stack in Portainer.** Go to Stacks → Add stack and name it `marketcast`.
   Choose **Repository** and fill in:
   - Repository URL: `https://github.com/walkermedia/marketcast`
   - Repository reference: `refs/heads/main`
   - Compose path: `docker-compose.yml`
   - Authentication: on. Username = your GitHub username, Personal Access
     Token = the token from step 1.
   - Environment variables:
     `MARKETCAST_CONFIG=/srv/marketcast/config` (required: otherwise the config
     would live inside Portainer's copy of the repo and be lost on redeploy),
     plus `MARKETCAST_PORT` if 8080 is taken.

   Deploy. Portainer clones the repo and builds the image on the host, which
   takes a minute or two the first time.
4. **First sign-in.** On the first start the container copies the example
   config into `/srv/marketcast/config/station.yaml` and prints a setup code.
   Find the code in Portainer under Containers → marketcast → Logs (search
   "setup code"). Open `http://<host>:8080/`, enter the code, create your
   admin account, then set up the source, markets and outputs in the UI.
5. **Updating.** Push to `main`, then in Portainer open the stack and choose
   **Pull and redeploy**. Tick re-pull/rebuild if offered. Your config,
   accounts and media live in `/srv/marketcast` and are kept. Portainer can also
   redeploy on every push automatically (GitOps updates → polling).

**Ports:** `MARKETCAST_PORT` is the port people and the 5950s browse to. Inside
the container marketcast always listens on 8080, whatever the web UI or
`station.yaml` say, so a settings change can't cut the stream off. (With
`network_mode: host` there is no mapping: set `MARKETCAST_HTTP_PORT` in the
compose file instead.)

**Livewire input** is multicast on the plant LAN. Multicast never reaches a
container on Docker's default bridge network, so a Livewire source needs host
networking. Set these on the stack and redeploy:

| Variable | Value |
|---|---|
| `MARKETCAST_NETWORK_MODE` | `host` |
| `MARKETCAST_HTTP_PORT` | the web port to browse to, e.g. `8095` (with host networking there is no port mapping, so `MARKETCAST_PORT` no longer applies) |

The server needs a network interface on the Livewire VLAN. In the UI, under
**Input & cues**, set **Host NIC IP** to that interface's address. With host
networking, the UDP cue port in the UI is the server's real port: pick one nothing
else uses. When the feed is down, the Status page says why: the group can't be
joined, no audio arrives (wrong channel, wrong interface, no IGMP querier), or
the audio stopped.

## HTTP API

| | |
|---|---|
| `GET /` | the web UI |
| `GET /hls/<market>/index.m3u8` | the stream |
| `GET /status` | (viewer) everything: source, buffer, cache, each market's mode / now playing / recent events / encoder |
| `GET /health` | 200 or 503 with reasons (Docker healthcheck uses it) |
| `GET /api/inspector?network=<id>` | The Icecast feed's recent metadata changes, what each one cued, the ICY stream headers and the patterns in effect. Viewer role. |
| `POST /api/diagnose` | `{"network":"<id>"}` (its saved URLs) or `{"urls":[...],"username":"...","password":"..."}`: a step-by-step check of each stream (see "Diagnose a stream"). Editor role. |
| `POST /api/triggers/test` | `{"rules":[{"match":"TOH ID","action":"legal_id"}],"samples":[{"StreamTitle":"..."}]}`: what each sample would cue, without cueing anything. Viewer role. |
| `POST /api/cue` | `{"action":"break_start","markets":["kabc"],"duration":60}`. Manual or external cues; `markets` omitted = all markets of every network, or add `"network":"<id>"` for one network's markets. Operator role. |
| `POST /api/breaks` | `{"take": false, "markets": ["kabc"]}`: skip local breaks and stay on the network (`true` takes them again). `markets` omitted = every market, or `"network":"<id>"` for one network's. Saved across restarts. Operator role. |
| `GET /api/session` | who is signed in, their role, whether first-run setup is needed |
| `POST /api/login` / `/api/logout` | `{"username","password"}` → session cookie / `{"everywhere": true}` |
| `POST /api/setup` | `{"code","username","password"}`: first admin, only while there are no users |
| `POST /api/password` | `{"current","new"}`: change your own password |
| `GET` / `POST /api/users` | (admin) list; `{"action":"add|update|remove|revoke","username","role","password"}` |
| `GET /api/config` | the config file (text and parsed), defaults, time zones |
| `POST /api/config/validate` | `{"config":{...}}` or `{"yaml":"..."}` → errors, warnings, what needs a restart |
| `POST /api/config` | same body, plus `"restart": true` to allow a restart. Backs up, saves, applies |
| `POST /api/restart` | restart the engine |
| `GET /api/media?path=kabc/legal_ids` | folders and audio files under the media root (paths can't leave it) |
| `GET /media/<path>` | the audio file, for preview (Range supported) |
| `POST /api/media/upload?path=<folder>&name=<file>` | raw file body. Audio types only; returns 409 if the file exists unless `&overwrite=1` |
| `POST /api/media/delete` | `{"path": "kabc/liners/old.wav"}`: moves the audio file to `.trash/` in the media folder |

`/health` and `/hls/` are open (the 5950s and Docker need them). Everything
else needs a signed-in user with the right role, or the automation key. Requests
made with a session cookie must send `X-Requested-With: marketcast`, which
blocks cross-site form posts. Config, media and restart need the editor role.

## UDP cue messages

Besides metadata in the stream and Livewire GPIO relays, cues can arrive as raw UDP
messages. Many devices can send one to an IP and port when a relay closes or an event
fires, for example an Audiocaster. Turn it on under **Input & cues → UDP messages**, or:

```yaml
udp:
  port: 5005
  allow: [10.10.1.60]          # optional: only accept these senders
  map:
    - { match: '^BREAK',    action: break_start, duration: 120 }
    - { match: 'LEGAL ?ID', action: legal_id }
    - { hex: 'FF 01 02',    action: liner }     # binary payloads
```

- **Matching:** `match` is a case-insensitive regular expression tried against each
  line of the message; first rule wins. `hex` matches raw bytes. Tokens such as
  `id=B dur=90 cat=weather` in the message fill in the cue, as with metadata.
- **Setting it up:** the panel lists the last 20 messages received, with what each
  one did. Send a test from the device, then click **Make rule** next to it.
- **What applies live:** rule changes apply immediately. Turning UDP on, or changing
  its port, needs a restart.
- **Docker:** the container listens on UDP 5005. `docker-compose.yml` publishes
  it as `MARKETCAST_UDP_PORT` (default 5005), so set the device to send to the
  host's IP on that port. Leave the port in the UI at 5005.
- **Status:** `/health` reports a problem if the port can't be opened. The source
  address of each message is shown, and the optional allow list filters on it.

## Icecast output

Each market can also be pushed to an Icecast server, or sent only there. marketcast
connects as the source for one mount per market, like a hardware encoder would.

```yaml
market_defaults:
  outputs: [hls, icecast]          # every market: both. Default is [hls]
  icecast:
    host: icecast.example.com
    port: 8000
    password: change-me            # the source password (or set it in the Output tab)
    mount: "/{market}"             # -> /kabc, /wxyz, ...
    format: mp3                    # mp3 | aac | opus | ogg
    bitrate: 128k
    name: "{name}"                 # Ice-Name; also description, genre, url, public
markets:
  - { id: kabc, name: KABC Los Angeles }
  - { id: wxyz, outputs: [icecast], icecast: { mount: /wxyz-hd, format: aac, bitrate: 96k } }
```

In the web UI, the **Output** tab sets the defaults (which outputs, plus the
server, password, mount pattern, format and stream name). On **Markets**,
each market has HLS / Icecast checkboxes and a ⚙ button for its own mount or
format. Changes apply live: adding Icecast to a market, or changing its mount,
leaves its HLS stream and every other market running.

- **Server versions:** Icecast 2.4 and newer use HTTP PUT. For 2.3, tick
  "Older server" (`legacy: true`), which uses the SOURCE method. TLS:
  `tls: true`. Shoutcast servers aren't supported.
- **Reconnecting:** if the server is unreachable or drops the connection,
  marketcast keeps the encoder running and reconnects after 2, 4, 8, 16, then
  every 30 seconds. Audio from the gap is skipped rather than sent late.
- **Status:** each mount shows connected or not, for how long, and why not,
  e.g. "wrong source password (401)", "mount in use (403)" or "connection
  refused". A down mount also shows in `/health`.
- **Now playing:** on MP3 and AAC mounts, the song title (or the market name
  during local breaks) is sent through Icecast's `/admin/metadata`. If your
  server only allows admins to do that, set `admin_user` / `admin_password`.
- **Testing:** `tools/fake_icecast_ingest.py` is a stand-in server that saves
  each mount to a file.

## HLS output

The output matches the Audacy S3 HLS streams the 5950s already take
(reference: `wolxfm/hls/index.m3u8`):

```
#EXTM3U
#EXT-X-VERSION:6
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:299498725
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-START:TIME-OFFSET=0,PRECISE=YES
#EXT-X-PROGRAM-DATE-TIME:2026-12-11T12:32:41.533Z
#EXTINF:5.995,{"current":{"type":"SONG","title":"...","artist":"...",...},"upcoming":[]}
segments/segment-299498726.aac
```

- The segments are packed ADTS AAC‑LC, 48 kHz stereo, 128k, with no ID3 tags.
  They are about 6 s long and cut on AAC frame boundaries (5.995 or 6.016 s,
  averaging exactly 6.000 s).
- The playlist holds 15 segments, and 5 older segments stay on disk for slow
  clients.
- The playlist is served as `audio/mpegurl` and the segments as `audio/aac`.
- ffmpeg only encodes the audio. marketcast cuts the segments and writes the
  playlist itself, so it controls:
  - the media sequence, which starts at epoch/6 and keeps counting across
    encoder restarts;
  - the `EXT-X-DISCONTINUITY` tag written after a restart;
  - the program date‑time on every segment;
  - the now‑playing JSON in each segment's `#EXTINF` title. On network this is
    the network song, split on `Artist - Title`. During a local break or
    fallback it is the market name, so commercial file names are never shown.
- All of this is under `hls:` in the config. Set `hls.mode: ffmpeg` to use
  ffmpeg's own HLS muxer instead (MPEG‑TS or fMP4 segments).

## Testing without the network

```bash
python tools/make_test_media.py ./testmedia kabc wxyz kdal     # tone-coded media
python tools/fake_icecast.py --file testmedia/network.mp3 --port 8000 \
   --cues "8:LINER;16:LEGAL_ID;24:BREAK_START id=A;36:BREAK_END" --period 60
python -m marketcast -c your-test.yaml
python tools/analyze_hls.py http://localhost:8080/hls/kabc/index.m3u8   # timeline of what aired
pytest tests                                                            # mixer/clock unit tests
```

Each element has its own tone: network 440 Hz, liners 900/950 Hz, ID 1500 Hz,
spots 2000–2400 Hz, promo 2600 Hz and fill 300 Hz. This lets
`analyze_hls.py` show exactly what aired and when.
