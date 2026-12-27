"""Daily AI News to Telegram bot.

Fetches the latest AI news from RSS feeds, keeps the newest articles
from the last 36 hours, formats them into a single (or split) Telegram
message and sends it via the Telegram Bot API.

Configuration is read ONLY from environment variables:
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""

import calendar
import html
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import feedparser
import requests
from dateutil import parser as dateutil_parser

FEEDS = [
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "https://www.technologyreview.com/topic/artificial-intelligence/feed/",
    "https://www.artificialintelligence-news.com/feed/",
]

MAX_AGE_HOURS = 36
MAX_ARTICLES = 8
SUMMARY_MAX_CHARS = 240
TELEGRAM_LIMIT = 4096
CHUNK_LIMIT = 4000  # safety margin below Telegram's 4096 limit
USER_AGENT = "DailyAINewsBot/1.0 (+https://github.com)"


def strip_html(text: str) -> str:
    """Remove HTML tags and collapse whitespace; returns plain text."""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def truncate(text: str, max_chars: int) -> str:
    """Truncate to max_chars on a word boundary, with an ellipsis."""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "…"


def entry_datetime(entry):
    """Publication datetime (aware, UTC) of a feed entry, or None."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        try:
            return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
        except Exception:
            pass
    raw = entry.get("published") or entry.get("updated")
    if raw:
        try:
            dt = dateutil_parser.parse(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None
    return None


def fetch_articles(now: datetime):
    """Fetch all feeds; keep fresh, de-duplicated articles, newest first."""
    cutoff = now - timedelta(hours=MAX_AGE_HOURS)
    articles = []

    for url in FEEDS:
        try:
            resp = requests.get(url, timeout=20, headers={"User-Agent": USER_AGENT})
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
        except Exception as exc:  # one broken feed must not stop the others
            print(f"[warn] Failed to fetch feed {url}: {exc}", flush=True)
            continue

        for entry in feed.entries:
            title = strip_html(entry.get("title", ""))
            link = (entry.get("link") or "").strip()
            if not title or not link:
                continue
            published = entry_datetime(entry)
            if published is None or published < cutoff:
                continue
            raw_summary = strip_html(entry.get("summary") or entry.get("description") or "")
            # Drop aggregator boilerplate ("Article URL: ... Comments URL: ... Points: ...")
            for marker in ("Article URL:", "Comments URL:"):
                raw_summary = raw_summary.split(marker)[0].strip()
            summary = truncate(raw_summary, SUMMARY_MAX_CHARS)
            articles.append(
                {"title": title, "link": link, "published": published, "summary": summary}
            )

    # Newest first, then de-duplicate by URL and by normalized title.
    articles.sort(key=lambda a: a["published"], reverse=True)
    seen_links, seen_titles, unique = set(), set(), []
    for art in articles:
        link_key = art["link"].rstrip("/").lower()
        title_key = re.sub(r"\s+", " ", art["title"]).strip().lower()
        if link_key in seen_links or title_key in seen_titles:
            continue
        seen_links.add(link_key)
        seen_titles.add(title_key)
        unique.append(art)

    return unique[:MAX_ARTICLES]


def build_blocks(articles, today_str: str):
    """Return the message as a list of blocks (header block + one per article)."""
    blocks = [f"🤖 <b>Daily AI News — {html.escape(today_str)}</b>\n"]
    for i, art in enumerate(articles, start=1):
        block = f"{i}. <b>{html.escape(art['title'])}</b>\n"
        if art["summary"]:
            block += f"{html.escape(art['summary'])}\n"
        block += f'🔗 <a href="{html.escape(art["link"], quote=True)}">Read more</a>'
        blocks.append(block)
    return blocks


def split_blocks(blocks):
    """Join blocks into chunks that stay under Telegram's length limit."""
    chunks, current = [], ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > CHUNK_LIMIT and current:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def send_telegram(token: str, chat_id: str, text: str) -> bool:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    resp = requests.post(url, json=payload, timeout=20)
    if resp.status_code != 200 or not resp.json().get("ok"):
        # Never print the URL: it contains the bot token.
        print(f"[error] Telegram API HTTP {resp.status_code}: {resp.text[:500]}", flush=True)
        return False
    return True


def load_dotenv() -> None:
    """Load KEY=VALUE pairs from a .env file next to this script (if any).

    Environment variables already set take precedence. This lets you run
    locally with a persistent .env file, while GitHub Actions keeps using
    real environment variables from Secrets.
    """
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main() -> int:
    try:  # Windows consoles default to cp1252, which cannot print emoji/titles
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    load_dotenv()
    dry_run = "--dry-run" in sys.argv
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not dry_run and (not token or not chat_id):
        print("[error] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID secrets are not set.", flush=True)
        print("  -> Locally: create a .env file next to main.py with those two lines, or set them in PowerShell:", flush=True)
        print('     $env:TELEGRAM_BOT_TOKEN = "..."   $env:TELEGRAM_CHAT_ID = "..."', flush=True)
        print("  -> In GitHub: add them under Settings > Secrets and variables > Actions.", flush=True)
        print("  -> Tip: run with --dry-run to test news fetching without sending.", flush=True)
        return 1

    now = datetime.now(timezone.utc)
    articles = fetch_articles(now)
    print(f"[info] Found {len(articles)} article(s) from the last {MAX_AGE_HOURS} hours.", flush=True)

    if articles:
        today_str = now.strftime("%A %d %B %Y")
        messages = split_blocks(build_blocks(articles, today_str))
    else:
        messages = ["No major AI news in the last 24 hours."]

    if dry_run:
        print("\n--- DRY RUN (not sending) ---")
        for msg in messages:
            print(msg)
            print("--- end of message ---")
        print("[ok] Dry run complete: collection works.", flush=True)
        return 0

    sent = 0
    for msg in messages:
        if not send_telegram(token, chat_id, msg):
            print("[error] Failed to send Telegram message. Aborting.", flush=True)
            return 1
        sent += 1

    print(f"[ok] Sent {sent} Telegram message(s) with {len(articles)} article(s).", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
