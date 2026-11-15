"""Turn a live run's files into a report a person can read.

    python -m tests.live.report tests/live/runs/<run id>

Written automatically when a run ends (``report.md`` in the run's folder).
The report separates three things that must not be confused:

* what deterministic assertions decided (pass / fail),
* what Claude — or a deterministic check — put on the list for a human,
* what was not run at all, and why.
"""
from __future__ import annotations

import json
import statistics
import sys
from collections import Counter
from pathlib import Path

from tests.live import models

# Every place the product or its tests could involve Claude, and who decides there.
ARBITRATION = [
    ("Reading the postings out of a fetched page", "Claude, cheapest model",
     "The one job only a model can do. Run on the cheapest model; its output is then checked by assertions."),
    ("Interview-prep chat", "Claude, cheapest model",
     "One exchange, to prove the path works end to end. Playwright asserts that an answer arrived."),
    ("Did the scan finish, with which status and how many jobs", "Playwright",
     "Status badges, counts and session records are facts; a model adds nothing."),
    ("Is each stored link really a posting on that page; how much of the board was collected", "Playwright",
     "The browser lists the posting links in the DOM itself; coverage and precision are computed from that."),
    ("Are the stored fields what the page says (title, company, location, salary, date)", "Playwright",
     "On the fixture boards the expected values are known exactly, so they are compared exactly."),
    ("Duplicates, change history, postings marked inactive", "Playwright",
     "Read from the database after repeated scans of a board that changes."),
    ("Does the model word things the same way twice", "Playwright",
     "A second scan of the same page must add nothing and log no change; that is a count."),
    ("Does the page function give the model what it needs on real boards", "Playwright",
     "Every posting link numbered, each number on the line of its posting's title, postings whole within a "
     "chunk: checked against the DOM."),
    ("Would the job feed look wrong to a person (placeholder text, an unexpectedly empty feed)", "Claude review",
     "An assertion such as 'the feed is not empty' passes on a feed full of 'undefined'. Never fails a test; flags for a human."),
    ("Is an error message clear enough to act on", "Claude review",
     "Presence of the message is asserted; its usefulness is a judgement. Rated 0–2, flagged below 2."),
]

OUTCOME_LABEL = {
    "passed": "pass", "failed": "FAIL", "skipped": "not run", "xfailed": "known gap", "xpassed": "gap closed?",
}


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(header: list[str], rows: list[list]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join(_cell(value) for value in row) + " |" for row in rows]
    return lines


def _percent(value) -> str:
    return f"{value * 100:.0f}%" if isinstance(value, (int, float)) else "–"


