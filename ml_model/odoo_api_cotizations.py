"""Reads confirmed Wayakit sales (`sale.order.line`) from Odoo into ml_model/wayakit_cotizations.csv.

The window is the last 12 months up to the run date (UTC), computed by `sales_window()`;
before F2 it was fixed to 2025 and 2026 sales never reached training (C12). Only lines of the
KSA company are read (`company_id`, from `pi_odoo.get_ksa_company`): the Odoo user also sees the
Mexico and Colombia companies, whose prices are not in SAR (2026-11-29).

Since 2026-12-06 each line also carries `Order_date` (the date of its `sale.order`, `date_order`,
read in a second call: `sale.order.line` has no date field), so training can give old quotes less
weight (`2_train_models.py`, `quote_recency_weights`).

Importing this module does not read secrets or connect to Odoo: that happens in `main()`.
`fetch_sale_lines()` takes an `OdooSession` (pi_odoo) so tests can pass a fake `models`.
Any failure, including 0 sale lines in the window, exits with code 1.
"""
import argparse
import calendar
import os
import sys
from datetime import date, datetime, timezone

import pandas as pd

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from log_config import get_logger
from pi_odoo import OdooSession, connect, get_ksa_company
from pi_secrets import get_odoo_credentials

logger = get_logger()

OUTPUT_CSV_FILE = 'ml_model/wayakit_cotizations.csv'
MODEL_NAME = 'sale.order.line'
ODOO_DATETIME_FORMAT = '%Y-%m-%d %H:%M:%S'
WINDOW_MONTHS = 12

FIELDS_TO_GET = [
    'name',
    'product_uom_qty',
    'price_subtotal',
    'order_id',
]
ORDER_MODEL = 'sale.order'
ORDER_DATE_FIELD = 'date_order'
ORDER_READ_CHUNK = 500  # ids per `read` call

FINAL_COLUMNS = [
    'Product_ID',
    'Description',
    'approved_quote_price',
    'Order_date',  # YYYY-MM-DD (UTC) of the order; last so earlier columns keep their bytes
]


def _months_back(d: date, months: int) -> date:
    """Same day `months` calendar months earlier; clamped to the last day of a shorter month
    (e.g. 2028-02-29 minus 12 months is 2027-02-28)."""
    year, month0 = divmod(d.year * 12 + (d.month - 1) - months, 12)
    month = month0 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def sales_window(today) -> tuple:
    """Returns `(start, end)` Odoo datetime strings for the last 12 months up to `today`.

    Pure: `today` is injected (a `date` or `datetime`; only the date part is used).
    `start` is the same calendar day 12 months earlier at 00:00:00 and `end` is `today` at
    23:59:59, so both the first and the last day are included.
    """
    if isinstance(today, datetime):
        today = today.date()
    start = datetime.combine(_months_back(today, WINDOW_MONTHS), datetime.min.time())
    end = datetime.combine(today, datetime.max.time().replace(microsecond=0))
    return start.strftime(ODOO_DATETIME_FORMAT), end.strftime(ODOO_DATETIME_FORMAT)


def build_domain(start: str, end: str, company_id: int) -> list:
    """`sale.order.line` domain: confirmed orders of the KSA company, positive lines, `[FP-...]`
    products, in window."""
    return [
        ['company_id', '=', company_id],
        ['order_id.state', '=', 'sale'],
        ['product_uom_qty', '>', 0],
        ['price_subtotal', '>', 0],
        ['name', 'like', '[FP-%'],
        ['order_id.date_order', '>=', start],
        ['order_id.date_order', '<=', end],
    ]


def fetch_sale_lines(session: OdooSession, start: str, end: str, company_id: int) -> list:
    """Reads the KSA company's sale lines of the window (one `search_read` call)."""
    logger.info(f"Searching records in '{MODEL_NAME}' of company id {company_id} from {start} to {end} (UTC)...")
    records = session.execute(MODEL_NAME, 'search_read', build_domain(start, end, company_id),
                              fields=FIELDS_TO_GET)
    logger.info(f"Found {len(records)} order lines matching the format.")
    return records


