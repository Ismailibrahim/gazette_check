#!/usr/bin/env python3
"""Robust Gazette scraper & notifier.

Features:
- Structured logging with timestamps.
- Config via environment variables (optionally loaded from a .env file).
- Persistent state (JSON) to remember already‑seen URLs across restarts.
- HTTP retries with exponential back‑off.
- Graceful error handling for network, email, and Telegram failures.
- Flexible scheduling:
    * `--frequency 30m` (default) – every 30 minutes.
    * `--frequency 2h` – every 2 hours.
    * `--frequency daily --time HH:MM` – once per day at the given time.
- Optional `--start-date YYYY-MM-DD` to postpone notifications until that date.
"""

import argparse
import json
import logging
import os
import sys
import time
import datetime
from pathlib import Path
from typing import List, Set

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from telegram import Bot
import smtplib
from email.message import EmailMessage

# Load .env if present (development convenience)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Required environment variables
# ---------------------------------------------------------------------------
REQUIRED_ENV = ["GAZETTE_URL", "BOT_TOKEN", "CHAT_ID", "GMAIL_USER", "GMAIL_PASS"]
missing = [var for var in REQUIRED_ENV if not os.getenv(var)]
if missing:
    sys.stderr.write(f"Missing required environment variables: {', '.join(missing)}\n")
    sys.exit(1)

GAZETTE_URL = os.getenv("GAZETTE_URL")
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = int(os.getenv("CHAT_ID"))
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_USER = os.getenv("GMAIL_USER")
SMTP_PASS = os.getenv("GMAIL_PASS")

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
parser = argparse.ArgumentParser(description="Gazette scraper & notifier")
parser.add_argument(
    "--frequency",
    choices=["30m", "1h", "2h", "daily"],
    default="30m",
    help="Polling frequency: 30m (default), 1h, 2h, or daily (requires --time).",
)
parser.add_argument(
    "--time",
    type=str,
    help="Time of day for daily schedule in HH:MM (24‑hour). Required when --frequency is 'daily'.",
)
parser.add_argument(
    "--log-level",
    default="INFO",
    choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    help="Logging verbosity.",
)
parser.add_argument(
    "--state-file",
    default="state.json",
    help="Path to JSON file storing seen URLs.",
)
parser.add_argument(
    "--start-date",
    type=str,
    help="Start date (YYYY-MM-DD). Script will wait until this date before sending notifications.",
)
args = parser.parse_args()

# Validate daily schedule arguments
if args.frequency == "daily" and not args.time:
    parser.error("--time is required when --frequency is 'daily'.")

# ---------------------------------------------------------------------------
# Logging configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=getattr(logging, args.log_level.upper()),
    format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Parse optional start date
# ---------------------------------------------------------------------------
start_datetime = None
if args.start_date:
    try:
        start_datetime = datetime.datetime.fromisoformat(args.start_date)
        logger.info("Start date set to %s", args.start_date)
    except ValueError:
        logger.error("Invalid --start-date format. Use YYYY-MM-DD.")
        sys.exit(1)

# ---------------------------------------------------------------------------
# Persistent state handling
# ---------------------------------------------------------------------------
state_path = Path(args.state_file)
if state_path.is_file():
    try:
        known_urls: Set[str] = set(json.loads(state_path.read_text()))
        logger.debug("Loaded %d previously seen URLs from %s", len(known_urls), state_path)
    except Exception as exc:
        logger.error("Failed to read state file %s: %s", state_path, exc)
        known_urls = set()
else:
    known_urls = set()

def save_state() -> None:
    try:
        state_path.write_text(json.dumps(list(known_urls)))
        logger.debug("Saved %d URLs to %s", len(known_urls), state_path)
    except Exception as exc:
        logger.error("Could not write state file %s: %s", state_path, exc)

# ---------------------------------------------------------------------------
# HTTP session with retries
# ---------------------------------------------------------------------------
retry_strategy = Retry(
    total=5,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
    method_whitelist=["GET"],
)
adapter = HTTPAdapter(max_retries=retry_strategy)
http = requests.Session()
http.mount("https://", adapter)
http.mount("http://", adapter)

