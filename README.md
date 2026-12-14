# Berlin apartment alert bot

A small Telegram notifier that checks configured public rental listings, filters
them, and remembers already reported ads. It is designed for GitHub Actions on a
five-minute schedule. Scheduled runs are best-effort, not a real-time guarantee.

## Current search profile

- Warm rent: at most €800
- Living area: at least 30 m²
- No room-count or move-in-date limit
- Include the requested Berlin districts and all their subdistricts, plus
  Prenzlauer Berg (the only requested part of Pankow)
- Exclude listings that require a WBS
- Sources: degewo, GESOBAU, Gewobag, HOWOGE, WBM, HomesK,
  Living in Berlin, Covivio, Vonovia (including Deutsche Wohnen listings where
  published there), and Adler Group

The bot does not automatically query STADT UND LAND: its legal notice prohibits
automated requests to its site. Kleinanzeigen also prohibits automated
crawlers and scrapers without express written consent. Use those sites' own
alerts or your existing apps for those sources. The shared inberlinwohnen
portal currently rejects automated requests. Other sources may change their
pages or block automated requests; check the workflow log if a source stops
returning ads.

## Run locally

Python 3.11+ is recommended.

```sh
python -m pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN='...'
export TELEGRAM_CHAT_ID='...'
python -m apartment_bot
```

Use `python -m apartment_bot --discover-chat` to print the chat ID after sending
the bot a message in Telegram. Set `BOT_STATE_FILE` to change the default
`state/seen.json` file.

## Deploy with GitHub Actions

1. Create a GitHub repository and upload these project files. To keep the
   five-minute schedule free on standard runners, the repository needs to be
   public. Its code and small de-duplication state file will then be visible;
   the Telegram token and chat ID remain protected as GitHub Actions secrets.
   A private repository is possible, but its included runner minutes may not
   cover five-minute checks all month.
2. In Telegram, create a bot with `@BotFather`, then open it and send `/start`.
3. Add a repository Actions secret named `TELEGRAM_BOT_TOKEN`.
4. In Actions, manually run `Apartment alerts` with `discover_chat` enabled.
   Kiezradar sends your chat ID to you in Telegram. Add it as the
   `TELEGRAM_CHAT_ID` repository secret.
5. In repository settings, allow the workflow to read and write repository
   contents. The workflow commits only the small de-duplication state file when
   new ads are found.
6. Run the `Apartment alerts` workflow once normally to verify setup. Scheduled
   runs then check about every five minutes.

GitHub can delay scheduled workflows under load. Free usage limits and GitHub's
schedule behavior can change, so inspect the Actions usage page if the workflow
is paused or minutes become unavailable.

## Sources and limits

The first version uses public search/list pages. It may miss ads that are only
available after account login, not shown in a search result, or published in a
format the parser cannot read. Kleinanzeigen sometimes displays asking prices
without identifying whether they are warm rents; those ads are omitted unless
the page clearly labels a total/warm rent. For Living in Berlin and Covivio,
matching listing detail pages are inspected when the overview omits total rent.
This avoids treating cold rent as the €800 warm-rent ceiling.