def build(run_dir: Path) -> str:
    meta = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    results = _read(run_dir / "results.jsonl")
    calls = _read(run_dir / "calls.jsonl")
    review = _read(run_dir / "review.jsonl")

    counts = Counter(result["outcome"] for result in results)
    needs_claude = [r for r in results if r["needs_claude"]]
    claude_ran = [r for r in needs_claude if r["outcome"] != "skipped"]
    # A dry run's calls went to a stand-in: they are not Claude calls.
    real_calls = [] if meta.get("dry_run") else [c for c in calls if c["model"] != "stand-in"]
    cost = sum(c.get("cost_usd") or 0 for c in real_calls)
    model = meta["model"]
    price = models.PRICES.get(model)

    out: list[str] = []
    add = out.append

    add(f"# Live test run {meta['id']}")
    add("")
    if meta.get("dry_run"):
        add("> **DRY RUN — the model was replaced by a stand-in.** This checks the test harness only. "
            "Nothing below says anything about Claude.")
        add("")
    add(f"- **Commit:** `{meta.get('commit') or 'unknown'}` · started {meta['started_at']}"
        + (f" · finished {meta['finished_at']}" if meta.get("finished_at") else ""))
    add("- **Apify:** not used. Pages are fetched by local Chromium (Playwright) running the app's own page "
        "function, through the same client code the app uses for Apify.")
    if meta.get("dry_run"):
        add("- **Claude:** not called (dry run).")
    elif claude_ran:
        add(f"- **Claude:** `{model}` — the cheapest model"
            + (f" (${price[0]:.2f} in / ${price[1]:.2f} out per million tokens; " if price else " (")
            + f"the app's default `{meta['app_default_model']}` was not used). "
            f"{len(real_calls)} calls, {sum(c['input_tokens'] for c in real_calls):,} tokens in, "
            f"{sum(c['output_tokens'] for c in real_calls):,} out, **{models.usd(cost)}** at list price.")
    else:
        add(f"- **Claude:** **not called — no API key was available to this run.** The {len(needs_claude)} tests "
            f"that need it were skipped and are listed below as *not run*. Model selected for them: `{model}`, the cheapest"
            + (f" (${price[0]:.2f} in / ${price[1]:.2f} out per million tokens)." if price else "."))
    replayed = [r for r in results if r["module"] == "test_session_readings" and r["outcome"] != "skipped"]
    if replayed:
        add(f"- **Recorded readings:** {sum(r['metrics'].get('requests', 0) for r in replayed)} requests of the app, "
            "answered earlier by Claude Haiku outside the API (one independent agent per request), are replayed "
            "through the app's parser and storage. No call and no cost in this run; token and cost figures for "
            "them are estimates from character counts.")
    add(f"- **Result:** {counts.get('passed', 0)} passed, {counts.get('failed', 0)} failed, "
        f"{counts.get('xfailed', 0)} known gaps, {counts.get('skipped', 0)} not run"
        + (f", {counts.get('xpassed', 0)} unexpectedly passing" if counts.get("xpassed") else "")
        + f" — of {len(results)} tests.")
    add("")

    # ---- who decides what -------------------------------------------------
    add("## Where Claude is used, and where Playwright is enough")
    add("")
    add("Assertions decide pass or fail and are deterministic. Claude never fails a test: where it reviews a page, "
        "anything it does not clear goes on the list for a human at the end.")
    add("")
    out.extend(_table(["Question", "Decided by", "Why"], [list(row) for row in ARBITRATION]))
    add("")

    # ---- results ----------------------------------------------------------
    sections = [
        ("Real boards, fetch stage and pipeline — Playwright only", "test_real_boards"),
        ("Recorded readings — real pages read by Claude Haiku, replayed through the parser", "test_session_readings"),
        ("The app with real Claude", "test_live_claude"),
        ("Bookkeeping of the run itself", "test_meter"),
        ("Review list", "test_zz_needs_review"),
    ]
    add("## Results")
    add("")
    for heading, module in sections:
        rows = [r for r in results if r["module"] == module]
        if not rows:
            continue
        add(f"### {heading}")
        add("")
        if module == "test_session_readings":
            out.extend(_readings(rows))
            add("")
            continue
        table = []
        for r in rows:
            detail = r["message"] if r["outcome"] in ("failed", "skipped", "xfailed", "xpassed") else ""
            measures = ", ".join(
                f"{name.replace('_', ' ')}: {_percent(value) if name in ('coverage', 'precision', 'title_agreement') else value}"
                for name, value in r["metrics"].items()
                if not isinstance(value, (list, dict)) and value != ""
            )
            table.append([r["title"], OUTCOME_LABEL[r["outcome"]], "; ".join(part for part in (measures, detail) if part)])
        out.extend(_table(["Test", "Outcome", "Measured / reason"], table))
        add("")

    # ---- real boards ------------------------------------------------------
    board_rows = [r for r in results
                  if r["module"] in ("test_live_claude", "test_session_readings") and "coverage" in r["metrics"]]
    if board_rows:
        add("### Real boards read by Claude")
        add("")
        add("Measured against the posting links the browser found in each page's DOM.")
        add("")
        out.extend(_table(
            ["Board", "Postings on page", "Stored", "Coverage", "Precision", "Title matches its link", "Requests", "Cost"],
            [[r.get("param") or r["title"], r["metrics"].get("postings_on_page"), r["metrics"].get("stored"),
              _percent(r["metrics"].get("coverage")), _percent(r["metrics"].get("precision")),
              _percent(r["metrics"].get("title_agreement")),
              r["metrics"].get("claude_calls", r["metrics"].get("requests", "–")),
              r["metrics"].get("cost", r["metrics"].get("est_cost_cheapest", "–"))] for r in board_rows],
        ))
        add("")
        for r in board_rows:
            for name in ("missing", "not_postings", "title_differences"):
                if r["metrics"].get(name):
                    add(f"- {r.get('param') or r['title']} — {name.replace('_', ' ')}: "
                        + "; ".join(map(str, r["metrics"][name])))
        add("")

    # ---- review list ------------------------------------------------------
    add("## Needs review")
    add("")
    if review:
        add("Pages and results a person should look at. None of these failed a test by themselves.")
        add("")
        for item in review:
            who = ("stand-in" if meta.get("dry_run") else "Claude") if item.get("source") == "claude" else "deterministic check"
            score = f", looks broken {item['looks_broken']:.2f}" if isinstance(item.get("looks_broken"), float) else ""
            clarity = (f", message clarity {item['message_clarity']}/2"
                       if item.get("message_clarity") is not None else "")
            add(f"- **{item['test']}** ({who}: {item.get('verdict')}{score}{clarity}) — {item.get('reason', '')}")
    elif claude_ran or any(r["module"] == "test_real_boards" for r in results):
        add("Nothing was flagged." + ("" if claude_ran else " (Claude's reviews did not run — see above.)"))
    add("")

    # ---- cost -------------------------------------------------------------
    if real_calls:
        add("## Claude calls")
        add("")
        rows = []
        for purpose in ("extract", "chat", "judge"):
            group = [c for c in real_calls if c["purpose"] == purpose]
            if not group:
                continue
            latencies = [c["latency_ms"] for c in group]
            rows.append([
                {"extract": "Reading pages", "chat": "Interview-prep chat", "judge": "Page reviews"}[purpose],
                len(group), f"{sum(c['input_tokens'] for c in group):,}", f"{sum(c['output_tokens'] for c in group):,}",
                models.usd(sum(c.get("cost_usd") or 0 for c in group)),
                f"{statistics.median(latencies) / 1000:.1f} s", f"{max(latencies) / 1000:.1f} s",
                ", ".join(f"{reason}: {n}" for reason, n in Counter(c.get("stop_reason") or "error" for c in group).items()),
            ])
        out.extend(_table(["Purpose", "Calls", "Tokens in", "Tokens out", "Cost", "Median time", "Slowest", "Stop reasons"], rows))
        add("")
        failed = [c for c in real_calls if c["status"] != 200]
        if failed:
            add(f"{len(failed)} call(s) did not succeed: "
                + "; ".join(sorted({f"HTTP {c['status']} {(c.get('error') or '')[:80]}" for c in failed})))
            add("")
        add(f"Prices: {meta['prices_source']} (read {meta['prices_read_on']}). The same run on the app's default "
            f"`{meta['app_default_model']}` would cost about "
            f"{models.usd(sum(models.cost_usd(meta['app_default_model'], c['input_tokens'], c['output_tokens']) or 0 for c in real_calls))}.")
        add("")

    # ---- not run ----------------------------------------------------------
    skipped = [r for r in results if r["outcome"] == "skipped"]
    if skipped:
        add("## Not run")
        add("")
        for reason, group in _grouped(skipped):
            add(f"**{reason}** ({len(group)} tests)")
            add("")
            for r in group:
                add(f"- {r['title']}")
            add("")

    add("## How to run this")
    add("")
    add("```bash")
    add("cd backend")
    add("JABTRACKER_ANTHROPIC_API_KEY=<your key> .venv/bin/python -m pytest tests/live")
    add("```")
    add("")
    add("Needs MongoDB, the built frontend and Chromium, as for the rest of the suite (README, *Running the "
        "backend tests*). No Apify token is used. The run stops by itself after "
        "250 Claude calls or $2. Real boards are replayed from `tests/live/captures/`; refresh them with "
        "`python -m tests.live.capture_boards tests/live/captures` on a machine that can reach the boards.")
    add("")
    return "\n".join(out)


