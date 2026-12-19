# onair

Music automation in a container. It plays songs from a folder of audio files, segues them,
and sends the program to a Livewire channel. It also keeps a record of every play for
reporting. It runs as a second Portainer stack next to marketcast, from the same repository.

- **Logs:** each day plays a GSelector log from the drop folder. A day with no log is
  scheduled from your own categories, clocks and week grid.
- **Live edits:** add, move, remove and retime anything still to play. You can also play an
  item now, or switch Auto/Manual, Next, Stop and Stop after this. All of it works from the
  browser while the station is on the air.
- **Segues:** cue-in, intro, segue and cue-out markers are found automatically, and you can
  adjust them on a waveform. Songs are levelled to one loudness. Soft times wait for the
  next segue; hard times cut in exactly on time with a fade.
- **Output:** Livewire / AES67 RTP multicast, L24 or L16, 48 kHz stereo. A Listen button
  plays the same audio in the browser. It can also send an Icecast stream (MP3, AAC or Opus)
  with song titles, and apply basic audio processing to the stream or to everything.
- **Reports:** every play with date, time, title, artist, album, label, ISRC, composer and
  seconds aired. You can download a CSV, including a SoundExchange-style layout.

## Install (Portainer)

1. On the server, make the folders and put the music in place:
   - `/srv/onair/music`: one folder per category, e.g. `Power/`, `Recurrent/`, `Gold/`,
     `IDs/`, `Liners/`. The top folder a file is in becomes its category. Folders named
     like IDs, liners, sweepers, imaging, jingles or promos become *imaging* categories.
     Any format ffmpeg reads is fine. The container only reads this folder.
   - `/srv/onair/logs`: GSelector's export drop folder (SMB/rsync it here).
   - `/srv/onair/data`: the database, accounts and play history. Back this up.
2. **Stacks → Add stack → Repository**:
   - Repository: this repo.
   - Compose path: `docker-compose.onair.yml`.
   - Set environment variables only if the defaults don't suit (see the top of that file).
     `ONAIR_HTTP_PORT` defaults to 8090.
3. Deploy, then open the container's log. It prints a **setup code**. Open
   `http://<server>:8090/` and create the first admin account with it.
4. In **Settings → Livewire output**:
   - Set the channel number.
   - If the server has more than one network, set *This server's Livewire IP* to the
     address of the NIC on the Livewire VLAN.
   - Save. The stream starts at once; tune an Axia node or console to the channel.

The stack uses **host networking**, because Livewire multicast doesn't pass into a bridged
container. In host mode there is no port mapping: the web UI listens on `ONAIR_HTTP_PORT` on
the server itself.

## Livewire settings to check on site

These couldn't be tested against Axia hardware before shipping:

- **Packet time.** The default is 1 ms (AES67 / Livewire+ "AES67" streams). If your nodes
  expect classic Livewire *standard* streams, choose 5 ms. 0.25 ms is the low-latency
  "Livestream" rate. The receiving device must accept the packet time you choose.
- **Clock.**
  - *This server's clock* is fine for listening. Over hours, the server's crystal will
    drift against the Livewire plant clock, typically by tens of ppm, and a receiver locked
    to the plant may then slip a sample now and then.
  - For on-air use choose **Follow a Livewire channel** and give it any always-on Livewire
    source on the same network (a console program bus, say). onair measures that stream's
    sample rate and sends at exactly that rate.
  - The status line shows `clock locked ±N ppm` once it has a fix.
- **SAP announce.** This is optional. It lets AES67 devices that use SAP discovery see the
  stream by name.
- Channel *N* is multicast address `239.192.(N÷256).(N mod 256)`, port 5004. *Or address*
  overrides it.

## GSelector logs

Export a day's log from GSelector into the drop folder. The default file name pattern is
`*{YYYY}{MM}{DD}*`, which matches e.g. `WOAFR20261215.txt`. You can change it in
Settings → GSelector import.

