# Morocco deal desk

**Open it on any device: https://iwaheedo.github.io/morocco-deal-desk/**

Paste a Mubawab listing, get the video's "analyse the deal" sum beside a checked one, and keep every run.
This repository is public: it holds the buyer profile used for the sums (no name) and every analysis.

## Analyse a flat from any device

1. Open the page above, paste the Mubawab link, press **Analyse the deal**.
2. GitHub opens with the request filled in. Press the green button (you need to be signed in as the owner; other people's requests are ignored).
3. About two minutes later the result appears on the page. It is also saved in [`results/`](results/).

The other way in: **Actions → Analyse a property → Run workflow**, paste the link.

## The scout: flats found for you

`python3 app/scout.py` (or double-click `Run scout.command`) looks for flats that fit [`scout.json`](scout.json):
2-bedroom flats for sale in Rabat's tourist neighbourhoods up to the price cap. It reads the first page of each
Mubawab search page listed there, puts every new flat through the same analysis as a pasted link, and ranks
them against the monthly test. The ranked **Shortlist** is on the website; each run also leaves a page in
[`scout/digests/`](scout/digests/). How the neighbourhoods were chosen: [`scout/areas.md`](scout/areas.md).

- It runs by itself once a day on GitHub, at about 07:15 UTC (07:15 UK time in winter, 08:15 in summer). GitHub starts
  this repository's scheduled runs about 7 hours 38 minutes late (measured on 23 and 24 Dec 2026), so the schedule asks
  for 23:37 UTC the evening before, which lands at about 07:15. If GitHub's delay changes, the run comes earlier or
  later, but still once a day. It runs from
  [`.github/workflows/scout.yml`](.github/workflows/scout.yml), and can be started by hand under **Actions → Scout for flats → Run workflow**.
  To switch the daily run off: **Actions → Scout for flats → "…" → Disable workflow**, or delete the two `schedule` lines in that file.
  A run that cannot read Mubawab changes nothing: the shortlist stays as it was and the next day's run tries again.
- Change the search: edit `scout.json` (price cap, bedrooms, which neighbourhoods have `"track": true`).
- After changing `profile.json` (deposit, monthly limit): `python3 app/scout.py --reanalyse`.
- Look without changing anything: `python3 app/scout.py --dry-run`.
- It covers Mubawab only, first pages only, and never asks for page 2 or the site's filters.

## Read past results

[`results/`](results/) — one page per run, named by date, area and verdict, newest at the bottom.
The spreadsheet from each run is attached to that run under **Artifacts**.

## On the Mac

Double-click `Start deal desk.command` for the full page with history. Runs made there are pushed here
automatically, and runs made from GitHub appear there.

## What is in here

| | |
|---|---|
| `app/` | The page, the automatic analysis (`pipeline.py`) and the result writer |
| `engine/` | The model, spreadsheet builder, Mubawab reader and sourced assumptions (copy of the Claude skill) |
| `data/` | Anonymous Airbnb price points for Rabat (rounded position, bedrooms, price), used for local comparables |
| `profile.json` | Who is buying and on what loan terms. Edit `overrides` to change an assumption |
| `scout.json`, `scout/` | What the scout searches for, and what it has found: every flat seen, price history, the ranked shortlist, one digest per run |
| `properties/`, `runs/`, `results/` | One record per flat, one file per run, one readable page per run |
| `reports/` | Longer write-ups done with Claude |
| `research/` | The verification notes behind the assumptions |

Analysis, not legal, tax or financial advice.
