# Script and parser, read by Claude Haiku — assessment, 15 November 2026

## The short version

Three real careers pages — 385 postings — were put through the app's own prompts and read by
Claude Haiku. The answers were then taken through the app's parser and storage and compared
with what the browser itself found on each page.

- **The parser held up.** Across 24 readings (2,088 postings written by the model) it stored
  no link that was not on the page, rejected nothing, stored nothing twice, and merged every
  posting that was read twice where two pieces of a long page overlap.
- **The script did not, and is fixed.** The page function wrote each link's number at a place
  where a reader attaches it to the wrong posting. On two of the three boards nearly every
  posting was stored with its neighbour's link. After two changes to where the number is
  written, all 385 postings come out with their own link, title and location — in two
  independent readings of each board.
- **A reading is cheap, and a third to a half of it is waste.** Roughly 4 cents per 1,000
  postings on the cheapest model (an estimate), thirty times that on the app's default model.
  Output is nine tenths of the cost, and 34–52% of the output on these pages was text the page
  never stated: one-line descriptions assembled from the other fields, and empty fields.
- **Two weaknesses are still open.** I measured them and changed nothing: read twice, the
  same page can come back with one value worded differently (3 of 302 postings got a "location
  changed" record that way), and the pipeline has no means of noticing a wrong link by itself
  — although a check that needs no model would have caught most of them.

The readings were made by Claude Haiku through this assistant session's own access to the
model, not through the Messages API with your key. What that does and does not show is in
[What this rests on](#what-this-rests-on).

## How the test was done

1. **Pages.** Three boards fetched earlier the same day by local Chromium running the app's
   page function: Linear (Ashby, 33 postings), GitLab (Greenhouse, first page, 50 postings),
   Palantir (Lever, 302 postings, long enough to be read in two overlapping pieces). The
   browser also listed each page's posting links with their text — the yardstick.
2. **Requests.** The pipeline ran with a recorder in the model's place and wrote down, word
   for word, every request it would send to Claude: system prompt, tool definition, page text.
   14 requests in all.
3. **Readings.** Each request was answered by Claude Haiku — one fresh agent per request, told
   to read that one file and write the tool input, with no code and no other file. Every real
   board was read twice, independently, in each layout (one layout of one board once).
   24 readings.
4. **Parser.** The pipeline ran again with those answers served to it. From there on it is the
   app's own code: SDK parsing, validation, link numbers, merging, identity, storage.
5. **Score.** A posting counts as *on its own row* when its stored title is the title in the
   text of the link it was stored with (and of no other posting), and its stored location is in
   that link's text too. Neighbouring postings often share a title, so the location matters.

The readings are files in `backend/tests/live/readings/haiku-session-2026-11-15/` and are
replayed on every test run (`backend/tests/live/test_session_readings.py`).

## Result: where the link's number stands decides everything

The model is given the page as text with every link's number written into it (`[L12]`), and
answers with numbers; the app looks the URL up. So a posting gets the right link only if a
reader attaches the right number to it. The same three pages were read in three layouts:

| Where the number is written | Linear (Ashby) | GitLab (Greenhouse) | Palantir (Lever) |
|---|---|---|---|
| Only behind the whole link — as the page function shipped | **1 of 33** | **0 of 50** | 302 of 302 |
| Only on the link's first line — the first fix | 33 of 33 | 50 of 50 | **203 of 302** |
| On the first line, and once more behind the link — now | 33 of 33 | 50 of 50 | 302 of 302 |

*Postings stored with title and location from their own row, first reading. The second,
independent reading, scored on its own, gave the same figure in every cell (the Lever board in
the middle row was read once).*

**Why the shipped layout failed.** On Greenhouse and Ashby a whole row is one link: the title
on its first line, location below. The number, appended to the link, landed on a line of its
own after the row — directly above the next title:

```
Director, Support (Bengaluru)
Bangalore, India
[L2]
Manager, Support Engineering (AMER)
Remote, Canada; Remote, United States
[L3]
```

Haiku read `[L2]` as the number of *Manager, Support Engineering*. Every posting shifted by
one: 43 of 50 GitLab postings carried a link whose text names a different posting, six more a
link to a neighbour with the same title, and the first one the site logo's link. Two
independent readings made the identical mistake. Nothing downstream could object — every
stored link was a real posting link of that page. On Lever an "Apply" button with the same
number stands above each title, so each row happened to be bracketed by its number, and it
read correctly.

**Why the first fix was not enough.** With the number only on the title's line
(`Director, Support (Bengaluru) [L2]`), links came out right on all three boards. But nothing
marked where a row ends any more. The second piece of the long Lever page starts in the middle
of a row; Haiku paired the leftover line with the next title and stayed one row off to the end
of the piece (91 postings). In the first piece it slipped the same way for 8 postings in a run
of identical titles. In all, 99 of 302 postings got the location of the row above. Titles and
links were still right, so a check on links alone would have passed it.

**What the page function writes now.** The number at the end of the link's first line, and —
when the link's text has more lines — once more behind it:

```
Director, Support (Bengaluru) [L2]
Bangalore, India
[L2]
Manager, Support Engineering (AMER) [L3]
```

The first names the row's link; the second closes the row. A link with one line of text gets
its number once, as before. All three boards: every posting on its own row, twice.

> **A correction to figures given earlier.** The first measurement of the shipped layout said
> "12 of 50 and 15 of 33 postings kept their own link" (it is in two commit messages). That
> compared titles with the app's own lenient matcher, which counts "Account Executive, Growth"
> and "Account Executive, Growth (EMEA)" — neighbours on the page — as the same title. Compared
> strictly, 6 of 50 and 8 of 33 titles matched their link, and with the location, 0 and 1.
> The defect was worse than first reported, and the yardstick is now the strict one.

## Result: what the parser did with the answers

In the layout the page function writes now:

| Board | Postings written by the model | Stored | On its own row | Rejected | Link numbers not on the page | Second reading |
|---|---|---|---|---|---|---|
| Linear (Ashby) | 33 | 33 of 33 | 33 | 0 | 0 | nothing new, nothing changed |
| GitLab (Greenhouse) | 50 | 50 of 50 | 50 | 0 | 0 | nothing new, nothing changed |
| Palantir (Lever), two pieces | 316 | 302 of 302 | 302 | 0 | 0 | nothing new, 3 changed |
| Fixture board, 4 postings | 4 | 4 of 4 | title, company, location, salary and date exact | 0 | 0 | — |
| Fixture board serving `undefined`, `{{title}}` | 0 | 0 | — | 0 | 0 | — |

- **Overlap.** The 14 Palantir postings that were in both pieces were stored once each.
- **Identity.** On the three real boards every stored posting was identified by the source's
  own posting ID.
- **Placeholder text.** Given a board that renders template text where postings should be,
  Haiku returned no postings, and nothing was stored.
- **Nothing was rejected in any reading** — validation had nothing to catch. That is a
  statement about these readings, not proof that validation is never needed.

**Stability.** Eight board readings were repeated independently. Seven stored exactly the
same records. In the eighth (Palantir, current layout) the two readings agreed on every
posting, link and row but worded one location differently — the page says
`SINGAPORE, SINGAPORE`; one reading wrote "Singapore, Singapore", the other "Singapore". The
store ignores differences of case and punctuation, not of words, so three postings got a
location change logged that never happened. Across everything read twice that is 3 change
records in 853 postings (0.35%).

## Efficiency

### The script: what the model is given

| | Linear | GitLab | Palantir |
|---|---|---|---|
| Characters of page text per posting | 97 | 98 | 103 |
| Link numbers per posting | 2.2 | 2.0 | 3.0 |
| Share of the page text that is link numbers | 11.8% | 11.1% | 19.0% |
| Numbered links that are not postings | 5 | 2 | 57 |
| Requests (pieces of at most 20,000 characters) | 1 | 1 | 2 |
| Fixed part of each request — prompt and tool definition | 2,992 chars | 3,000 chars | 3,213 chars |

- The page text is lean: about 100 characters per posting, nothing but what a visitor sees.
- The fixed part is the same for every request, so it weighs on small boards: almost half of
  the Linear request is prompt and tool definition.
- Numbers cost 11–19% of the text. A Lever row carries its number three times (Apply button,
  title line, closing). The closing number added about 7% to the text of each board; it is
  what bought the Lever locations back.
- A long page costs about 5% extra for the overlap between pieces.

### The model: what it writes back

| | Linear | GitLab | Palantir |
|---|---|---|---|
| Estimated tokens in → out | 1,770 → 1,880 | 2,260 → 4,950 | 11,190 → 21,860 |
| Characters written per posting | 197 | 344 | 250 |
| Largest single answer, of the 16,000-token limit | 12% | 31% | 75% |
| Estimated cost, cheapest model (Haiku 5.5) | $0.0011 | $0.0027 | $0.0120 |
| Estimated cost, app default (Sonnet 4.6) | $0.034 | $0.081 | $0.36 |
| Per 1,000 postings, cheapest · app default | $0.03 · $1.02 | $0.05 · $1.62 | $0.04 · $1.20 |

- **Output is the cost.** It is 84–92% of the bill at list prices (output tokens cost five
  times input tokens, and there are more of them).
- **A third to a half of the output is text the page never stated.** These listing pages give
  a title and a location per posting. The model still writes all nine fields: 14–34% of the
  characters are empty fields (`"salary_range": ""`, `"posted_at": ""`, `"tags": []`). Where
  it wrote descriptions anyway, they are another 19–38%, assembled from the row's other
  fields — "Hybrid, full-time." 105 times on Palantir; "Open role at GitLab listed under the
  Engineering / DevOps Engineering group. The page gives no duties beyond the title." on
  GitLab. Together: 34% (Linear, descriptions left empty), 52% (GitLab), 39% (Palantir).
- **It varies from one reading to the next.** The second reading of GitLab left every
  description empty and wrote 232 characters per posting instead of 344. Whichever reading
  comes first is what stays in the feed.
- **Headroom.** The largest answer used three quarters of the output limit. A denser page
  would hit it; the pipeline then splits the piece and reads it again, so nothing is lost,
  but one request is paid for twice.

### What it adds up to

Scanning a 300-posting board once costs about 1 cent on the cheapest model and about 36 cents
on the app's default; daily for a year, roughly $4 against $130. The cheapest model read all
three boards correctly in the current layout, twice.

## A check that needs no model

The browser knows the text of every link. A posting whose title is not in the text of the
link it was given has, as far as the page can tell, the wrong link. Applied to what was stored
from the shipped layout:

| Board | Wrong links | Flagged by comparing title and link text | False alarms | Right link could be named |
|---|---|---|---|---|
| Linear | 31 | 24 | 0 | 21 |
| GitLab | 49 | 43 | 0 | 43 |

The ones it cannot see are postings stored with the link of a neighbour that has the very same
title; comparing the location with the link's text as well finds those, and would have flagged
all 99 shifted locations of the first fix. The app does none of this today: the page function
returns each link's address, not its text.

## Recommendations

None of these is implemented. Each is a decision about the product, not a repair.

1. **Let the page function return each link's text, and check every posting against its own
   link's text** — title and location. It makes a wrong link or a shifted location visible
   without a model, can name the right link in most cases, and can refuse a "changed" record
   when the old value still stands on the page. It is the one safeguard that would have caught
   both defects found here.
2. **Stop paying for text the page does not state.** On listing pages, ask for a description
   only where the page has one, and let the model leave unstated fields out instead of writing
   them empty. Expected: a third to a half less output on boards like these, and that much more
   room under the output limit.
3. **Follow button pagination, or at least stop calling a first page complete** (known gap,
   two expected-failure tests in `test_real_boards.py`). GitLab's board announces 254 jobs and
   pages with a button; the scan collects 50 and counts as complete, so postings that move to
   page 2 would be marked inactive.
4. **Decide on the default model.** The app defaults to a model thirty times the price of the
   one that read these boards correctly. Worth changing once a run through the API confirms it.
5. **Close what this test could not reach**: capture the three boards again with the current
   page function — keeping each page's DOM this time, so a later change can be re-run on it —
   and run the 14 tests that call the API (`backend/tests/live`, about 5 cents).

## What this rests on

- **A real reading, not the API.** The readings came from Claude Haiku through this assistant
  session's own model access: one agent per request, instructed to answer from its own reading
  of the one request file. The exact Haiku version that served them was not recorded. Not
  exercised: a real tool call, stop reasons, the output limit, retries, latency. Token and cost
  figures are estimates from character counts (3.5 characters per token) at list prices read on
  15 November 2026 — good to perhaps ±30%.
- **Captured pages, layout reproduced.** The boards were fetched once, with the page function
  as it was then, and only each page's text was kept. The two later layouts are that text with
  the numbers of the posting links moved — exactly reproducible because the browser recorded
  each link's own text. That the real page function produces this layout is tested in a real
  browser on sixteen link layouts built like the rows of the three boards, and fifteen
  deliberate breakages of its code are each caught by those tests. It has not been run against
  the live boards since the change: the test environment can no longer reach them.
- **Small numbers.** Three boards, one model, two readings each. The result of the first fix
  on the Lever board rests on a single reading. "Reliable" here means: identical in two
  independent readings, and explained by a mechanism that the browser tests pin down.
- **Not covered.** Pages of single postings, the interview-prep chat, and everything Apify
  does (the page function was run by local Chromium).

## Reproduce

```bash
cd backend
.venv/bin/python -m pytest tests/test_link_numbers.py            # the page function, in Chromium
.venv/bin/python -m pytest tests/live                            # replays the recorded readings
```

To record readings again after a change to the prompt or the page function:

```bash
cd backend
LIVE_READINGS_COLLECT=1 .venv/bin/python -m pytest tests/live/test_session_readings.py
```

and have the model answer each `*.request.txt` it writes.

## Changes that came out of this

| Commit | Change |
|---|---|
| `8d6600a` | Page function: a link's number at the end of the first line of its text. Browser tests for each link layout, and a board of row links scraped end to end with a reader that attributes numbers by line. |
| `2b7a9bd` | Page function: the number once more behind a link of several lines, closing the row. |
| the commit that adds this file | The recorded readings in three layouts, the strict yardstick (title of its own link, location from its own row), a browser-only check for where numbers stand on real boards, and this assessment. |