- **Layouts read:**
  - CSV, tab- or pipe-delimited with a header row; column names like *Air Time / Song ID /
    Title / Artist / Length* are recognised.
  - Delimited without a header, with a column list you set.
  - Fixed-width columns, set as `name:start-end`.
  - XML.
- **Matching songs:** log lines are matched to library songs by the **Song ID** first, then
  by artist + title.
  - A file's ID comes from a tag (`gselector_id`, `cart`, `cut` …), or from a leading number
    in its file name: `30006 Ada Wilde - Silver Road.mp3`.
  - The regex for that is in Settings.
- **Stopsets:** lines like *STOPSET* / *BREAK* / *SPOTS* become **cues**. A cue can fire an
  HTTP POST or UDP message: Settings → Cue actions, e.g. to tell marketcast a break has
  started. Other non-music lines become notes.
- **Loading:**
  - New files are loaded automatically for today and the next two days, until a day starts
    playing.
  - You can also import by hand on the Log tab. That shows a preview first, including any
    songs that aren't in the library.
  - Songs that arrive in the music folder later are matched to waiting log lines on the next
    scan.

**Check with a real WOAFR export.** The importer was tested with made-up CSV, fixed-width
and XML files. Load a real one with *Import GSelector log…* and check the preview. If
columns come out wrong, set the layout in Settings → GSelector import.

## Scheduling from categories

The Scheduler tab is used for any day without a GSelector log.

- **Categories** carry artist and title separation in minutes. Title separation counts
  every version of a title ("Winter Wonderland" by anyone), and the same artist or title
  never plays back to back, even when a small category has to relax its rules.
- **Clocks** list an hour's slots, in order: a song from a category, a note, a cue, or a
  stop. Each slot can have an optional *mm:ss* soft or hard time.
- **The week grid** says which clock plays each hour. A clock named *Default* plays wherever
  the grid is empty.
- With no clocks at all, each hour plays an ID and then rotates through the music
  categories.

Tomorrow is scheduled from 8 pm each evening. The Log tab can also schedule any day by hand.

## Hour format (news hole and legal ID)

Settings > Hour format plays music only between two marks each hour, timed to land exactly.
For example, with a start mark of 06:00 and an end mark of 59:50:

- From :59:50 to :06:00 the output is silent, for network news and the legal ID. Anything
  still playing at :59:50 fades out over half a second. On Air shows **NEWS BREAK** with a
  countdown to the start mark, the time music resumes and the first song up, and the top
  bar reads "News break · music at 06:06:00".
- The hour's first song starts on :06:00 to the sample.
- Songs play slightly faster or slower (time scaling, same pitch, up to 4% by default) so the
  last one ends exactly on :59:50. The rate is worked out again as each song starts, so live
  edits, skips and Next are absorbed. The On Air page shows each song's rate (+1.2%).
- **A short hour is filled.** When an hour's songs come up short (songs missing from the
  library, skips, a log that's light), onair adds songs from the same category until the
  hour lands on the end mark with as little time scaling as possible. It picks songs that
  haven't aired today and aren't in the log later today, keeping title and artist
  separation, and picks the last one by length so the hour ends on time. Only if the
  category has no unplayed songs left does it use the one that aired longest ago, rather
  than leave dead air. Each fill is marked in the log and listed in the event list.
  Turn off *Fill a short hour with songs not played today* (Settings > Hour format) to add
  songs only when even the most time scaling can't make the hour fit.
- An hour that's too long even at the fastest scaling drops the song that fits best, and
  notes it in the event list.
- Days scheduled from categories fill each hour's window, choosing the last songs by length.
  An imported log should already put its hour starts at :06:00 (soft) with about 53:50 of
  music per hour.

## Hour mixdown (finished hour files)

`python -m onair.mixdown` renders a music log, or a rotation, to finished hour files, for other
automation systems to play. It does what the hour format does live: each file is the
music from :06:00 to :59:50, exactly 53:50 long, so it airs after the news hole and
ends on the legal ID.

