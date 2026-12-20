# Family wine & spirits list

Snap a photo of a wine or spirits label, say whether you liked it, and never forget again.
The whole family shares one list, and everyone keeps their own ratings
("Mom: 9/10 · Loved it, Dad: 3/10 · Not for me").

It runs in a Docker container on any always-on machine at home (PC, NAS or
Raspberry Pi) and keeps everything in a real SQLite database. Phones save
everything locally first and sync with the server whenever they can reach it.

## Start it

```sh
cp .env.example .env        # optional: add an Anthropic API key for label reading
docker compose up -d --build
```

Then open `http://<server-ip>:8080` on your phone. The first time, pick your
name. Use the browser's **Add to Home Screen** to make it feel like an app.

To find the server's IP: `hostname -I` on Linux or a Pi, `ipconfig` on Windows,
or look at your router's list of devices.

## How it works

- **The phone saves first.** Every bottle and rating goes into the phone's own
  storage, so it works in the store with no signal.
- **It syncs when it can reach home:** when the app opens, when you switch
  back to it, when the network comes back, and every 30 seconds while it's open.
  The pill at the top shows "Backed up at home" or "N waiting for home Wi-Fi".
  Tap it to sync right away.
- **Everyone keeps their own ratings.** Each person picks their name once per
  phone. Names are matched ignoring case and extra spaces, so "mom" and "Mom"
  are the same person.
- **If two phones change the same thing**, the most recent change wins.
- **Scores from 1 to 10.** Each person scores a bottle from 1 to 10. Scores are
  grouped for the filters: 1-4 is "Not for me", 5-7 is "It's fine" and 8-10 is
  "Loved it". Ratings made before scores became 3, 6 or 9.
- **Label reading is optional.** With `ANTHROPIC_API_KEY` in `.env`, the server
  sends the label photo to Claude and fills in name, winery, year, type and
  grape, and crops the photo to just the label so every bottle looks alike in the
  list. Without a key you type them in. Label reading needs the server, so in
  the store it only works if you've set up remote access (below).
- **Prices.** Each bottle has a price. With the same API key, tapping
  **Find price** (or snapping a label) has Claude search the web: Total Wine
  first, and if it isn't sold there, another well-known US store. The card shows
  the price and where it came from, with a link. Total Wine prices differ a bit
  by state and store, so treat it as a ballpark. You can always type in what you
  paid instead; it's saved as "Josh paid".
- **Wine and spirits.** Every bottle is a wine or a spirit. Spirits have a
  distillery, a spirit type (Bourbon, Rye, Scotch, Tequila, Mezcal, Gin, Vodka,
  Rum, Cognac...), an age statement and ABV (type `45` or `90 proof`; the card
  shows both). Label reading works out which one it is, and price lookup matches
  the exact expression (age, proof, finish). The **All / Wine / Spirits** tabs
  at the top pick what the list shows. Bottles added before spirits are wines.
- **Filter and sort.** Narrow the list by type (red, white...) and price range,
  and sort by newest, top family scores, cheapest, priciest, name or year. The
  search box also matches who added a bottle.

## Your data

Everything lives in `./data` next to `docker-compose.yml`:

| Path | What |
| --- | --- |
| `data/wine.db` | The database (`wines` and `ratings` tables; spirits are rows in `wines` with `category` = `spirit`) |
| `data/photos/` | Label photos |
| `data/backups/wine-YYYY-MM-DD.db` | A copy taken every day; the last 14 are kept |

**Download as CSV:** the link at the bottom of the app, or
`http://<server-ip>:8080/api/export.csv`.

**Restore a backup:**

```sh
docker compose stop
cp data/backups/wine-2026-12-01.db data/wine.db
rm -f data/wine.db-wal data/wine.db-shm
docker compose start
```

Phones that already synced keep their copy and will send any newer changes back.

## Limits

- **It can't sync the moment the phone joins Wi-Fi.** Phones don't let web apps
  run in the background, so syncing happens the next time someone opens the
  app at home. Nothing is lost before then; it's all saved on the phone.
- **Phones need HTTPS to open the app away from home.** Over plain `http://`
  the browser won't keep an offline copy of the app itself, so it only opens
  while you're on home Wi-Fi. Your saved data is still there next time it
  opens. Two fixes:

### Option 1: Tailscale (easiest, and syncs from anywhere)

1. Install Tailscale on the server and sign in.
2. Run `tailscale serve --bg 8080`. It prints an address like
   `https://wine-server.your-tailnet.ts.net`.
3. Install the Tailscale app on each phone, sign in to the same account (or
   share the machine with family members), and open that address.

Now the app opens offline, and phones sync and read labels from anywhere.

### Option 2: Caddy (home network only)

Put [Caddy](https://caddyserver.com) in front with `tls internal`, then install
Caddy's root certificate on each phone. This gives HTTPS at home but not away
from home, and installing certificates on phones is fiddly, so Tailscale is the
better choice for most families.

## Updating

```sh
git pull
docker compose up -d --build
```

## Settings (`.env`)

| Name | Default | What |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | (empty) | Turns on label reading and price lookup |
| `LABEL_MODEL` | `claude-opus-5-5` | Claude model used to read labels |
| `PRICE_MODEL` | same as `LABEL_MODEL` | Claude model used to look up prices (with web search) |
| `WINE_PORT` | `8080` | Port on this machine the app is served on |
| `TZ` | `America/New_York` | Names daily backups by your local date |
| `BACKUP_KEEP` | `14` | How many daily backups to keep |

## Development

```sh
pip install -r requirements.txt
python server/app.py                       # serves on :8080, data in ./data
python -m unittest discover -s tests -v    # server tests
python tests/e2e/phone_test.py             # browser test, see the file's header
```

The server is plain Python (standard library plus the `anthropic` SDK). The app
is plain HTML, CSS and JavaScript in `static/`, with no build step.

API: `POST /api/sync` (send changes, get everything newer than `since`),
`POST /api/label` (read a label photo), `GET /api/config`, `GET /api/health`,
`GET /api/export.csv`.
