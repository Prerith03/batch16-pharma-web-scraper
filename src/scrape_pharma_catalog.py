##############################################################################
# Script_name: scrape_pharma_catalog.py
#
# Objective: This script is designed to scrape a multi-page HTML specialty
# drug wholesale catalog, either from local files or over HTTP. It extracts
# product cards with BeautifulSoup, normalizes prices and storage tags,
# handles missing HTML elements safely, exports a CSV backup and loads the
# catalog idempotently into PostgreSQL.
#
# Created by: Prerith M Philipose
#
# Created on: 21-12-2026
#
# Modified by: Prerith M Philipose
#
# Modified on: 21-12-2026
#
##############################################################################

# PSEUDOCODE:
# 1. Read database credentials, scraping settings and file paths from the INI configuration file.
# 2. Set up logging to the terminal and log file, connect to PostgreSQL and create the catalog table.
# 3. For each configured page, read the HTML from disk or fetch it over HTTP with a timeout and status check.
# 4. Parse each drug card with BeautifulSoup, using defensive lookups so missing tags get default values.
# 5. Normalize values: uppercase SKU and stock status, strip currency symbols from the price, detect cold-chain storage.
# 6. Build a DataFrame, drop duplicate SKUs (keep first) and export the CSV backup.
# 7. In one transaction: truncate the catalog table and load the records.
# 8. Log a summary of pages parsed, records loaded and cold-chain items.

import configparser
import logging
import re
import sys
from pathlib import Path
from datetime import datetime

import pandas as pd
import requests
from bs4 import BeautifulSoup
from sqlalchemy import URL, create_engine, text

# ----------------------------------------------------------------------
# PART A: Configuration, logging, schema verification
# ----------------------------------------------------------------------

# Project root = parent of src/, so the script runs from any folder
BASE_DIR = Path(__file__).resolve().parent.parent

config = configparser.ConfigParser()
config.read(BASE_DIR / "config" / "settings.ini")

db = config["database"]
scraping = config["scraping"]
paths = config["paths"]

BASE_URL = scraping["base_url"].rstrip("/")
USE_LOCAL_FILES = scraping.getboolean("use_local_files")
LOCAL_HTML_DIR = BASE_DIR / scraping["local_html_dir"]
PAGE_FILES = [name.strip() for name in scraping["page_files"].split(",") if name.strip()]
REQUEST_TIMEOUT_SEC = scraping.getfloat("request_timeout_sec")

SQL_INIT_FILE = BASE_DIR / paths["sql_init_file"]
OUTPUT_CSV = BASE_DIR / paths["output_csv"]
LOG_FILE = BASE_DIR / paths["log_file"]
# One extra log file per run: web_scraper_20261221_113846.log
RUN_TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
LOG_FILE = BASE_DIR / paths["log_file"]
LOG_FILE = LOG_FILE.with_name(f"{LOG_FILE.stem}_{datetime.now():%Y%m%d_%H%M%S}{LOG_FILE.suffix}")
# Create the log and output folders before they are used
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
OUTPUT_CSV.parent.mkdir(parents=True, exist_ok=True)

# Log to console and file (no print statements)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE),
    ],
)
log = logging.getLogger(__name__)

# URL.create handles special characters (like @) in the password safely
engine = create_engine(URL.create(
    "postgresql+psycopg2",
    username=db["user"],
    password=db["password"],
    host=db["host"],
    port=int(db["port"]),
    database=db["dbname"],
))

COLUMNS = [
    "sku_code", "drug_name", "therapeutic_area", "dosage_form", "unit_price_usd",
    "requires_cold_chain", "stock_status", "manufacturer", "source_page",
]


def init_schema() -> None:
    """Run the DDL script so the catalog table exists before processing."""
    ddl = SQL_INIT_FILE.read_text()
    with engine.begin() as conn:
        conn.exec_driver_sql(ddl)
    log.info("Database schema verified/created from %s", SQL_INIT_FILE.name)


# ----------------------------------------------------------------------
# PART B: Multi-page HTML fetching
# ----------------------------------------------------------------------

