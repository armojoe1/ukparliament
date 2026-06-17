# UK Parliament Bill Tracker

A Flint-branded companion to the Parliament Monitor. Where the Monitor *searches*
all of Parliament by keyword, this **tracks a fixed list of bills** and surfaces
three kinds of development for each:

1. **New amendments** — every tabled amendment, who sponsored it (party-coloured),
   Government vs backbench/opposition, its decision (Agreed / Withdrawn / …), and the
   **Member's explanatory statement verbatim** under each one.
2. **Ministerial statements + votes** — what the minister said in the bill's debates:
   genuine dispatch-box **commitments** (flagged + highlighted, top), substantive
   **responses**, and the **questions the minister put to witnesses** in committee
   oral-evidence sessions (tagged "Evidence question"). **Plus** the recorded divisions
   — including **committee-stage divisions** read from the transcript — each with a
   **summary of what the vote was substantively on**.
3. **Watch-term mentions** — a configurable list of ~95 terms (Accenture and its
   brands, tech vendors & frameworks, NHS-digital, NIS/cyber, digital-ID, UK-EU,
   courts and policing). A term is surfaced when it appears in **an amendment to one
   of the bills, or in *any* contribution to one of the bills' debates** — by a
   minister, backbencher, opposition member or witness — with the term highlighted in
   context. The terms are **never sent to an API as a search** — they're matched
   (whole-word) against content already fetched for the seven bills, so nothing
   unrelated to the bills is pulled in. Edit `WATCH_TERMS` near the top of
   `bill-tracker.py` to change the list, then restart.

Commitment detection is high-recall: it flags the full range of dispatch-box
commitment language ("the Government will publish", "I undertake", "I will write to",
"I can confirm", "I will reflect", "ahead of Report", "in due course", …).

Each bill also shows its **current stage and the next scheduled event** (e.g. "Next:
Committee stage — Thu 18 Jun"), pulled from the Bills API's future sitting dates.

Built on the UK Parliament open APIs (Bills, Hansard, Members, Commons & Lords
Votes). **No third-party packages, no API keys, no accounts.** Python 3 standard
library only.

## Designed for a daily 24-hour check

The intended use is to open it **once a day** and see what moved in the last 24 hours.
The time window (top right) — **Last 24 hours / 7 days / 30 days / 90 days** — drives
every feed: debate speeches and votes are filtered by their date; amendments, which
carry no tabled date in the API, are filtered by when the tracker **first saw them or
last saw their decision change** (shown as "first seen" on each card). It's a pure
time filter — the dashboard keeps no record of what you looked at before.

## Run it

Double-click **`Start Bill Tracker.command`** (or run `python3 bill-tracker.py`).
Your browser opens `http://127.0.0.1:8738`. Leave the Terminal window open while
you use it. **After any change to `bill-tracker.py` you must restart the helper
(Ctrl+C, then relaunch) — a browser refresh alone won't pick up backend changes.**

## The seven bills

These were given as working names. Two map to live bills and are wired in; the
other five aren't on the Order Paper under any obvious title yet, so they show as
**"Awaiting introduction"** with a list of candidate bills you can bind in one
click (the choice is saved in your browser — no file editing).

| Working name | Live bill | Status |
|---|---|---|
| NHS Modernisation Bill | **Health Bill** (4124) | ✅ wired in |
| Cyber Security and Resilience Bill | **Cyber Security and Resilience (NIS) Bill** (4035) | ✅ wired in |
| Digital Access to Services Bill | — | ⏳ awaiting / bind a candidate |
| Regulating for Growth Bill | — | ⏳ awaiting / bind a candidate |
| European Partnership Bill | — | ⏳ awaiting / bind a candidate |
| Courts Modernisation Bill | — | ⏳ awaiting / bind a candidate |
| Police Reform Bill | — | ⏳ awaiting / bind a candidate |

**To lock a bill in permanently** (rather than per-browser), edit the `WATCHLIST`
near the top of `bill-tracker.py`: set `"billId": <number>` for that row and
restart. The bill's id is the number in its `bills.parliament.uk/bills/<id>` URL.

## How the 24-hour window works for amendments

The Bills API has **no "tabled date" for amendments and no chronological sort**, so
to put them in a time window the helper stamps the moment it **first observes** each
amendment (saved to `bill-tracker-state.json`) and filters on that. Run the helper
continuously (or at least keep `bill-tracker-state.json`) and "Last 24 hours" then
reliably means "amendments that appeared in the last 24 hours". The very first run is
the exception — with no prior history, everything is seen "now", so a fresh start
shows all current amendments until the next day's run establishes the baseline.
(Speeches and votes have real dates, so their windows are exact from the first run.)

## Speed

The four feeds load in parallel and render as each arrives. Immutable data (each
amendment's explanatory statement, debate transcripts, members' posts) is cached to
disk in `bill-tracker-cache/`, so after the first load they're read locally — daily
reloads and switching between bills are fast even across restarts. New amendments,
debates and votes are always fetched fresh. The first ever load of a bill (and any
genuinely new content) does hit the APIs and takes a little longer; if Parliament's
APIs briefly rate-limit a burst of requests it can be slower still, but that resolves
on its own. Delete `bill-tracker-cache/` any time to force a clean refetch.

## Honest caveats

- **Commitment detection is keyword-based, not AI.** It flags ministerial speeches
  containing dispatch-box commitment language ("the Government will", "I can
  confirm", "I undertake", "on Report", …) and highlights the phrase. It's a
  high-recall prompt for your judgement, not a semantic classifier — read the
  passage. Soft phrases ("I will consider", "in due course") are included because
  those *are* the classic soft commitments worth watching, but they're noisier.
- **Committee-stage divisions aren't published** in the Votes APIs, so a bill in
  committee may show amendments but no votes. Votes appear at House stages.
- **Vote-to-bill linking is by title**, which is strong in the Commons (the title
  names the bill + amendment) and looser in the Lords (title is the bill only).
- **Government vs backbench** on amendments uses the drafting office in the
  amendment's reference (`opc…` = Government counsel; `hoc/hol…` = House clerks),
  which is reliable but a heuristic.
- **Committee divisions** are parsed from the committee Hansard transcript (the Votes
  API omits them); the vote subject is matched to the amendment by its New Clause /
  Amendment number, so the occasional vote with no clean number shows no subject.
- All amendments are listed (fully paginated, no cap), but the verbatim explanatory
  statement is fetched for at most the newest ~300 per load — only relevant on the
  rare all-time view of a very large bill; the daily 24-hour view is unaffected.
- **Amendment dates:** Parliament's API puts **no tabled date on individual
  amendments** — only dated, cumulative *Amendment Papers* (PDFs that don't link to
  specific amendments). So each amendment shows the tracker's **"first seen" date**
  (which equals the tabled date for anything appearing after tracking began; the
  initial batch carries the tracking-start date), and the Amendments section header
  shows the official **"list as at <date>"** from the latest Amendment Paper. A true
  per-amendment publication date would require parsing the PDF papers (a possible
  add-on, like the monitor's evidence scan).

## Deploy it for others

The `uk-bill-tracker-public/` folder is a host-aware copy (binds `$PORT` when set)
with deploy files for Render / Koyeb / Cloud Run — see its `DEPLOY.md`. Note that the
amendment "first seen" snapshot (`bill-tracker-state.json`) lives on the host's disk
and is shared across visitors; on a free tier that resets on redeploy, which re-bases
the 24-hour amendment window.
