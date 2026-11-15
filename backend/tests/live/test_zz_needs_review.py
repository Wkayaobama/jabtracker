"""The last test of a live run: the review list, in one place.

Everything Claude did not clear — and everything a deterministic measurement
found below its threshold — is gathered here as notes and as a Markdown file
ready to paste into a ticket. This is what a person reads instead of every
page of every run. It never fails.
"""
import json


def test_needs_review_what_was_flagged_for_a_human(run, notes):
    path = run.dir / "review.jsonl"
    items = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    notes.metric("flagged", len(items))
    lines = ["# Needs review", ""]
    for item in items:
        who = "Claude" if item.get("source") == "claude" else "measurement"
        notes.note(f"⚠ {item['test']}", f"{who}: {item.get('verdict')} · {item.get('reason', '')}")
        lines.append(f"- **{item['test']}** ({item.get('url')}): {who} — {item.get('reason', '')}")
    notes.attach("needs-review.md", "\n".join(lines) if items else "Nothing flagged.")