def fetch_page(filename: str):
    """Return the raw HTML of one page, or None if it cannot be retrieved."""
    if USE_LOCAL_FILES:
        path = LOCAL_HTML_DIR / filename
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            log.error("Local HTML file not found: %s", path)
            return None

    url = f"{BASE_URL}/{filename}"
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SEC)
        response.raise_for_status()  # raises on 404, 500 and other non-200 codes
        response.encoding = "utf-8"  # avoid garbled characters such as the degree sign
        return response.text
    except requests.RequestException as err:
        log.error("HTTP request failed for %s: %s", url, err)
        return None


# ----------------------------------------------------------------------
# PART C: DOM parsing, cleansing and normalization
# ----------------------------------------------------------------------

def get_text(card, tag: str, css_class: str, default: str = "") -> str:
    """Return the trimmed text of a child tag, or the default if the tag is absent."""
    element = card.find(tag, class_=css_class)
    return element.get_text(strip=True) if element else default


def parse_price(raw_price: str):
    """Strip $ and thousands commas, then return a two-decimal float (None if unusable)."""
    cleaned = re.sub(r"[^0-9.]", "", raw_price)
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def parse_page(html: str, page_name: str) -> list:
    """Extract one record per div.drug-card from a page."""
    soup = BeautifulSoup(html, "html.parser")
    records = []

    for card in soup.select("div.drug-card"):
        # Attribute on the card tag itself, so use .get()
        sku_code = (card.get("data-sku") or "").strip().upper()
        drug_name = get_text(card, "h2", "drug-name")
        unit_price = parse_price(get_text(card, "span", "unit-price"))

        # SKU is the primary key, and name and price are required
        if not sku_code or not drug_name or unit_price is None:
            log.warning("Skipping incomplete card on %s: sku=%r name=%r", page_name, sku_code, drug_name)
            continue

        storage_text = get_text(card, "span", "storage-tag")

        records.append({
            "sku_code": sku_code,
            "drug_name": drug_name,
            "therapeutic_area": get_text(card, "span", "therapeutic-area") or "UNKNOWN",
            "dosage_form": get_text(card, "span", "dosage-form") or "UNKNOWN",
            "unit_price_usd": unit_price,
            "requires_cold_chain": "cold-chain" in storage_text.lower(),
            "stock_status": (get_text(card, "span", "stock-status") or "UNKNOWN").upper(),
            # Optional tag: a missing manufacturer becomes "UNKNOWN", with no AttributeError
            "manufacturer": get_text(card, "span", "manufacturer") or "UNKNOWN",
            "source_page": page_name,
        })

    log.info("Parsed %d drug card(s) from %s", len(records), page_name)
    return records


# ----------------------------------------------------------------------
# PART D: CSV backup and idempotent load
# ----------------------------------------------------------------------

def persist(df: pd.DataFrame) -> None:
    """Truncate and reload the catalog table inside ONE transaction."""
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE stg_scraped_drug_catalog"))
        df.to_sql("stg_scraped_drug_catalog", con=conn, if_exists="append", index=False)


def main() -> int:
    log.info("Step 1/5: Initialize database schema")
    init_schema()

    log.info("Step 2/5: Fetch and parse %d page(s) (use_local_files=%s)", len(PAGE_FILES), USE_LOCAL_FILES)
    all_records = []
    pages_parsed = 0
    for page_name in PAGE_FILES:
        html = fetch_page(page_name)
        if html is None:
            continue  # already logged; keep going with the remaining pages
        all_records.extend(parse_page(html, page_name))
        pages_parsed += 1

    if not all_records:
        # Do not truncate the table when there is nothing to load
        log.warning("No records extracted; table and CSV left unchanged")
        return 1

    log.info("Step 3/5: Build DataFrame and remove duplicate SKUs")
    df = pd.DataFrame(all_records, columns=COLUMNS)
    before = len(df)
    df = df.drop_duplicates(subset=["sku_code"], keep="first").reset_index(drop=True)
    log.info("Removed %d duplicate SKU row(s)", before - len(df))

    log.info("Step 4/5: Export CSV backup to %s", OUTPUT_CSV.name)
    df.to_csv(OUTPUT_CSV, index=False)

    log.info("Step 5/5: Load catalog into stg_scraped_drug_catalog")
    persist(df)

    cold_chain_items = int(df["requires_cold_chain"].sum())
    log.info(
        "Summary: %d HTML file(s) parsed, %d catalog record(s) loaded, %d cold-chain item(s)",
        pages_parsed, len(df), cold_chain_items,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("Web scraper failed")
        sys.exit(1)