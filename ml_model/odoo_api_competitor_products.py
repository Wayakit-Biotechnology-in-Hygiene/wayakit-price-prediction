"""Reads the competitor products registered in Odoo (`competitor.product`) into
ml_model/competitor_products_from_odoo.csv.

Only records of the KSA company, or with no company, are read (`company_id`, from
`pi_odoo.get_ksa_company`): the Odoo user also sees the Mexico and Colombia companies (2026-11-29).

Since 2026-12-06 (Mafer: old competitor prices must not count) records dated before `MIN_COMPETITOR_DATE`
are not read; records with no date are still read. Nothing is deleted in Odoo.

Importing this module does not read secrets or connect to Odoo: that happens in `main()`.
`fetch_competitor_products()` takes an `OdooSession` (pi_odoo) so tests can pass a fake `models`.
Any failure (secrets, authentication, query, 0 records, write) exits with code 1.
"""
import argparse
import os
import sys

import pandas as pd

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from log_config import get_logger
from pi_odoo import OdooSession, connect, get_ksa_company
from pi_secrets import get_odoo_credentials

logger = get_logger()

MODEL_NAME = 'competitor.product'
OUTPUT_CSV_FILE = 'ml_model/competitor_products_from_odoo.csv'

FIELDS_TO_GET = [
    'date',
    'product_channel',       # -> 'Channel'
    'classification_id',     # Many2one -> name, used as 'Type of product'
    'product_category',
    'subindustry_id',        # Many2one -> name
    'industry_id',           # Many2one -> name
    'generic_product_type',
    'total_quantity',
    'uom',                   # -> 'Unit of measurement [mL,g,units]'
    'price_unit_sar',
    'company',
    'name',                  # -> 'Product name' (shown in Odoo next to each price suggestion)
    'source',                # -> 'Source' (the store or site)
    'link',                  # -> 'Link'
]

CHANNEL_MAP = {
    'b2b': 'B2B',
    'retail': 'B2C',
    'ecommerce': 'B2C'
}

UOM_MAP = {
    'ml': 'mL',
    'g': 'g',
    'units': 'Units'
}

COLUMN_MAPPING = {
    'date': 'Date',
    'product_channel': 'Channel',
    'classification_id': 'Type of product',
    'product_category': 'Product category',
    'subindustry_id': 'Sub industry',
    'industry_id': 'Industry',
    'generic_product_type': 'Generic product type',
    'total_quantity': 'Total quantity',
    'uom': 'Unit of measurement [mL,g,units]',
    'price_unit_sar': 'Price per unit SAR',
    'company': 'Company',
}

FINAL_COLUMNS_ORDER = [
    'Date', 'Channel', 'Type of product', 'Product category', 'Sub industry',
    'Industry', 'Generic product type', 'Total quantity',
    'Unit of measurement [mL,g,units]', 'Price per unit SAR', 'Company'
]
# Since F7b: the raw `product_channel` code ('retail', 'ecommerce', 'b2b'; '' when empty), kept
# because 'Channel' folds retail and ecommerce into B2C. 'retail' is a price seen in a physical
# store in Saudi Arabia, one of the "Saudi reference" prices of the B2C market ceiling (F7b).
# Last column, so every earlier column keeps its bytes.
SOURCE_CHANNEL_COLUMN = 'Source channel'
# Identity of each competitor row, so Odoo can list the competitors behind a suggestion. Appended
# after `Source channel` so every earlier column keeps its bytes. '' when the record has none.
IDENTITY_COLUMNS = {'name': 'Product name', 'source': 'Source', 'link': 'Link'}


# Competitor prices dated before this day are ignored (Mafer, 2026-12-06: 86 KSA records are from 2020,
# 2 from 2022 and 2023). ISO date, compared by Odoo as a date.
MIN_COMPETITOR_DATE = '2024-01-01'


