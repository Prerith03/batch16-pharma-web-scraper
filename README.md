# batch16-pharma-web-scraper

Scrapes a multi-page HTML drug catalog with BeautifulSoup, normalizes prices and storage tags,
exports a CSV backup and loads PostgreSQL idempotently.

## Setup
1. `pip install -r requirements.txt`
2. Copy `config/settings.example.ini` to `config/settings.ini` and enter real DB credentials.

## Run
```bash
python src/scrape_pharma_catalog.py
```

## HTTP mode (optional)
Set `use_local_files = false` in `config/settings.ini`, start `python -m http.server 8000`
from the repository root in a second terminal, then run the scraper.

## Expected result
5 records in `stg_scraped_drug_catalog` (4 cold-chain, 1 ambient) and `output/scraped_drug_catalog.csv`.
