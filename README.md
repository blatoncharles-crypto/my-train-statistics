# my-train-statistics

Logs the delays of my daily train commute using the [iRail API](https://docs.irail.be/), and shows them on a dashboard.

## Files

- `config/route.json` – the route: home and work station (iRail ID + display name), the usual train per direction (`out` = home → work, `back` = work → home), the travel days and `location_since` (from that date on, check-ins decide which train I took, and a travel day without any check-in counts as not travelled). Change trains or stations here.
- `data/trips.csv` – one row per trip:

  | column | meaning |
  |---|---|
  | `date` | travel day (YYYY-MM-DD) |
  | `direction` | `out` or `back` |
  | `train` | the train actually taken, e.g. `IC 506` |
  | `from_station`, `to_station` | iRail station IDs (names are in the config) |
  | `scheduled_departure`, `scheduled_arrival` | timetable of the train taken, HH:MM Belgian time |
  | `planned_arrival` | scheduled arrival at `to_station` of the train I planned to take: the usual train, or for `other` with reason `choice` the chosen train itself |
  | `actual_arrival` | actual arrival at `to_station` of the train taken |
  | `train_delay_min` | delay of the train taken, at `to_station` |
  | `journey_delay_min` | `actual_arrival` − `planned_arrival` in whole minutes: the NMBS journey delay, used for compensation (negative = earlier train; counted as 0) |
  | `status` | `planned` (usual train), `skipped` (didn't travel; both delays empty) or `other` (took another train) |
  | `reason` | for `other` only: `choice` (I chose another train; the journey delay is that train's own delay) or `disruption` (the usual train was late or cancelled; measured against the usual train). Empty otherwise |
  | `source` | `auto` (the usual train, filled by the script), `location` (from the check-ins) or `manual` (a dashboard correction or a hand edit). Priority: manual > location > auto |
  | `cancelled` | `true` / `false`: was the usual train cancelled (departure at `from_station`, arrival at `to_station`, or the whole train)? If so and there's no correction, `journey_delay_min` stays empty until you say which train you took |
  | `certainty` | for `source=location`: `located` (📍 the train is clear, or the choice doesn't matter) or `uncertain` (? the choice changes the reason or the 30-minute line) |
  | `candidates` | for `uncertain`: up to 3 trains as `train/departure/kind/journey delay`, separated by a vertical bar (kind = `planned`, `choice` or `disruption`) |

- `data/corrections.csv` – corrections made on the dashboard: `date, direction, status, train, reason, created_at` (`reason` = `choice` or `disruption` for `other`; a missing reason counts as `choice`). Append-only; the latest row per date + direction wins (choosing "As planned" again undoes a correction). The dashboard only ever writes to this file, never to `trips.csv`.
- `data/connections.json` – timetable for the dashboard's *Other train* picker, with an `updated` timestamp (shown at the bottom of the dashboard, orange when older than 2 days): per travel day (last 14 days up to and including today + 2, and at least the next 2 travel days, so tomorrow is always there before its evening run; a date iRail fails on keeps the data it had) and direction, the direct trains from 1 h before to 2 h after the usual departure, as `[train, departure, arrival]`. Written by the evening run (past days are kept, today and the next travel day are refreshed, older days dropped), so the browser never calls iRail itself. If a date is missing anyway, the picker uses the most recent date on the same weekday and says so ("based on the timetable of …"); only without any usable date does it fall back to typing the train number: iRail answers about 1 in 7 requests with a 504, and the picker needed 6–8 in a row.
- `data/checkins.csv` – `timestamp,station,source`: one row per arrival at a station, written by the check-in workflow (`source=shortcut`). Only a station and a time, never coordinates. Not published on GitHub Pages (`_config.yml`).
- `.github/workflows/checkin.yml` – receives a check-in from the iPhone (`repository_dispatch`, type `checkin`), checks the station against `config/route.json` (an unknown station fails the run and writes nothing; a missing or invalid time becomes the time the event was received) and commits the row. Shares a concurrency group with the evening run, so the two never push at the same time.
- `track_commute.py` – creates the day's expected trips from the config and fills in the delay via the iRail vehicle endpoint. Python standard library only. On every run it also applies the latest correction per trip (last 14 days up to tomorrow) to `trips.csv`: `skipped` → status skipped with both delays empty, `other` → that train with its own delay; the journey delay is that train's own delay for reason `choice`, or measured against the usual train for `disruption`, `planned` → back to the usual train. Re-running never changes the result or adds duplicates. The arrival times are kept when a trip is marked skipped, so undoing it brings the delays back.
- `.github/workflows/track-commute.yml` – runs the script every weekday evening (19:30 UTC), commits `data/trips.csv` and `data/connections.json`, and opens or closes the *Confirm train* issues. Can also be started by hand from the Actions tab.
- `index.html` + `manifest.json` – the dashboard (plain HTML + JavaScript), installable on a phone's home screen. Only trips with status `planned` or `other` count. The compensation counter, the monthly/yearly totals and the worst trip use `journey_delay_min`; "average delay per train" uses `train_delay_min` of the usual trains on days they were taken.

iRail only keeps real-time data for the current day, so mark an "other train" on the day itself to get its delay; "didn't travel" can be marked any time.

To log a specific day: `python3 track_commute.py --date 2026-11-20`. iRail only keeps real-time data for the current day, so this only works for today (or a day iRail still has data for); a trip without real-time data is skipped, never logged as 0 minutes.

## Dashboard

Served with GitHub Pages from `main` / root, so it updates every time the workflow commits new data. To view it locally: `python3 -m http.server` and open http://localhost:8000.

## Correcting trips

On the dashboard, the gear icon opens the settings. Once a GitHub token is saved there, you can tap any trip from the last 14 days, today or tomorrow and mark it *As planned*, *Didn't travel* or *Other train*. Without a token the page is read-only, and visitors never see the correction buttons.

The token is kept only in that browser's local storage. It is never committed or sent anywhere except to the GitHub API. Note that on an iPhone the home-screen app and Safari have separate storage, so enter the token in the app you actually use.

### Creating the token

1. On GitHub: profile picture → **Settings** → **Developer settings** → **Personal access tokens** → **Fine-grained tokens** → **Generate new token** (direct link: https://github.com/settings/personal-access-tokens/new).
2. **Token name**: e.g. `commute dashboard`. **Expiration**: your choice (e.g. 1 year); when it expires the dashboard tells you and you paste a new one.
3. **Resource owner**: your own account. **Repository access**: **Only select repositories** → `my-train-statistics`.
4. **Permissions** → **Repository permissions** → **Contents**: **Read and write**. Leave everything else on *No access* (GitHub adds *Metadata: Read-only* by itself; that's required and fine).
5. **Generate token** and copy it (it starts with `github_pat_`). Paste it under the gear icon → **Save**. To revoke it later, delete it on the same GitHub page and tap **Remove token** on the dashboard.

## Location check-ins (iPhone Shortcuts)

From `location_since` on, the evening run uses the check-ins of that day:

- **Pairing**: in time order, a check-in at the departure station followed by one at the destination is one trip (`out` or `back`). A second check-in at the same station within 10 minutes is ignored.
- **Train**: actual departure ≥ check-in − 2 min and actual arrival ≤ check-out + 5 min. If several trains fit, the most likely one is the one arriving last before the check-out. Without a check-out, it's the first train after the check-in.
- **Reason**: the usual train → planned. Checked in after the usual train's scheduled departure → own choice. Checked in before it and the usual train was cancelled or left later than the train I took → due to delay. Otherwise → own choice.
- **Not sure**: several trains fit, or there's no check-out. If the choice changes the reason or the 30-minute line, the trip gets **?** with up to 3 candidates (tap one in the dashboard to save it as a correction) and the evening run opens a GitHub issue *Confirm train: &lt;date&gt; &lt;direction&gt;* (closed automatically once answered). Otherwise the most likely train is used and marked **📍**.
- **No check-in at all** on a travel day → both trips *Didn't travel* (📍). If the phone just missed it, tap the trip → *As planned*: the delay comes back.
- A correction always wins. Days before `location_since` are never changed.

### Token

Fine-grained token, **only this repository**, permission **Contents: Read and write** (Metadata: Read-only is added automatically). The same token as the dashboard works. Create it at https://github.com/settings/personal-access-tokens/new (see *Creating the token* above).

### Shortcut 1: "Check-in Brussel-Noord"

1. **Shortcuts** app (Dutch: *Opdrachten*) → **+** → name it **Check-in Brussel-Noord**.
2. Add **Format Date** (*Formatteer datum*). It formats the current date by default (*Current Date* / *Huidige datum*), so no separate date action is needed. Set *Date Format* **ISO 8601** and *Include ISO 8601 Time* **on**. (Gives e.g. `2026-11-30T07:58:12+01:00`.)
3. Add **Get Contents of URL** (*Haal inhoud van URL op*) and set:
   - URL: `https://api.github.com/repos/blatoncharles-crypto/my-train-statistics/dispatches`
   - Method (*Methode*): **POST**
   - Headers (*Kopteksten*): **only one**:
     - `Authorization`: `Bearer <TOKEN>` (the word `Bearer`, one space, then the token, with nothing after it)
   - Request Body (*Vraag om hoofdtekst*): **JSON**, with:
     - `event_type` (Text): `checkin`, **all lowercase** (the keyboard likes to capitalize it, and `Checkin` is silently ignored)
     - `client_payload` (Dictionary / *Woordenboek*):
       - `station` (Text): `BE.NMBS.008812005`
       - `time` (Text): the *Formatted Date* (*Geformatteerde datum*) variable from step 2

   Don't add `Accept` or `X-GitHub-Api-Version` headers: GitHub doesn't need them, and an invisible typo in a header makes the iPhone abort the request with *"The network connection was lost"* (*"De netwerkverbinding is verbroken"*).

   The body that gets sent:
   ```json
   {"event_type": "checkin", "client_payload": {"station": "BE.NMBS.008812005", "time": "2026-11-30T07:58:12+01:00"}}
   ```

### Shortcut 2: "Check-in Leuven"

The same, with `station` = `BE.NMBS.008833001`:
```json
{"event_type": "checkin", "client_payload": {"station": "BE.NMBS.008833001", "time": "2026-11-30T08:24:40+01:00"}}
```
(Tip: build Shortcut 1, then long-press it → **Duplicate** (*Dupliceer*), rename it and change only `station`.)

### The two automations

1. **Shortcuts** → **Automation** → **+** → **Arrive**.
2. **Location**: search for *Brussel-Noord* (or *Bruxelles-Nord*), drop the pin on the station and make the radius **as small as it goes** (the station building/platforms). Leave *Any Time*.
3. **Run Immediately** (not *Run After Confirmation*), and turn **Notify When Run** **off**.
4. **Next** → choose the shortcut **Check-in Brussel-Noord** → **Done**.
5. Repeat for **Arrive** at **Leuven** station → **Check-in Leuven**.

iOS asks once for location permission for Shortcuts: allow **While Using the App** or **Always** with *Precise Location* on. Only the station ID and the time are sent, never coordinates.

### Testing by hand

```bash
curl -i -X POST \
  -H "Authorization: Bearer <TOKEN>" \
  https://api.github.com/repos/blatoncharles-crypto/my-train-statistics/dispatches \
  -d '{"event_type":"checkin","client_payload":{"station":"BE.NMBS.008812005","time":"'"$(date +%Y-%m-%dT%H:%M:%S%z | sed 's/\(..\)$/:\1/')"'"}}'
```

GitHub answers `HTTP/2 204` (no content). In the **Actions** tab a *Check-in* run appears within a minute and adds a row to `data/checkins.csv`. A test check-in made on a travel day counts for that evening's run, so delete the row (or test on a weekend) if it wasn't a real arrival. An unknown station makes the run fail with *Unknown station … Nothing written.*