```
python -m onair.mixdown --music "I:/WTIC/onair/music/Christmas" \
    --log "I:/WTIC/onair/logs/WTIC-20261216.csv" \
    --library-csv "I:/WTIC/onair/WTIC Christmas library.csv" \
    --out "I:/Christmas 24x7" --name "Christmas 24x7"
```

- **Follows the log**, hour by hour (`--hours 0-23`, in that order). Songs are found
  by the cart number at the front of the file name.
- **No repeats.** No title or artist plays twice in an hour, and no hour starts with the
  title or artist that ended the one before (the set is treated as a loop). Credits
  are split, so "Rod Stewart & Michael Buble" counts as a Michael Buble song. A song
  that breaks this, or isn't in the library, is replaced by one of the same type that
  has played least in the set.
- **Or build the hours from a rotation** instead of a log: `--rotation` names a CSV of
  Cart, Artist, Title, Category, Weight (weight = how often, relative to the others).
  Every slot takes the most overdue song, so a song of weight 6 comes round three
  times as often as one of weight 2, evenly spaced; titles (any version) and artists
  (any credit) are spaced the same way, kept at least `--spread` (0.7) of their even
  spacing apart and never twice in an hour, across the loop from the last hour back
  to the first as well. Several plans are tried (`--tries 12`) and the most even kept;
  the run prints how even it came out. `--music` can be given more than once, and only
  the rotation's songs are analysed, so a big library costs nothing extra.

  ```
  python -m onair.mixdown --music "I:/CORP/Dropbox/MNX" --music "I:/WTIC/onair/music/Christmas" \
      --rotation "I:/Christmas 24x7/Christmas 24x7 rotation.csv" \
      --out "I:/Christmas 24x7" --name "Christmas 24x7" --max-stretch 2
  ```
- **Timing.** Songs segue at onair's markers and the outgoing song fades away over
  `--fade` seconds (default 3); cold endings play out. If an hour is more than
  `--max-stretch` (2.5 %) off, songs are added or dropped; then every song is sped
  up or slowed down by the same small amount, at the same pitch, so the last song ends
  exactly on :59:50.
- **Level.** Each song is levelled (`--target-db`, about -14 LUFS for the hour) and a
  true-peak limiter holds the mix under `--ceiling-db` (-1.2 dBTP).
- **Output**: `<name> Hour 01.wav` … (16-bit stereo, 44.1 kHz), a cue sheet per hour
  and `<name> playlist.csv` with what changed and why. `--plan-only` writes just the
  cue sheets; `--render 3,7` re-renders only those hours. Song analysis is cached, so
  later runs start at once. Change the marks with `--start` / `--end`.

## Icecast stream

Settings > Icecast stream sends the program to an Icecast 2 server as a source client, at the
same time as Livewire. Enter the server name (no `http://`), port, mount point (for example
`/wtic`), source user (usually `source`) and source password, and pick a format:

| Format | Sent as | Song titles |
|---|---|---|
| MP3 | `audio/mpeg`, 44.1 kHz | yes |
| AAC | `audio/aac` (ADTS), 44.1 kHz | yes |
| Opus | `audio/ogg`, 48 kHz | no (Icecast takes Ogg titles only from the stream itself) |

- The password is never sent back to the browser. Settings shows it as `********`, and saving
  without changing it keeps the stored one.
- Song titles ("Artist - Title") are sent to Icecast's metadata URL as each song starts.
  Turn off *Send song titles* if the server or player shouldn't show them.
- If the server goes away or refuses the connection, onair keeps trying: after 2 s at first,
  then backing off to every 30 s. Playout and Livewire never wait for the stream. If the
  stream falls more than 5 s behind, the oldest audio is dropped and the rest goes out live.
