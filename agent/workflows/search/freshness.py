"""Use known publication dates when the query asks for timely information."""

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
IMMEDIATE = re.compile(
    r"实时|今日|今天|此刻|\btoday\b|\bright now\b|\blive (?:updates|results|rankings?)\b", re.I
)
RECENT = re.compile(r"最新|近期|最近|近况|新发表|\blatest\b|\brecent\b|\bnewly published\b", re.I)
NEWS = re.compile(r"新闻|热搜|热榜|快讯|时事|通报|\bnews\b|\bheadlines?\b|\btrending\b", re.I)
RESEARCH = re.compile(r"研究|论文|预印本|综述|\bresearch\b|\bpreprints?\b|\bpapers?\b|\bstud(?:y|ies)\b", re.I)
DATE = re.compile(r"(?<!\d)(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})(?!\d)")


def _date(match: re.Match) -> date | None:
    try:
        return date(*map(int, match.groups()))
    except ValueError:
        return None


def freshness_window(query: str, today: date) -> tuple[date, date] | None:
    dates = [value for match in DATE.finditer(query) if (value := _date(match)) is not None]
    immediate, recent = bool(IMMEDIATE.search(query)), bool(RECENT.search(query))
    if NEWS.search(query) and (immediate or recent or dates):
        days = 1 if immediate else 7 if recent else 0
    elif RESEARCH.search(query) and (immediate or recent):
        days = 365
    else:
        return None
    end = max(dates, default=today)
    return end - timedelta(days=days), end


def publication_date(row: dict) -> date | None:
    value = row.get("date")
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            timestamp = None
        if timestamp is not None and timestamp.tzinfo is not None:
            return timestamp.astimezone(BEIJING).date()
        match = DATE.match(value)
        if match:
            return _date(match)
    match = DATE.search(row["url"].split("?", 1)[0])
    return _date(match) if match else None


def freshness_order(row: dict, window: tuple[date, date]) -> int:
    published = publication_date(row)
    if published is None:
        return 1
    return 0 if window[0] <= published <= window[1] else 2