def build_domain(company_id: int, min_date: str = MIN_COMPETITOR_DATE) -> list:
    """`competitor.product` domain: records of the KSA company or with no company set, dated
    `min_date` or later (records with no date are kept: nothing to judge them by)."""
    return [['company_id', 'in', [company_id, False]],
            '|', ['date', '=', False], ['date', '>=', min_date]]


def fetch_competitor_products(session: OdooSession, company_id: int, min_date: str = MIN_COMPETITOR_DATE) -> list:
    """Reads the KSA company's `competitor.product` records dated `min_date` or later (one `search_read` call)."""
    logger.info(f"Searching records in Odoo model '{MODEL_NAME}' of company id {company_id} "
                f"dated {min_date} or later...")
    records = session.execute(MODEL_NAME, 'search_read', build_domain(company_id, min_date), fields=FIELDS_TO_GET)
    logger.info(f"{len(records)} competitor products found.")
    return records


def records_to_dataframe(records: list) -> pd.DataFrame:
    """Turns `competitor.product` records into the CSV layout. Pure: no I/O.

    Many2one fields (`[id, 'name']`) keep only the name; channel and unit codes are mapped
    to their labels ('Unknown' when not recognized); the date becomes DD/MM/YYYY. The raw
    channel code is kept in `Source channel` (F7b); after it come the competitor's `Product name`,
    `Source` and `Link`.
    """
    df = pd.DataFrame(records)

    for col in ('classification_id', 'subindustry_id', 'industry_id'):
        if col in df.columns:
            df[col] = df[col].apply(lambda x: x[1] if isinstance(x, list) and len(x) == 2 else None)
    if 'product_channel' in df.columns:
        raw_channel = df['product_channel']
        df['product_channel'] = raw_channel.map(CHANNEL_MAP).fillna('Unknown')
    else:
        raw_channel = pd.Series([None] * len(df), index=df.index)
    if 'uom' in df.columns:
        df['uom'] = df['uom'].map(UOM_MAP).fillna('Unknown')

    df_renamed = df.rename(columns=COLUMN_MAPPING)
    for col in FINAL_COLUMNS_ORDER:
        if col not in df_renamed.columns:
            logger.warning(f"Column '{col}' not found in fetched data. Adding it as empty.")
            df_renamed[col] = None

    df_final = df_renamed[FINAL_COLUMNS_ORDER].copy()
    df_final['Date'] = pd.to_datetime(df_final['Date']).dt.strftime('%d/%m/%Y')
    df_final[SOURCE_CHANNEL_COLUMN] = [
        str(v).strip().lower() if isinstance(v, str) else '' for v in raw_channel]
    for field, column in IDENTITY_COLUMNS.items():
        raw = df[field] if field in df.columns else pd.Series([None] * len(df), index=df.index)
        df_final[column] = [v.strip() if isinstance(v, str) else '' for v in raw]
    return df_final


def main(argv=None, session: OdooSession = None) -> int:
    parser = argparse.ArgumentParser(description="Reads the competitor products registered in Odoo.")
    parser.add_argument('--output', default=OUTPUT_CSV_FILE, help=f"Output CSV (default: {OUTPUT_CSV_FILE})")
    args = parser.parse_args(argv)

    if session is None:
        session = connect(get_odoo_credentials())

    company_id, company_name = get_ksa_company(session)
    logger.info(f"Odoo company: '{company_name}' (id {company_id}), the KSA company (SAR).")
    records = fetch_competitor_products(session, company_id)
    if not records:
        # Without records the previous CSV would stay in place and 1a would use stale data.
        logger.error(f"No records found in '{MODEL_NAME}'. Aborting.")
        return 1

    df_final = records_to_dataframe(records)
    df_final.to_csv(args.output, index=False, encoding='utf-8-sig')
    logger.info(f"File '{args.output}' created with {len(df_final)} competitor products.")
    logger.info(f"Preview of the first 5 rows:\n{df_final.head()}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        logger.exception(f"CRITICAL ERROR while reading '{MODEL_NAME}' from Odoo.")
        sys.exit(1)