def _order_id(record) -> int:
    """The `sale.order` id of a line (`order_id` is `[id, name]` in XML-RPC reads)."""
    value = record.get('order_id')
    if isinstance(value, (list, tuple)) and value:
        value = value[0]
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"Sale line {record.get('id')} has no order_id.")
    return value


def fetch_order_dates(session: OdooSession, records: list) -> dict:
    """`{order id: 'YYYY-MM-DD'}` for the orders of `records` (`sale.order.date_order`, UTC).

    One `read` per ORDER_READ_CHUNK ids. An order that is not returned or has no date is an
    error: a quote without a date cannot be weighted.
    """
    order_ids = sorted({_order_id(r) for r in records})
    dates = {}
    for i in range(0, len(order_ids), ORDER_READ_CHUNK):
        chunk = order_ids[i:i + ORDER_READ_CHUNK]
        for order in session.execute(ORDER_MODEL, 'read', chunk, fields=[ORDER_DATE_FIELD]):
            value = order.get(ORDER_DATE_FIELD)
            if value:
                dates[order['id']] = str(value)[:10]
    missing = [o for o in order_ids if o not in dates]
    if missing:
        raise ValueError(f"{len(missing)} sale order(s) without {ORDER_DATE_FIELD} (e.g. id {missing[0]}).")
    logger.info(f"Read the date of {len(dates)} sale orders.")
    return dates


def records_to_dataframe(records: list, order_dates: dict) -> pd.DataFrame:
    """Sale lines -> `Product_ID, Description, approved_quote_price, Order_date`. Pure: no I/O.

    `Product_ID` is the code in brackets at the start of the line description; the price is
    `price_subtotal / product_uom_qty`; `Order_date` comes from `order_dates` (`fetch_order_dates`).
    """
    df = pd.DataFrame(records).rename(columns={
        'name': 'Description',
        'product_uom_qty': 'Quantity',
        'price_subtotal': 'Subtotal'
    })
    df['Product_ID'] = df['Description'].str.extract(r'\[(.*?)\]')
    df['Description'] = df['Description'].str.replace(r'\[.*?\]\s*', '', regex=True)
    df['approved_quote_price'] = df['Subtotal'] / df['Quantity']
    df['Order_date'] = [order_dates[_order_id(r)] for r in records]
    return df[FINAL_COLUMNS]


def main(argv=None, session: OdooSession = None, today=None) -> int:
    parser = argparse.ArgumentParser(description="Reads the last 12 months of Wayakit sales from Odoo.")
    parser.add_argument('--output', default=OUTPUT_CSV_FILE, help=f"Output CSV (default: {OUTPUT_CSV_FILE})")
    args = parser.parse_args(argv)

    start, end = sales_window(today or datetime.now(timezone.utc).date())

    if session is None:
        session = connect(get_odoo_credentials())

    company_id, company_name = get_ksa_company(session)
    logger.info(f"Odoo company: '{company_name}' (id {company_id}), the KSA company (SAR).")
    records = fetch_sale_lines(session, start, end, company_id)
    if not records:
        # 12 months without a single sale means a broken query or the wrong database, not a
        # quiet month; training on the previous CSV would hide it.
        logger.error(f"No sale lines found in '{MODEL_NAME}' between {start} and {end}. Aborting.")
        return 1

    df_to_export = records_to_dataframe(records, fetch_order_dates(session, records))
    df_to_export.to_csv(args.output, index=False, encoding='utf-8-sig')
    logger.info(f"File '{args.output}' created with {len(df_to_export)} lines.")
    logger.info(f"Preview of the first 5 rows:\n{df_to_export.head()}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        logger.exception("CRITICAL ERROR while reading sales from Odoo.")
        sys.exit(1)