def _readings(rows: list[dict]) -> list[str]:
    """The recorded readings: one row per page read, then what the answers are made of."""
    lines: list[str] = []
    twice = {r.get("param"): r for r in rows if r["test"].startswith("test_a_second_independent_reading")}
    rows = [r for r in rows if not r["test"].startswith("test_a_second_independent_reading")]
    table = []
    for r in rows:
        m = r["metrics"]
        on_page = m.get("postings_on_page", m.get("placeholder_postings_on_page", "–"))
        again = twice.get(r.get("param"))
        if again is None or again["outcome"] == "skipped":
            second = "not read twice"
        else:
            second = (f"{again['metrics'].get('second_reading_new')} new, "
                      f"{again['metrics'].get('second_reading_changed')} changed")
        table.append([
            r.get("param") or r["title"],
            OUTCOME_LABEL[r["outcome"]],
            f"{m.get('stored', '–')} / {on_page}",
            m.get("postings_on_the_right_link") or m.get("fields_exact", {}).get("title", "–"),
            m.get("title_and_location_from_its_own_row", m.get("fields_exact", {}).get("location", "–")),
            m.get("rejected_by_validation", "–"),
            second,
            f"{m.get('est_tokens_in', '–')} → {m.get('est_tokens_out', '–')}",
            f"{m.get('est_cost_cheapest', '–')} · {m.get('est_cost_app_default', '–')}",
        ])
    lines += _table(
        ["Page", "Outcome", "Stored / postings on page", "On its own link", "Title and location from its own row",
         "Rejected", "Second reading", "Est. tokens in → out", "Est. cost: cheapest · app default"],
        table,
    )
    lines.append("")
    lines.append("*On its own link*: of the postings on the page, how many were stored with the link whose own text "
                 "carries their title. *Title and location from its own row*: the same, and the stored location is "
                 "in that link's text too — neighbouring postings often share a title. A page without a suffix is "
                 "the layout the page function writes; the suffixed ones are layouts it does not write, kept as the "
                 "record of what each did (a *known gap* there is the reason it is not written).")
    flaky = [r for r in twice.values() if r["metrics"].get("second_reading_changes")]
    for r in flaky:
        lines.append("")
        lines.append(f"Second reading of {r.get('param')}, changes logged: " + "; ".join(r["metrics"]["second_reading_changes"]))
    lines.append("")
    checked = [r for r in rows if r["metrics"].get("title_check_wrong_links")]
    if checked:
        lines.append("What a check without a model would have seen — is each stored title in the text of its own link:")
        lines.append("")
        lines += _table(
            ["Page", "Wrong links", "Flagged by the check", "False alarms", "Right link could be named"],
            [[r.get("param"), r["metrics"]["title_check_wrong_links"],
              f"{r['metrics']['title_check_wrong_links_flagged']} of {r['metrics']['title_check_wrong_links']}",
              r["metrics"]["title_check_false_alarms"], r["metrics"]["title_check_right_link_could_be_named"]]
             for r in checked],
        )
        lines.append("")
    answered = [r for r in rows if r["metrics"].get("answer_postings")]
    if answered:
        lines.append("What the answers are made of (output is most of what a reading costs):")
        lines.append("")
        lines += _table(
            ["Page", "Postings written", "Characters per posting", "Largest answer, est. tokens",
             "Spent on descriptions", "Spent on empty fields", "Most frequent description"],
            [[r.get("param"), r["metrics"]["answer_postings"], r["metrics"]["answer_characters_per_posting"],
              r["metrics"].get("largest_answer_est_tokens", "–"),
              r["metrics"]["answer_share_by_field"].get("description", "0%"),
              r["metrics"]["answer_share_of_empty_fields"],
              " / ".join(f"{text!r} ×{count}" for text, count in r["metrics"]["answer_descriptions"][:1])]
             for r in answered],
        )
    return lines


def _grouped(results: list[dict]) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list[dict]] = {}
    for result in results:
        groups.setdefault(result["message"] or "no reason given", []).append(result)
    return list(groups.items())


def write(run_dir: Path) -> Path:
    path = run_dir / "report.md"
    path.write_text(build(run_dir), encoding="utf-8")
    return path


if __name__ == "__main__":
    print(write(Path(sys.argv[1])))
