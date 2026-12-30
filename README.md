# ![SeasonWatch](static/banner.png)

SeasonWatch is a private German-language TV library for one household. It checks each season against regional subscription data from TMDB and JustWatch and can notify you through ntfy. It requires no Netflix credentials. It does not play video.

## Install

Use a Linux home server with Git, Docker Engine and Docker Compose v2.24 or newer. The image uses the multi-architecture Python 3.12 slim base. AMD64 was tested. ARM64 has not been verified. Use a single instance and a local disk for SQLite.

```sh
git clone https://github.com/Buggenbrood/SeasonWatch.git
cd SeasonWatch
cp .env.example .env
chmod 600 .env
mkdir -p data backups logs
sudo chown 1000:1000 data backups logs
chmod 700 data backups logs
docker compose up -d --build
docker compose ps
curl http://localhost:8080/health
```

The example assumes host UID and GID 1000. For a different account set PUID and PGID in .env to its numeric IDs and adjust directory ownership accordingly. With rootless Docker, use the corresponding mapped host IDs. Compose mounts the three directories and restarts the service unless stopped. Alembic upgrades the schema at startup.

Open http://SERVER-IP:8080 on a trusted LAN. The first visitor creates the administrator, so keep the port firewalled until setup is complete. Choose a unique password of at least 12 characters. Passwords use salted scrypt. Only one admin session is active at a time. Signing in again invalidates the previous session. The cookie is signed, HTTP-only, SameSite Strict and expires after 24 hours of inactivity. Forms include a CSRF token.

No API credentials are required to start. By default a secret is generated in data/secret. Alternatively set APP_SECRET_KEY before first launch to a long random value generated with `openssl rand -hex 32`. Keep the same key across updates. It protects sessions and encrypts the ntfy access token stored through the web UI. Keep .env private and back up the key separately. The database and exports contain personal viewing history in plain text.

## TMDB and data sources