- On Air shows *Stream live* and the listener count (read from Icecast's `status-json.xsl`),
  or what's wrong in plain words: wrong password (401), mount in use (403), nothing
  listening, host not found, or the server dropped the connection.
- The container only makes outbound connections for this; no ports need opening. With host
  networking (needed for Livewire) it uses the server's own route to the Icecast host.
- In the hour format the stream carries the news hole as silence, just like Livewire. If
  the stream needs network news in that hole, feed it from your stream encoder instead.

## Audio processing

Settings > Audio processing applies basic processing for streaming:

1. **Rumble filter:** a high-pass at 40 Hz by default (0 turns it off).
2. **Bass:** a low shelf at 120 Hz, −6 to +9 dB.
3. **AGC:** slowly rides the level towards the target (−18 dBFS by default), at most
   3 dB a second, within a range set by the preset. It holds through pauses and silence
   below −45 dBFS, so it doesn't pump up the news hole.
4. **Compressor:** evens out loud and soft passages within a song.
5. **Limiter:** a look-ahead peak limiter that never lets a sample over the ceiling
   (−1 dBFS by default, which leaves room for MP3 and AAC encoding).

The presets set how hard the AGC and compressor work: *Light* keeps more of the music's
dynamics, *Heavy* is loud and dense. *Process* chooses where it applies:

- **The Icecast stream only** (the default): Livewire and Listen stay clean, for when
  Livewire already feeds an air chain processor. Changing processing settings doesn't drop
  the stream.
- **Everything:** Livewire, Listen and the stream are all processed.

The processing adds 15 ms of delay where it's applied, and uses about 1–2% of one CPU core.
On Air shows its total gain; hover over it for the AGC, compressor, limiter and output
levels. It isn't a replacement for a broadcast air chain processor on the AM transmitter.

## Adding music

- **In the browser:** go to Library → **Upload…**.
  - Drop songs, or whole folders, onto the sheet, or use *Choose files…* / *Choose a folder…*.
  - Files go into the category you pick.
  - With *Dropped folders set the category* ticked, a dropped folder named `Power` goes into
    Power. A folder that only holds other folders (e.g. your whole `Music` folder) uses those
    folders' names instead.
  - Each song is analysed as it arrives, so it can be scheduled straight away.
  - A file that's already there is skipped unless *Replace* is ticked.
  - Uploading needs the editor role.
- **On the server:** copy files into the music folder over SFTP or a share. They are picked up
  within 10 minutes, or straight away with *Rescan folder*.
- **Permissions:** onair runs as the owner of the music folder, so files you copy in and
  files uploaded in the browser have the same owner.
  - If root owns the folder, onair takes it over and runs as uid 10001.
  - Set `ONAIR_UID` in the stack to choose the user yourself.

## Users

Users have the same roles as in marketcast:

| Role | Can |
|---|---|
| viewer | see everything and listen |
| operator | also run playout and edit the log |
| editor | also manage the library, logs, scheduler and settings |
| admin | also manage users |

From the server: `docker exec -it <container> python -m onair users list|add|passwd|role|remove`.

## HTTP API

Every route the UI uses is plain JSON under `/api/`. For scripts, set `API_TOKEN` and send
`Authorization: Bearer <token>`. Useful routes:

- `GET /api/status`: what's on the air, what's next, and output health, including the
  Icecast stream (`stream`) and the processing levels (`processing`).
- `POST /api/control` with `{"action":"next"|"play"|"stop"|"stop_after"|"mode", ...}`.
- `GET /api/plays?from=YYYY-MM-DD&to=YYYY-MM-DD&format=csv[&style=soundexchange]`.
- `GET /health`: 200 while playout and the output are running.

## Development

```
python -m pytest tests/test_onair.py
MUSIC_DIR=./music DATA_DIR=./data LOGS_DIR=./logs ONAIR_HTTP_PORT=8090 python -m onair
```

`tools/fake_livewire.py` sends a test Livewire stream, optionally with clock drift, for
trying the *Follow a Livewire channel* clock.
