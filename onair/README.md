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
  plays the same audio in the browser.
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
  still playing at :59:50 fades out over half a second.
- The hour's first song starts on :06:00 to the sample.
- Songs play slightly faster or slower (time scaling, same pitch, up to 4% by default) so the
  last one ends exactly on :59:50. The rate is worked out again as each song starts, so live
  edits, skips and Next are absorbed. The On Air page shows each song's rate (+1.2%).
- If an hour can't be made to fit within that, onair adds a song that fits from the same
  category, or drops one, and notes it in the event list.
- Days scheduled from categories fill each hour's window, choosing the last songs by length.
  An imported log should already put its hour starts at :06:00 (soft) with about 53:50 of
  music per hour.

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

- `GET /api/status`: what's on the air, what's next, and output health.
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