# ---------------------------------------------------------------------------
# Notification helpers
# ---------------------------------------------------------------------------
bot = Bot(token=BOT_TOKEN)

def send_email(url: str) -> None:
    msg = EmailMessage()
    msg["From"] = SMTP_USER
    msg["To"] = "iibrahim@hospitalitytechnology.com.mv"
    msg["Cc"] = "issey@outlook.com"
    msg["Subject"] = "New iulaan listing"
    msg.set_content(f"new iulaan: {url}")
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp:
            smtp.starttls()
            smtp.login(SMTP_USER, SMTP_PASS)
            smtp.send_message(msg)
        logger.info("Email sent for %s", url)
    except Exception as exc:
        logger.error("Failed to send email for %s: %s", url, exc)

def send_telegram(url: str) -> None:
    try:
        bot.send_message(chat_id=CHAT_ID, text=f"new iulaan: {url}")
        logger.info("Telegram message sent for %s", url)
    except Exception as exc:
        logger.error("Failed to send Telegram for %s: %s", url, exc)

def notify(url: str) -> None:
    send_email(url)
    send_telegram(url)

# ---------------------------------------------------------------------------
# Scraping logic
# ---------------------------------------------------------------------------
def fetch_listings() -> List[str]:
    try:
        response = http.get(GAZETTE_URL, timeout=30)
        response.raise_for_status()
    except Exception as exc:
        logger.error("HTTP request failed: %s", exc)
        return []
    soup = BeautifulSoup(response.text, "html.parser")
    elements = soup.select(".col-md-9 .items .iulaan-title")
    urls = [el.get("href", "").strip() for el in elements if el.get("href")]
    logger.debug("Found %d URLs on the page", len(urls))
    return urls

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main() -> None:
    # Determine base poll interval (seconds) for non‑daily modes
    if args.frequency == "30m":
        poll_seconds = 30 * 60
    elif args.frequency == "1h":
        poll_seconds = 60 * 60
    elif args.frequency == "2h":
        poll_seconds = 2 * 60 * 60
    else:
        poll_seconds = None  # daily – computed each loop

    # Handle optional start date
    if start_datetime:
        now = datetime.datetime.now()
        if now < start_datetime:
            wait = (start_datetime - now).total_seconds()
            logger.info("Waiting %d seconds until start date %s", int(wait), args.start_date)
            time.sleep(wait)
            logger.info("Start date reached – proceeding.")
        else:
            logger.info("Start date %s already passed – proceeding immediately.", args.start_date)

    # Daily schedule initial wait (if applicable)
    if args.frequency == "daily":
        hour, minute = map(int, args.time.split(":"))
        now = datetime.datetime.now()
        next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= next_run:
            next_run += datetime.timedelta(days=1)
        wait = (next_run - now).total_seconds()
        logger.info("Waiting %d seconds until first daily run at %s", int(wait), args.time)
        time.sleep(wait)
        logger.info("Daily scheduled time reached – starting loop.")

    first_run = True
    while True:
        listings = fetch_listings()
        os.system("clear")
        for url in listings:
            print(url)
            if not first_run and url not in known_urls:
                logger.info("New listing detected: %s", url)
                notify(url)
            known_urls.add(url)
        save_state()
        first_run = False
        # Sleep according to schedule
        if args.frequency == "daily":
            # Compute next day's run time
            hour, minute = map(int, args.time.split(":"))
            now = datetime.datetime.now()
            next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + datetime.timedelta(days=1)
            wait = (next_run - now).total_seconds()
            logger.debug("Sleeping %d seconds until next daily run", int(wait))
            time.sleep(wait)
        else:
            logger.debug("Sleeping for %d seconds", poll_seconds)
            time.sleep(poll_seconds)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Interrupted by user – exiting")
        save_state()
    except Exception as exc:
        logger.exception("Unexpected error: %s", exc)
        save_state()
        sys.exit(1)
