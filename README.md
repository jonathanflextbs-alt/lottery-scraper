# Scratch-off data pipeline

Repo layout: `pipeline.py`, `lottery_fetcher.py`, `state_mapping_scraper.py`, `requirements.txt`,
`.github/workflows/update_data.yml`. Output: `data/{state}_lottery.json`, `data/status.json`, `images/`.

## First-time setup
1. Put these files in a GitHub repo. Settings -> Actions -> General -> Workflow permissions: Read and write.
2. Settings -> Variables -> add `CONTACT_EMAIL` (goes into the User-Agent).
3. Actions -> "Update lottery data" -> Run workflow -> mode = **probe**. Read the job summary: PASS / BLOCKED per state.
4. Run again with mode = **run** (all states). After that the daily cron keeps it fresh.

## States blocked from GitHub (MA, MO, OH, OK, + whatever probe shows)
On your PC with a US VPN:  `pip install -r requirements.txt && python -m playwright install chromium`
`python pipeline.py local MA MO OH OK`  -> a browser opens, tick the bot-check yourself, data is merged
into data/ ; then `git add data images && git commit && git push`.

## Notes
- Pages: >= 5 s between navigations. Images (static CDN): 2 s gap, max 400 new per run (set MAX_NEW_IMAGES) -
  first full run fills the image backlog over a few days.
- `link_type`: "game" = direct ticket URL, "listing" = state has no per-game URL (only the listing page).
- ROI is an estimate and is null when the state does not publish starting prize counts or odds.

## Where the JSON files are
- GitHub repo: `data/{state}_lottery.json` (+ `data/status.json`), images in `images/`.
  Also each Actions run: Summary page -> Artifacts -> `lottery-data` (zip).
- Your PC (run_local): the same `data/` and `images/` folders next to the scripts; raw scraper output in `output/mapping/`.

## Merge with LottoEdge
`py merge_final.py` joins `data/{st}_lottery.json` (title, number, link, image from the STATE site) with
`output/{st}_lottoedge.json` (prize tiers, odds, dates) -> `final/{st}_final.json` + `final/{st}_review.json`.
