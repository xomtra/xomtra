# News from xomtra

xomtra shows short news on the **Overview** of its admin GUI (card **News**): security
notices, new versions and important changes. This page says what the installation
sends for it, what is kept on the other side and how to turn it off. The security
details are in [security.md §13](../security.md#13-signed-news-adr-075); the decision
is ADR 075.

## What you see

- The card **News** on the Overview (role `xomtra.Admin`) shows the exact request the
  installation sends, the time and result of the last attempt, until when the last
  verified file is valid, and the news that apply to your version and edition.
- When a newer stable version exists, the card says so (the add-on is updated by Home
  Assistant as usual; Docker as in [releasing.md](../releasing.md)).
- HTML and images of a news file are never rendered. Only links to `xomtra.com`,
  `github.com/xomtra` and `www.home-assistant.io` become links.
- Nothing is written to Home Assistant (no notification) and nothing goes to the AI
  assistant: news are only in the admin GUI.

## What is sent

Once a day, at a random time drawn anew every day (the first time 1 to 24 hours after
the first start), the admin GUI downloads two files:

```
GET /v1/feed.json HTTP/1.1
Host: news.xomtra.com
User-Agent: xomtra/<version> (<edition>)
X-Xomtra-Count: 1          (one request a day, only when an administrator turned the count on)

GET /v1/feed.json.minisig HTTP/1.1
```

- Only the version and the edition (`addon` or `compose`). No installation ID, no
  cookie, no data from Home Assistant (entities, names, location, language, time zone).
- After an error it tries again (15 min, 1 h, 4 h), so at most 4 attempts a day, each
  fetching the file and its signature. **Check now** on the card brings the next
  attempt forward within the same limit. The count mark is sent until the server has
  answered once that day, never again the same day.
- The file is used only when its signature by a key pinned in xomtra verifies; an
  older or expired file is refused. Without internet nothing breaks: the card shows
  that news are not available, everything else works as before.

## The anonymous daily count

The count is **off unless an administrator turns it on** (opt-in, ADR 134): tick
**Anonymous daily count** on the card News and **Save**. A new installation does not
send it, and the upgrade to the release with this change turned it off in every
installation, also where the card showed it ticked before (it was ticked by default, so
it was no choice). With the count on, one request a day carries `X-Xomtra-Count: 1`. The server
`news.xomtra.com` (a Cloudflare Worker, source in
[xomtra/news](https://github.com/xomtra/news)) then records one data point: the
version (or `other` for a version it does not know) and the edition, nothing else.

- **Not recorded:** the IP address, the country or network, other headers, the time of
  day beyond the date. The Worker has no logs.
- **Kept:** the data points for up to 3 months in Cloudflare Workers Analytics Engine;
  once a day they are summed into a table *day, version, edition, count*, which is kept.
- **What it is for:** how many installations are active per version and edition each
  day, as a trend for the beta. It is an approximate number (switched-off and offline
  installations are missing), not a list of installations.
- Cloudflare sees the IP address of every request in order to deliver it, as with any
  website; the Worker uses it only in memory for a rate limit (above the limit the file
  is still served, only not counted).

## Turning it on and off

| What | Add-on option | Docker `.env` | Admin GUI (card News) |
| --- | --- | --- | --- |
| The whole channel: nothing is downloaded or sent | `news: false` | `XOMTRA_NEWS=false` | untick **News**, **Save** |
| The count: off by default, on only by the administrator | `news_count: false` forbids it | `XOMTRA_NEWS_COUNT=false` forbids it | tick or untick **Anonymous daily count**, **Save** |

The news are on by default; the count is off by default and only the card turns it on.
`false` in the add-on options or in `.env` wins: the admin GUI cannot turn the channel
or the count on again and shows that it is off in the configuration. `true` (the
add-on's default option, or a missing value in `.env`) only allows the count, it never
turns it on. Every change on the card is in the audit log
(`admin:news_setting`), and so is every attempt (`admin:news_attempt`,
`admin:news_check`). After changing `.env`, run `docker compose up -d`; after changing an
add-on option, restart the add-on.