1. Create a [TMDB account and API application](https://www.themoviedb.org/settings/api). Copy the **API Read Access Token** for Bearer authentication into TMDB_API_TOKEN in .env.
2. Run `docker compose up -d --force-recreate`. Environment changes need a new container. Saved UI settings override corresponding environment defaults.
3. In **Einstellungen**, save the region and comma-separated English TV provider names, then select **TMDB-Verbindung testen**. The test displays IDs returned by the official catalog. The defaults are DE, Netflix and Netflix Standard with Ads. If a name disappears or changes, verify the current spelling in the provider catalog. Unresolved names suspend availability decisions for safety.
4. Use **Meine Serien** to search and add a show. Open a card to manage its status, rating, notes, favorites, archive and tracking. Archiving hides the show from the dashboard. Uncheck **Beobachten** to disable scheduled checks. An ended production can still be tracked. Specials are off by default.

TMDB_LANGUAGE defaults to de-DE with English fallback. The web UI stays German. Show and season metadata are saved locally. Posters and backdrops load in the browser from image.tmdb.org, which receives the viewer's IP address. Search terms and series IDs are sent to TMDB. No analytics are installed.

## Watchlist and automatic viewing order

Open **Merkliste** to see saved shows. Adding a TV show through TMDB search saves it to this list. For an existing library entry choose **Auf die Merkliste** on its detail page. On upgrade, SeasonWatch brings over existing entries with the personal status **Merkliste**, ordered by their library IDs. Adding the same show twice keeps its position.

**Serienplan** combines two queues, with each show displayed once.

1. New subscription seasons of shows you have already started come first. The first detected season gets the first slot. Subsequent arrivals go behind earlier ones, even if they have an earlier international air date. Within a scheduled check shows are processed by ascending library ID. The queue order persists across restarts.
2. Saved shows follow in the order you added them. You can save a title before it is listed. Its row then indicates that availability is unconfirmed or it is not currently listed.

Priority applies to all tracked shows with an imported playback or at least one confirmed episode, including shows outside the watchlist. Paused, dropped and archived shows are excluded. The initial scan, an announcement and a previously listed season returning to the catalog do not create a new priority entry. Priority works with notifications disabled. Temporary errors keep the last confirmed state for ordering and display an availability warning.

The dashboard shows the first planned title. Open **Serienplan** to confirm the suggested episode as watched. Once you finish all released episodes of listed seasons the show leaves the plan and stays saved if it was on the watchlist. Tracking can bring it back when a new season arrives. TMDB does not confirm individual Netflix episodes. Suggestions skip known future air dates, but may still differ from the actual catalog. Check the provider before watching.

Removing a title from **Merkliste** preserves its library entry and viewing history. A tracked new season may still have priority. Removing it from **Serienplan** dismisses current priority and removes any watchlist entry. Disable tracking to prevent future automatic priority.

### How a notification is decided

- The [TV provider catalog](https://developer.themoviedb.org/reference/watch-provider-tv-list) resolves provider names per region. The [season endpoint](https://developer.themoviedb.org/reference/tv-season-watch-providers) is queried separately for each included season.
- Only IDs in the selected region's explicit flatrate array count. A valid list with no match means unlisted. Missing region, absent flatrate, broken response or timeout means unknown. This conservative policy may miss a launch if the provider never supplies a negative observation. Purchases, rentals, other countries and international dates cannot trigger a streaming alert.
- The first scan establishes a baseline. Open **Neu verfügbar** to see existing unwatched offers. Later, a confirmed negative followed by a positive triggers an event for an unfinished season. A genuinely new season first discovered after a successful baseline can trigger immediately. An unknown observation preserves the last confirmed state. A return after removal is a separate event. Changing region or provider resets the baseline.
- Availability history stores observation time separately from air dates. Listings can be delayed, incomplete or incorrect. A listed season may contain only one available episode. The app cannot verify episode-level Netflix access. International air dates are not German Netflix dates. Unknown air dates are grouped with upcoming seasons.
- A season counts as watched when the number of confirmed episodes reaches the current TMDB episode count. Bulk actions affect all known episode records, including future ones. Playback estimates use 45 minutes for missing runtimes. Personal status and production status are independent.

This product uses the TMDB API but is not endorsed or certified by TMDB. Streaming availability data provided by [JustWatch](https://www.justwatch.com/). Follow the TMDB watch links for offers and attribution. The [TMDB logo](https://files.readme.io/29c6fee-blue_short.svg) belongs to its owner. Review [TMDB terms](https://www.themoviedb.org/api-terms-of-use) before use or redistribution.

## Netflix CSV

In a desktop browser open Netflix Account, select the profile, open Viewing activity and choose Download all at the bottom. Keep the original NetflixViewingHistory.csv in UTF-8. In **Netflix-Import** select it and create a preview. The server processes the upload as data, never executes it and keeps only one pending preview in memory. A restart or another preview discards it.

The parser accepts Titel/Datum or Title/Date, BOM, commas, semicolons, tabs and pipes. German dotted dates, ISO and US slash dates are supported. Ambiguous slash dates are month-first. Series titles can contain colons. Staffel and Season followed by a number and a colon identify episodes. Numeric Folge/Episode labels and exact German or English episode names are matched. Other rows are checked for exact movie titles or shown as unknown. Netflix naming variations, miniseries and localized chapter names can require manual work. Only recognized season patterns are importable.

Review each series match, choose a candidate or skip it, then confirm. Mappings persist for later uploads. The preview shows the series match and the raw episode text. Episode resolution occurs on import. Unmatched episodes remain in the show's playback history. Repeated title/date pairs are skipped. Multiple plays on the same day collapse into one. Imported plays never confirm completion. Expand **Episoden** to confirm progress. A manually edited last-played date takes precedence. Large imports perform sequential API calls and can take several minutes. Split very large files with headers or increase the proxy timeout. Keep uploads below 11 MiB.

## Scheduler and ntfy

APScheduler runs in the single application process with no open browser required. It checks the persisted schedule every minute. Defaults are CHECK_TIME=06:00, CHECK_DAYS=1 and TZ=Europe/Berlin. Use a valid IANA timezone. Run **Alle prüfen** or **Jetzt prüfen** for an immediate check. The dashboard shows progress and the next run. Do not start multiple workers. Imports and checks share a lock. Search and catalog data are cached for 15 minutes. Scheduled metadata and availability checks fetch fresh data. Temporary errors use bounded retries and respect short Retry-After delays. Delays over 60 seconds defer the request to a later check.

1. Install the ntfy client and subscribe to a topic on https://ntfy.sh or your own [ntfy server](https://docs.ntfy.sh/install/). Prefer a private topic with access controls. Public topics can expose viewing habits.
2. Set NTFY_SERVER to the base URL without a topic, NTFY_TOPIC to the topic, NTFY_TOKEN to an optional publish token and NTFY_ENABLED=true. Alternatively save these values in **Einstellungen**. Use HTTPS. Choose priority 1–5. Re-enter the token when changing servers.
3. Save, then send a test. Only newly available seasons are selected by default. Announcement, date, ended, canceled, return and check-error events can be selected separately.
4. **Benachrichtigungen** records delivery state. Failed sends retry each minute up to five total automatic attempts. Use the retry button for more. A server accepting a request before a connection failure can still result in a duplicate. The transport is isolated in core.publish for future integrations.

## Backups, recovery and updates

Daily SQLite backups use the online backup API at 03:15 in the configured startup timezone. Restart after changing the timezone to reschedule backups. BACKUP_DAYS defaults to 14. Old .db files in backups are pruned on backup. Copy backups off the server regularly. Keep unrelated files elsewhere.

- In **Einstellungen**, use **Sichern** for a snapshot or **DB herunterladen** for a database download. CSV exports the library summary. JSON includes personal series data, progress, history, mappings and events, excluding credentials.
- To restore a trusted same-version snapshot, place it under backups with a .db extension readable by the service, reload settings and select it. This replaces library data and settings, retaining the current login, logs and scheduler. A new backup is taken first. The same key is required for encrypted tokens. JSON restore replaces personal data and clears current provider observations. Restored notifications are not replayed.
- For complete disaster recovery stop Compose, move the old data directory aside including WAL files, create a writable data directory and copy the snapshot to data/watch.db. Restore .env and the original secret. Start Compose. This also restores users and session state. Sign in again.
- Before updating take a backup, then run `git pull --ff-only` and `docker compose up -d --build`. Check `docker compose logs --tail 100`. If rollback is needed, use the matching code and database snapshot together.

## HTTPS and troubleshooting

For Caddy on the same host, bind the port to loopback in Compose and use a site block such as:

```
watch.example.org {
    reverse_proxy 127.0.0.1:8080
}
```

Set COOKIE_SECURE=true for HTTPS. With Traefik or Nginx Proxy Manager forward the site root to port 8080, preserve Host, use TLS and allow uploads up to 12 MiB. Keep direct access private. Avoid subpath rewriting. Do not use wildcard trusted proxy headers.

- **No search results** — check the read token, DNS, remote TLS trust and the connection test. Review **Systemprotokoll** and logs/system.log. Logs omit request bodies and credentials.
- **No notifications** — check tracking, confirmed progress, region, provider spelling, event selection, previous observations and ntfy permissions. Test sends work even when automatic sending is off.
- **Permission denied** — check numeric ownership of all bind mounts. SQLite needs write access to its directory.
- **Lost secret** — restore the original secret before starting. Changing it invalidates encrypted credentials.
- **Busy** — wait for the import or scheduled check to finish. Retry the action.

## Development

Python 3.12, one Uvicorn worker, SQLAlchemy Core, Alembic, Jinja2, local CSS and JavaScript. From the project root:

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest -q
uvicorn app:app --port 8080 --no-access-log
```

Tests use a temporary SQLite directory and mocked external responses. The initial migration is in migrations/versions. Add a new revision for schema changes. The current release supports a single household account. Per-user library ownership is represented in the schema, but enabling multiple accounts also requires authorization changes and migration of mappings and settings.
