"""What makes two readings "the same posting".

A posting is identified, within its target, by the first of these that
applies:

1. **The source's own posting ID** (``id:…``) — when the posting's URL belongs
   to an applicant-tracking system whose URLs carry one (Greenhouse, Lever,
   Ashby, Workable, SmartRecruiters, Workday, Teamtailor, BambooHR, Personio,
   LinkedIn, Indeed). The ID survives changes to the rest of the URL, such as
   a renamed title in the slug.
2. **The posting's canonical URL** (``url:…``) — any other link of its own:
   lower-cased scheme and host, no fragment, no tracking or session
   parameters, remaining parameters sorted, no trailing slash.
3. **Fallback: title, company and location** (``text:…``) — for postings
   that have no link of their own.

The fallback has known limits, which is why it is last: two link-less
postings with the same title, company and location are indistinguishable and
are tracked as one, and a posting whose title or location is edited looks
like a new posting (the old record then goes inactive). A record that starts
on the fallback is upgraded in place the first time the posting is seen with
a link (see ``store.py``).

Everything here is pure string work, with no I/O.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

# Query parameters that never select content: campaign and click tracking,
# and session tokens. Deliberately short — a parameter such as ``ref`` or
# ``id`` may well be the posting's reference, and dropping it would merge
# different postings into one.
_TRACKING_PARAMS = frozenset(
    {
        "gclid", "dclid", "fbclid", "msclkid", "yclid", "igshid",
        "mc_cid", "mc_eid", "_hsenc", "_hsmi", "_ga", "_gl",
        "jsessionid", "phpsessid", "sessionid", "session_id",
    }
)
_PATH_SESSION = re.compile(r";jsessionid=[^/?#]*", re.I)

LINK_KINDS = ("id", "url")


@dataclass(frozen=True)
class Identity:
    kind: str   # "id", "url" or "text"
    key: str    # unique within a target, e.g. "id:greenhouse:4012345"

    @property
    def is_link(self) -> bool:
        return self.kind in LINK_KINDS


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def _fold(value: str) -> str:
    """Case-, width- and whitespace-insensitive form of a short text."""
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def text_key(title: str, company: str = "", location: str = "") -> str:
    """Title, company and location as one comparable string."""
    return "|".join((_fold(title), _fold(company), _fold(location)))


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------

def canonical_url(url: str) -> str:
    """The form in which two addresses of the same page compare equal, or
    ``""`` if ``url`` is not an absolute http(s) URL."""
    try:
        parts = urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return ""
    if port and port != {"http": 80, "https": 443}[scheme]:
        host = f"{host}:{port}"

    path = _PATH_SESSION.sub("", parts.path) or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"

    query = sorted(
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name.lower() not in _TRACKING_PARAMS and not name.lower().startswith("utm_")
    )
    return f"{scheme}://{host}{path}" + (f"?{urlencode(query)}" if query else "")


def _query(parts) -> dict[str, str]:
    return {name.lower(): value for name, value in parse_qsl(parts.query)}


def source_posting_id(url: str) -> str:
    """``"<system>:<id>"`` if the URL carries a known system's posting ID,
    otherwise ``""``.

    Only patterns whose ID is unmistakable are recognised; anything else is
    left to the canonical URL, which is always a safe identity.
    """
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or not host:
        return ""
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    query = _query(parts)

    def after(marker: str) -> str:
        """The path segment following ``marker``."""
        for index, segment in enumerate(segments[:-1]):
            if segment.lower() == marker:
                return segments[index + 1]
        return ""

    # Greenhouse: its own boards, or a company site embedding one (?gh_jid=).
    if query.get("gh_jid", "").isdigit():
        return f"greenhouse:{query['gh_jid']}"
    if host.endswith("greenhouse.io"):
        if after("jobs").isdigit():
            return f"greenhouse:{after('jobs')}"
        if query.get("token", "").isdigit() and "embed" in segments:
            return f"greenhouse:{query['token']}"
        return ""

    uuid = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    if host == "jobs.lever.co" or host.endswith(".lever.co"):
        if len(segments) >= 2 and re.fullmatch(uuid, segments[1], re.I):
            return f"lever:{segments[1].lower()}"
        return ""
    if host == "jobs.ashbyhq.com":
        if len(segments) >= 2 and re.fullmatch(uuid, segments[1], re.I):
            return f"ashby:{segments[1].lower()}"
        return ""
    if host == "apply.workable.com":
        code = after("j")
        if re.fullmatch(r"[0-9A-Za-z]{6,}", code):
            return f"workable:{code.upper()}"
        return ""
    if host.endswith("smartrecruiters.com"):
        if len(segments) >= 2:
            match = re.match(r"(\d{6,})(?:-|$)", segments[1])
            if match:
                return f"smartrecruiters:{match.group(1)}"
        return ""
    if host.endswith(".myworkdayjobs.com"):
        tenant = host.split(".")[0]
        if "job" in (segment.lower() for segment in segments) and segments:
            match = re.search(r"_((?:JR|R|REQ)[-_]?\d+(?:-\d+)?)$", segments[-1], re.I)
            if match:
                return f"workday:{tenant}:{match.group(1).upper()}"
        return ""
    if host.endswith(".teamtailor.com"):
        match = re.match(r"(\d+)(?:-|$)", after("jobs"))
        if match:
            return f"teamtailor:{host.split('.')[0]}:{match.group(1)}"
        return ""
    if host.endswith(".bamboohr.com"):
        number = after("careers") or after("jobs")
        if number.isdigit():
            return f"bamboohr:{host.split('.')[0]}:{number}"
        if query.get("id", "").isdigit() and segments and segments[-1].lower() == "view.php":
            return f"bamboohr:{host.split('.')[0]}:{query['id']}"
        return ""
    if ".jobs.personio." in f".{host}":
        if after("job").isdigit():
            return f"personio:{host.split('.')[0]}:{after('job')}"
        return ""
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        match = re.search(r"(\d{6,})$", after("view"))
        if "jobs" in segments and match:
            return f"linkedin:{match.group(1)}"
        return ""
    if host == "indeed.com" or host.endswith(".indeed.com"):
        if re.fullmatch(r"[0-9a-f]{16}", query.get("jk", ""), re.I):
            return f"indeed:{query['jk'].lower()}"
        return ""
    return ""


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

def identity_of(*, url: str = "", title: str = "", company: str = "", location: str = "") -> Identity:
    """The identity of a posting with these fields (see the module docstring)."""
    posting_id = source_posting_id(url)
    if posting_id:
        return Identity("id", f"id:{posting_id}")
    canonical = canonical_url(url)
    if canonical:
        return Identity("url", f"url:{canonical}")
    return Identity("text", f"text:{text_key(title, company, location)}")
