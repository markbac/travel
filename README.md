# Travel

Journey times with live traffic, and live buses, for the displays on the home network. This service owns the keys, places and
routes, does the fetching and the sums, and offers JSON. LumaBoard and ESP devices only show it.

- Settings: on its own page, saved in `data/settings.json`. Keys are kept on the server and never sent to a browser.
- Only home network addresses can use it, because the replies hold the home position and use up the keys' free allowance.
  All the private ranges count, so it works on any home network. To narrow that, set `HOME_NETWORKS` in `.env` (space
  separated, like `192.168.1.0/24`). Behind a proxy, `X-Forwarded-For` is checked too.

## Run it

On any Linux machine with Docker, on any network:

    git clone https://github.com/markbac/travel.git && cd travel
    mkdir -p data
    docker compose up -d --build

Then open `http://<that machine>:8105/`. Add your keys, home, places and routes there. No other
settings are needed; `PORT`, `TZ`, `PUID` and `PGID` can go in `.env`.

| Route | What it gives |
|---|---|
| `GET /api/next` | Small reply for ESP devices, worked out already (below) |
| `GET /api/traffic` | Journeys, incidents and route lines. `?direction=to` or `home`, `?refresh=1` |
| `GET /api/traffic/tile/<base, flow or incidents>/<z>/<x>/<y>.png` | Map pictures |
| `GET /api/bus` | Every route's buses. `?any=1` ignores the times of day, `?route=0` gives one route, `?try=25&operator=ABCD` tries any |
| `GET /api/bus/shape?route=0` | A route's path and stops |
| `GET /api/settings`, `POST /api/settings` | The settings, with keys shown as `__saved__`. Send that back to keep a key |
| `GET /api/health` | `{"ok": true}` |

`/api/next`:

```json
{"v":1,"home":false,"journeys":[{"nm":"Work","min":34,"late":7,"st":"slow"}],
 "buses":[{"ln":"25","to":"Btown","km":2.2,"due":"09:54","late":3}]}
```

`home` is true when the journeys are towards home. `st` is `clear`, `slow` or `heavy`. `late` is minutes over the usual time, or
minutes behind the timetable. `due` and `late` are null when a bus has no timetable. Only buses still coming your way are listed.
Ask once a minute at most: journeys change every 5 minutes, buses every 25 seconds.

## Why it is one service

Traffic and buses answer the same question (when do I need to leave?), share the home position and settings page, and are small.
Neither keeps a history. LumaBoard still decides what to show and when.

## Work on it

Python standard library only. Tests: `python tests/test_travel.py`. To update a machine over SSH, from Git Bash:

    git archive HEAD | ssh user@docker-host 'tar xf - -C travel && cd travel && docker compose up -d --build'

Sources: TomTom (journeys, incidents, map), the Department for Transport's Bus Open Data Service (bus positions) and
bustimes.org (timetables and route lines).
