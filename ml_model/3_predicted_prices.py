import argparse
import math
import re

import pandas as pd
import numpy as np
import joblib
import os
import sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from log_config import get_logger

logger = get_logger()

# Pricing rules (F7a; docs/plan.md and docs/decisions.md, 2026-11-24).
# The final price is never below cost / (1 - MIN_MARGIN), rounded up to the cent: a margin of at least
# MIN_MARGIN on the PRICE (price - cost) / price. Same test as the Odoo module (`product.master`,
# `_get_ai_suggestion`: `1 - cost / price < 0.30` rejects the suggestion and the whole family falls back
# to cost-plus). Until 2026-12-06 the floor was cost x 1.30 (a 30 % markup, 23 % margin), so every price
# between the two was rejected by Odoo (docs/decisions.md, 2026-12-06).
MIN_MARGIN = 0.30
# Expected cost increase (Mafer and Luisa, 2026-12-08: 5 % in every subindustry, from the "KSA cost
# increase by category" sheet): the margin floor is computed on cost x (1 + COST_INCREASE), so a price
# keeps its 30 % margin once the cost rises. Only the floor uses it: the report's `cost_per_unit`,
# its margin and the holds keep Odoo's cost (`floor_cost`).
COST_INCREASE = 0.05
MIN_COMPETITORS_FOR_CLAMP = 3  # with 1-2 rows the range collapses to a point and forces absurd prices
SIZE_MATCH_RATIO = 2.0         # "similar size": from size / 2 to size x 2
MIN_SIZE_MATCHES = 3           # fewer similar-size rows -> the band uses every row of the type
# F7b (Mafer, 2026-11-24): for a B2C SKU, the ceiling comes from the Saudi reference prices of its
# type (Odoo retail, scraped 'local' origin) when there are at least this many; the floor and the
# model keep using every competitor row. B2B SKUs are not affected.
MIN_REFERENCE_ROWS = 3
CEILING_QUANTILE = 0.75        # the ceiling is the p75 per liter / per piece x the SKU's size
# Ceiling per channel (Mafer, 2026-12-06, decision card "B2C p75, B2B p60"): the uploaded price is
# Odoo's Spark tier (the top of the ladder) and in B2B the lower tiers drop 10 to 25 margin points
# from it, so a p60 Spark keeps the large B2B customers under the market median. B2C keeps the p75
# (of the Saudi reference prices when there are enough, F7b). Any other channel: CEILING_QUANTILE.
# The band key and report column keep the name `p75` / `market_p75_found`: they hold the channel's
# ceiling, and `ceiling_quantile` in the report says which quantile it is.
CEILING_QUANTILE_BY_CHANNEL = {'B2C': 0.75, 'B2B': 0.60}
# Ceiling per subindustry, before the channel's (Mafer, 2026-12-08): Facilities management, a B2B
# subindustry, goes back to the p75. It is the only B2B subindustry with enough approved quotes to
# judge (28 SKUs on the 2026-11-29 data): with the p60 its Spark tier was under what the customer
# had already paid in 17 of them, and still is in 16 with the p75. Exact subindustry name.
CEILING_QUANTILE_BY_SUBINDUSTRY = {'Facilities management': 0.75}
# Size adjustment of the ceiling (Mafer, 2026-11-25: small bottles): only rows LARGER than the SKU
# are adjusted, up to the SKU's size, and a row counts as at most 4x larger, so the curve is never
# extrapolated far. Rows smaller than the SKU are taken as they are: adjusting them down too
# (Nov 25 data) cut 4-20 L SKUs with an unchanged market by up to 56 %; the stability brake bounds
# those instead.
SIZE_ADJUST_MAX_RATIO = 4.0
# Audit 2026-11-26 (Mafer): these subindustries' model-only prices (low_confidence) are held, not
# uploaded: Aviation has no market reference at all, and its model prices reached 5-20x cost.
HOLD_LOW_CONFIDENCE_SUBINDUSTRIES = ('Aviation',)
# New B2C subindustries without Wayakit sales (Mafer, 2026-12-08): the model, trained mostly on our
# quotes, prices them at the market's cheapest row, so with 3 or more market rows their price per unit
# is at least the band median (still at most the ceiling; never for a size above the market).
MEDIAN_TARGET_SUBINDUSTRIES = ('Babies', 'Sports')
# ...except these, where Mafer judged the median too expensive (2026-12-08): a type, or (type, liters).
MEDIAN_TARGET_EXCLUDED = (
    'SP2-Shoe and gear odor eliminator spray',
    'SP4-Yoga mat disinfectant spray',
    ('B1-Baby surface disinfectant spray', 0.7),
)
# Subindustries sold B2C: same list as 2_train_models.py and scraper/main.py (Babies since 2026-12-06,
# Sports since 2026-12-07).
B2C_SUBINDUSTRIES = ['Home', 'Automotive', 'Pets', 'Babies', 'Sports']
# A refill: Odoo product.master `type` 'refill' (CSV column `Packaging_type`, since 2026-12-07), or the
# word "refill" in the name (about 30 refills in Odoo are typed 'new' or have no type).
_REFILL_RE = re.compile(r"\brefill\b", re.I)
# A liquid size written in a product name, "[700 mL Jasmine]", "[4 L]".
_NAME_SIZE_RE = re.compile(r"\[\s*(\d+(?:[.,]\d+)?)\s*(ml|l)\b", re.I)
CAT_FEATURES = ['type_of_product', 'subindustry', 'channel', 'generic_product_type', 'industry', 'company']
MODEL_DIR = 'ml_model/trained_models'
# Saved by 2_train_models.py (ELASTICITY_FILE there): price per liter ~ size ** b.
ELASTICITY_FILE = 'vol_size_elasticity.joblib'
ELASTICITY_BOUNDS = (-1.0, -0.3)  # as clipped by 2_train_models.py (ELASTICITY_BOUNDS there)
# Stability brake (Mafer, 2026-11-25): with the same market as the previous run, the model may
# move a price at most this much against the previous run's price.
STABILITY_LIMIT = 0.15
MARKET_CHANGE_TOLERANCE = 0.005  # market_*_found within 0.5 % counts as unchanged
# The report of the last real upload to Odoo, copied there by odoo_api_price_suggestion.py
# (LAST_UPLOADED_REPORT there), relative to the log and state folder.
LAST_UPLOADED_REPORT = os.path.join('state', 'last_uploaded_prediction_report.csv')
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def log_dir(environ=os.environ, project_dir: str = PROJECT_DIR) -> str:
    """The single log and state folder: PI_LOG_DIR if set and non-empty, else <project>/../logs
    (same rule as log_config.LOG_DIR and odoo_api_price_suggestion.log_dir)."""
    return os.path.abspath(environ.get('PI_LOG_DIR') or os.path.join(project_dir, '..', 'logs'))


def load_size_elasticity(model_dir=MODEL_DIR):
    """The price per liter vs size elasticities saved by 2_train_models.py, as {channel: b} with
    '' for the pooled one (a bare float, as first saved, is the pooled one), or None for artifacts
    trained before they existed (then the band keeps the all-sizes p75, as before)."""
    path = os.path.join(model_dir, ELASTICITY_FILE)
    if not os.path.exists(path):
        logger.warning(f"'{path}' not found (models trained before 2026-11-25): no size-adjusted ceiling.")
        return None
    saved = joblib.load(path)
    elasticities = {str(k): float(v) for k, v in saved.items()} if isinstance(saved, dict) else {'': float(saved)}
    if '' not in elasticities or not all(math.isfinite(b) for b in elasticities.values()):
        raise ValueError(f"'{path}' holds an invalid elasticity: {saved!r}")
    low, high = ELASTICITY_BOUNDS
    outside = {k or 'pooled': b for k, b in elasticities.items() if not low <= b <= high}
    if outside:
        # A b of 0 or more would adjust larger rows DOWN, so the ceiling could fall below the
        # band minimum; 2_train_models.py clips b to this range (ELASTICITY_BOUNDS there).
        raise ValueError(f"'{path}' holds an elasticity outside [{low}, {high}]: {outside!r}")
    logger.info("Price per liter vs size elasticity: "
                + ", ".join(f"{k or 'pooled'} {b:.3f}" for k, b in sorted(elasticities.items())))
    return elasticities


def elasticity_for(elasticities, channel):
    """The SKU's channel's elasticity, else the pooled one; None without elasticities."""
    if elasticities is None:
        return None
    if not isinstance(elasticities, dict):  # one pooled b
        return float(elasticities)
    return elasticities.get(str(channel).strip() if channel is not None else '', elasticities[''])


def load_artifacts():
    """Loads trained models, column lists and market rows from disk."""
    logger.info("--- 1. Loading trained models and columns ---")
    model_dir = MODEL_DIR

    # A missing file raises FileNotFoundError (run 2_train_models.py first); it is not swallowed.
    model_vol = joblib.load(os.path.join(model_dir, 'volumetric_model.joblib'))
    model_unit = joblib.load(os.path.join(model_dir, 'unit_model.joblib'))
    vol_cols = joblib.load(os.path.join(model_dir, 'volumetric_model_columns.joblib'))
    unit_cols = joblib.load(os.path.join(model_dir, 'unit_model_columns.joblib'))
    vol_market = joblib.load(os.path.join(model_dir, 'vol_market_rows.joblib'))
    unit_market = joblib.load(os.path.join(model_dir, 'unit_market_rows.joblib'))

    logger.info("✅ Models and columns loaded successfully.")
    return model_vol, model_unit, vol_cols, unit_cols, vol_market, unit_market

def prepare_prediction_data():
    """Loads Wayakit products, cleans them and enriches with past quotation data."""
    logger.info("\n--- 2. Preparing Wayakit product list for prediction ---")
    df_wayakit = pd.read_csv('ml_model/wayakit_products_to_predict_odoo.csv')

    # 1. Clean and rename columns.
    df_wayakit.columns = df_wayakit.columns.str.strip()
    df_wayakit.rename(columns={
        'SubIndustry': 'subindustry', 'Industry': 'industry',
        'Generic product type': 'generic_product_type', 'Type_of_product':'type_of_product'
    }, inplace=True)

    # 2. Add 'company' and 'channel' columns.
    df_wayakit['company'] = 'Wayakit'
    b2c_subindustries = [name.lower() for name in B2C_SUBINDUSTRIES]
    df_wayakit['channel'] = np.where(df_wayakit['subindustry'].str.lower().isin(b2c_subindustries), 'B2C', 'B2B')
    
    logger.info(f"✅ Prepared {len(df_wayakit)} products for prediction.")
    return df_wayakit

def calculate_confidence(model, X):
    """Computes the prediction confidence based on the variance of the trees."""
    
    # --- FIX: Convert DataFrame to numpy array ---
    # This removes the warnings because the internal trees expect only numbers, not names.
    X_input = X.values if hasattr(X, 'values') else X
    
    # model.estimators_ contains all the decision trees
    preds = np.array([tree.predict(X_input) for tree in model.estimators_])
    
    mean_pred = np.mean(preds)
    std_dev = np.std(preds)
    
    if mean_pred == 0:
        return 0.0
        
    cov = std_dev / mean_pred
    
    # If the deviation is low, the confidence is high.
    confidence = max(0, (1 - (cov * 2))) * 100
    return round(confidence, 2)

def ceiling_quantile_for(channel, subindustry=None):
    """The ceiling quantile of a SKU: its subindustry's (CEILING_QUANTILE_BY_SUBINDUSTRY), else its
    channel's (CEILING_QUANTILE_BY_CHANNEL), else CEILING_QUANTILE."""
    sub = subindustry.strip() if isinstance(subindustry, str) else subindustry
    if sub in CEILING_QUANTILE_BY_SUBINDUSTRY:
        return CEILING_QUANTILE_BY_SUBINDUSTRY[sub]
    key = channel.strip() if isinstance(channel, str) else channel
    return CEILING_QUANTILE_BY_CHANNEL.get(key, CEILING_QUANTILE)


def market_band(rows, size, elasticity=None, ceiling_quantile=CEILING_QUANTILE):
    """Market band of one SKU from the market rows of its type (price per unit and size columns).

    The key `p75` is the ceiling: the `ceiling_quantile` (p75 by default; p60 for B2B since
    2026-12-06 except Facilities management, see ceiling_quantile_for) of the same rows the median
    uses.

    - `count`: rows of the type; `low`: their minimum price per unit; `max`: their maximum;
      `size_min` / `size_max`: their size range.
    - `median` / `p75`: from the rows of similar size (size / 2 to size x 2) when there are at
      least MIN_SIZE_MATCHES of them (`match` = 'size'). Otherwise from every row: as they are
      (`match` = 'all') without `elasticity`, or, with it (volumetric SKUs only; Mafer
      2026-11-25), from each row's price per unit adjusted to the SKU's size,
      price x (size / row size) ** elasticity, with the size ratio clipped to
      [1 / SIZE_ADJUST_MAX_RATIO, 1] (`match` = 'size_adjusted'): bulk cans must not set a small
      bottle's ceiling per liter. Rows smaller than the SKU are not adjusted. The adjusted median
      and p75 never exceed the highest price per unit of the rows (`max`; audit 2026-11-26, E3:
      35 adjusted ceilings were above any price per liter seen at any size).
    Returns None when the type has no market rows.
    """
    if rows is None or len(rows) == 0:
        return None
    prices = rows['price_per_unit'].to_numpy(dtype=float)
    sizes = rows['size'].to_numpy(dtype=float)
    similar = (sizes >= size / SIZE_MATCH_RATIO) & (sizes <= size * SIZE_MATCH_RATIO)
    if similar.sum() >= MIN_SIZE_MATCHES:
        match, used = 'size', prices[similar]
    elif elasticity is not None:
        ratio = np.clip(size / sizes, 1 / SIZE_ADJUST_MAX_RATIO, 1.0)  # larger rows only
        match, used = 'size_adjusted', prices * ratio ** elasticity
    else:
        match, used = 'all', prices
    return {
        'count': len(prices), 'low': float(prices.min()), 'max': float(prices.max()),
        'median': float(min(np.quantile(used, 0.5), prices.max())),
        'p75': float(min(np.quantile(used, ceiling_quantile), prices.max())),
        'size_min': float(sizes.min()), 'size_max': float(sizes.max()), 'match': match,
    }


def margin_on_price(price, cost):
    """(price - cost) / price computed as Odoo does (`1.0 - cost / price`); 0 for a price <= 0."""
    return 1.0 - cost / price if price > 0 else 0.0


# Competitor lines (2026-12-06): the market rows each SKU's band is computed from, written next to the
# report so Odoo can show the competitors behind every suggestion. Every market row of the SKU's type
# is listed (Mafer, 2026-12-06: the complete list, not a cap): first the rows that set the minimum and
# the maximum, then the ceiling rows (Saudi reference rows first), then the rest, each group closest
# in size to the SKU first. `competitors_count` in the report is the same whole market.
COMPETITORS_FILE = 'ml_model/wayakit_prediction_competitors.csv'
COMPETITOR_DETAIL_COLUMNS = ['product', 'company', 'source', 'url', 'date', 'price_sar', 'origin', 'source_channel']
COMPETITOR_LINE_COLUMNS = (['report_row', 'Product_ID', 'kind', 'size', 'price_per_unit', 'is_reference']
                           + COMPETITOR_DETAIL_COLUMNS + ['sets_min', 'sets_max', 'in_ceiling'])


def competitor_lines(report_row, product_id, kind, rows, size, band, limit=None):
    """The market rows behind one SKU's band, as a list of dicts (`COMPETITOR_LINE_COLUMNS`).

    `rows` are the SKU's type's market rows (`vol_market` / `unit_market` of that type), `band` the
    final band of `generate_predictions` (after the reference-ceiling choice; its `ceiling_source`
    and `match` say which rows set the median and the p75). Flags:

    - `in_ceiling`: the row was in the set the median and the p75 were computed from: the rows of
      similar size (size / 2 to size x 2) or, without enough of them, every row of the set (the
      Saudi reference rows when `ceiling_source` is 'reference').
    - `sets_min` / `sets_max`: the row with the lowest / highest price per unit of the whole type.
    With fewer than MIN_COMPETITORS_FOR_CLAMP rows no band applies (the price is the model's), so
    nothing is flagged. Every row of the type is listed (`limit` caps it, unused in production;
    flagged rows come first so a cap never drops them). Rows keep the competitor columns the market rows
    have (older artifacts have none: '').
    """
    if rows is None or len(rows) == 0 or band is None:
        return []
    rows = rows.reset_index(drop=True)
    count = len(rows)
    prices = rows['price_per_unit'].to_numpy(dtype=float)
    sizes = rows['size'].to_numpy(dtype=float)
    reference = (rows['is_reference'].fillna(False).astype(bool).to_numpy()
                 if 'is_reference' in rows else np.zeros(count, dtype=bool))
    banded = band['count'] >= MIN_COMPETITORS_FOR_CLAMP
    in_ceiling = np.zeros(count, dtype=bool)
    sets_min = np.zeros(count, dtype=bool)
    sets_max = np.zeros(count, dtype=bool)
    if banded:
        pool = reference if band.get('ceiling_source') == 'reference' else np.ones(count, dtype=bool)
        if band['match'] == 'size':
            pool = pool & (sizes >= size / SIZE_MATCH_RATIO) & (sizes <= size * SIZE_MATCH_RATIO)
        in_ceiling = pool
        sets_min[int(np.argmin(prices))] = True
        sets_max[int(np.argmax(prices))] = True
    candidates = np.arange(count)
    with np.errstate(divide='ignore', invalid='ignore'):
        distance = np.abs(np.log(np.where(sizes > 0, sizes, np.nan) / size))
    distance = np.where(np.isfinite(distance), distance, np.inf)
    order = sorted(candidates, key=lambda i: (not (sets_min[i] or sets_max[i]), not in_ceiling[i], not reference[i], distance[i], i))
    lines = []
    for i in (order if limit is None else order[:limit]):
        line = {'report_row': int(report_row), 'Product_ID': product_id, 'kind': kind,
                'size': float(sizes[i]), 'price_per_unit': float(prices[i]), 'is_reference': bool(reference[i])}
        for column in COMPETITOR_DETAIL_COLUMNS:
            value = rows[column].iloc[i] if column in rows else ''
            line[column] = '' if pd.isna(value) else value
        line.update({'sets_min': bool(sets_min[i]), 'sets_max': bool(sets_max[i]),
                     'in_ceiling': bool(in_ceiling[i])})
        lines.append(line)
    return lines


def floor_cost(cost):
    """The cost the margin floor protects: Odoo's cost x (1 + COST_INCREASE); 0 or less stays as is.

    Rounded to 6 decimals so float noise (7 x 1.05 = 7.3500000000000005) does not add a cent.
    """
    return round(cost * (1.0 + COST_INCREASE), 6) if cost > 0 else cost


def apply_margin_floor(price, cost):
    """max(price, cost / (1 - MIN_MARGIN)) rounded to the cent, never below the floor (rounded up).

    The result always passes Odoo's test `1 - cost / price >= MIN_MARGIN` with the same float
    arithmetic Odoo uses. A cost of 0 or less has no floor.
    """
    if not cost > 0:
        return round(max(price, 0.0), 2)
    floor = cost / (1.0 - MIN_MARGIN)
    final = round(max(price, floor), 2)
    # The cent rounding can land under the floor, and the division can differ from Odoo's in the last
    # bit: step up a cent at a time until Odoo's own test passes.
    while margin_on_price(final, cost) < MIN_MARGIN:
        final = round(final + 0.01, 2)
    return final


def _size_of(value):
    return float(value) if pd.notna(value) and value > 0 else 0.0


def generate_predictions(df_wayakit, model_vol, model_unit, vol_cols, unit_cols, vol_market, unit_market,
                         vol_elasticity=None, previous_report=None, limit=STABILITY_LIMIT, lines=None):
    """One report row per product, in the input order.

    `vol_market` / `unit_market` are the market rows saved by 2_train_models.py
    (`type_of_product`, `price_per_unit`, `size`). Per product with a size:

    1. Model price per liter (or per piece).
    2. With MIN_COMPETITORS_FOR_CLAMP or more market rows of its type, clamped to [low, p75] of
       its market band (`market_band`). For a B2C SKU whose type has MIN_REFERENCE_ROWS or more
       Saudi reference rows (`is_reference`, F7b), the median and p75 come from those rows only
       (`ceiling_source` 'reference'), unless that would replace a similar-size band with an
       all-sizes one (fewer than MIN_SIZE_MATCHES similar-size reference rows while every row has
       them); `ceiling_source` is 'all' for the F7a band and '' when no band applies; `low` always comes from every row (the reference rows
       are among them, so `low` is never above that p75). A volumetric SKU larger than every market row of its
       type is never lifted to `low` (large sizes cost less per liter; `volume_outside_market`); a pack of
       pieces is, at every size (a 20-pack of cloths is still cloths: without it, wipes packs in the units
       model priced 20 microfiber cloths at a tenth of the cheapest cloth, 2026-11-24 run). The p75 ceiling
       applies at every size, also below the market's size range (the plan's "p75 x volume"
       ceiling; lifting it there raised small sizes up to x6 on the F1 data).
       With `vol_elasticity` ({channel: b} or one b, saved by 2_train_models.py; None for older
       artifacts; `elasticity_for` picks the SKU's channel), a volumetric
       SKU with fewer than MIN_SIZE_MATCHES similar-size rows gets a size-adjusted median and p75
       (`market_band`, `market_match` 'size_adjusted'), also on the reference path. Only rows larger
       than the SKU are adjusted, and only upward, so the band never inverts.
    3. Stability brake (Mafer, 2026-11-25), with `previous_report` (the report of the last real
       upload; None = no brake). A SKU with a previous row (`_previous_rows`: Product_ID plus its
       occurrence) with a price, the same market (`_same_market`: competitors count, ceiling
       source and size; minimum and maximum within 0.5 %) and a price not set by the band in step 2
       (not clamped) gets its price per unit clipped to the previous price / size x
       (1 -/+ `limit`); then, with a band (MIN_COMPETITORS_FOR_CLAMP or more rows), to the same
       [minimum, p75] as step 2, so the brake never lifts a banded price above its p75 or leaves
       it below the minimum where the minimum applies.
    4. A SKU larger than every market row of its type (`volume_outside_market`) costs at most,
       per liter or per piece, what the smallest-priced smaller SKU of the same subindustry and
       type costs after steps 2 and 3 (`volume_capped`).
    5. x size, then the margin floor (`apply_margin_floor`: a margin of at least 30 % on the price), which always wins.
    6. Family rule (`family_floor`, audit 2026-11-26): a SKU never costs less in total than a
       smaller SKU of the same subindustry, type and kind; it is raised to that price
       (`family_raised`). Raising keeps the margin floor. Held SKUs take no part. Refills
       (`is_refill`) and normal SKUs are separate families.
    7. Refill rule (`refill_rule`, Mafer 2026-12-07, decision card "Restar el ahorro de envase"): a
       refill costs at most the price of the normal SKU of the same subindustry, type, kind and
       size minus the packaging it saves (normal cost - refill cost), never under its own margin
       floor or its market minimum (Odoo rejects a price under `market_min_found`), and otherwise a
       cent under that normal SKU (`refill_lowered`). A refill already cheaper
       than that keeps its price; one with no normal SKU of its size keeps it too. Then the family
       rule runs again, so a larger refill still never costs less than a smaller one.

    With `lines` (a list), the competitor rows behind each SKU's band are appended to it
    (`competitor_lines`), one `report_row` per input row; the report itself does not change.

    `hold_reason` (`hold_reason()`) is '' for a price the upload may send, else why it is held:
    cost 0 or missing, a size in the name that disagrees with Volume_Liters, or a model-only price
    in HOLD_LOW_CONFIDENCE_SUBINDUSTRIES.

    `previous_price` is the previous row's `predicted_price` (NaN without one) and
    `stability_limited` is True when the brake changed the price per unit (steps 4 and 5 may still
    change the final price).

    `predicted_price_per_unit` is the final price per liter or per piece: `predicted_price` / size,
    rounded to the cent, after every step above (uploaded to Odoo next to the suggested price; 0
    without a size). `model_price_per_unit` is the model's own price per unit from step 1, before
    any rule (report only, for the review and `pets_diagnosis.py`; never uploaded; 2026-11-30).

    A product without a size (no-size parent templates) gets the floor and `has_size` False; the
    upload skips it. `low_confidence` is True when the price comes from the model alone (fewer
    than MIN_COMPETITORS_FOR_CLAMP market rows, so no band); it is for the review, not uploaded.
    """
    logger.info("\n--- 3. Starting prediction generation ---")
    markets = {
        'volume': {t: g for t, g in vol_market.groupby('type_of_product')},
        'units': {t: g for t, g in unit_market.groupby('type_of_product')},
    }
    items = []

    for _, row in df_wayakit.iterrows():
        volume = _size_of(row['Volume_Liters'])
        pieces = _size_of(row.get('Pack_quantity_Units'))
        kind = 'volume' if volume > 0 else 'units' if pieces > 0 else None
        item = {'row': row, 'kind': kind, 'size': volume if kind == 'volume' else pieces,
                'model_pu': 0.0, 'pu': 0.0, 'confidence': 0.0, 'band': None,
                'clamped': False, 'outside': False, 'capped': False, 'lower': 0.0}
        items.append(item)
        if kind is None:
            continue

        size_column, model, columns = (('volume_liters', model_vol, vol_cols) if kind == 'volume'
                                       else ('total_quantity', model_unit, unit_cols))
        single = pd.DataFrame([row]).rename(
            columns={'Volume_Liters' if kind == 'volume' else 'Pack_quantity_Units': size_column})
        single[size_column] = item['size']
        X_pred = pd.get_dummies(single[[size_column] + CAT_FEATURES], columns=CAT_FEATURES)
        X_pred = X_pred.reindex(columns=columns, fill_value=0)
        item['model_pu'] = float(model.predict(X_pred)[0])
        item['confidence'] = calculate_confidence(model, X_pred)
        item['pu'] = item['model_pu']

        rows = markets[kind].get(row.get('type_of_product'))
        elasticity = elasticity_for(vol_elasticity, row.get('channel')) if kind == 'volume' else None
        quantile = item['ceiling_quantile'] = ceiling_quantile_for(row.get('channel'), row.get('subindustry'))
        band = market_band(rows, item['size'], elasticity, quantile)
        if band is not None:
            band['ceiling_source'] = 'all' if band['count'] >= MIN_COMPETITORS_FOR_CLAMP else ''
            if band['ceiling_source'] and row.get('channel') == 'B2C' and 'is_reference' in rows:
                reference = rows[rows['is_reference'].fillna(False).astype(bool)]
                if len(reference) >= MIN_REFERENCE_ROWS:
                    reference_band = market_band(reference, item['size'], elasticity, quantile)
                    # Never trade a similar-size ceiling for an all-sizes one: shelf bottles of
                    # another size would set the wrong price per liter (small packs cost more).
                    if reference_band['match'] == 'size' or band['match'] != 'size':
                        band.update({key: reference_band[key] for key in ('median', 'p75', 'match')})
                        band['ceiling_source'] = 'reference'
        item['band'] = band
        if band is None:
            continue
        if lines is not None:
            lines.extend(competitor_lines(len(items) - 1, row['Product_ID'], kind, rows, item['size'], band))
        below, above = item['size'] < band['size_min'], item['size'] > band['size_max']
        item['outside'] = below or above
        # Volume: a size above the market is cheaper per liter, so no minimum. Pieces: always.
        item['lower'] = lower = 0.0 if above and item['kind'] == 'volume' else band['low']
        if lower > 0 and band['count'] >= MIN_COMPETITORS_FOR_CLAMP and targets_the_median(row, item['size']):
            item['lower'] = lower = max(lower, band['median'])
        if band['count'] >= MIN_COMPETITORS_FOR_CLAMP and item['pu'] > 0:
            clamped = min(max(item['pu'], lower), band['p75'])
            item['clamped'] = clamped != item['pu']
            item['pu'] = clamped

    # Stability brake, before the sibling cap so the cap sees the braked prices.
    for item, previous in zip(items, _previous_rows([item['row']['Product_ID'] for item in items], previous_report)):
        item['previous_price'], item['limited'] = np.nan, False
        if previous is None:
            continue
        last = item['previous_price'] = _number(previous.get('predicted_price'))
        # A price held from the upload never reached Odoo: nothing to keep stable.
        if (item['kind'] is None or not last > 0 or item['clamped'] or _text(previous.get('hold_reason'))
                or not _same_market(_market_columns(item), previous)):
            continue
        braked = min(max(item['pu'], last / item['size'] * (1 - limit)), last / item['size'] * (1 + limit))
        band = item['band']
        if band is not None and band['count'] >= MIN_COMPETITORS_FOR_CLAMP:
            braked = min(max(braked, item['lower']), band['p75'])
        if braked != item['pu']:
            item['pu'], item['limited'] = braked, True

    # Larger than the whole market: no more per liter (or per piece) than a smaller sibling SKU.
    for item in items:
        band = item['band']
        if band is None or item['size'] <= band['size_max'] or item['pu'] <= 0:
            continue
        row = item['row']
        sibling_prices = [
            other['pu'] for other in items
            if other is not item and other['kind'] == item['kind'] and other['pu'] > 0
            and other['size'] < item['size'] and other['band'] is not None
            and other['size'] <= other['band']['size_max']
            and other['row'].get('subindustry') == row.get('subindustry')
            and other['row'].get('type_of_product') == row.get('type_of_product')
        ]
        if sibling_prices and min(sibling_prices) < item['pu']:
            item['pu'] = min(sibling_prices)
            item['capped'] = True

    finals = [apply_margin_floor(item['pu'] * item['size'], floor_cost(item['row']['Unit_cost_SAR'])) for item in items]
    lows = [_market_columns(item)['competitors_count'] < MIN_COMPETITORS_FOR_CLAMP for item in items]
    holds = [hold_reason(item['row'], item['kind'] is not None, low) for item, low in zip(items, lows)]
    eligible = [not reason for reason in holds]
    raised = family_floor(items, finals, eligible=eligible)
    lowered = refill_rule(items, finals, eligible=eligible)
    raised = [first or second for first, second in zip(raised, family_floor(items, finals, eligible=eligible))]

    report_list = []
    for item, final_price, family_raised, refill_lowered, low_confidence, held in zip(
            items, finals, raised, lowered, lows, holds):
        row, band, size = item['row'], item['band'], item['size']
        cost = row['Unit_cost_SAR']
        profit_margin = ((final_price - cost) / cost) * 100 if cost > 0 else 0
        market = _market_columns(item)

        report_list.append({
            'Product_ID': row['Product_ID'], 'product_name': row['Product_Name'],
            'product_type': row.get('type_of_product', 'N/A'), 'generic_product_type': row.get('generic_product_type', 'N/A'),
            'subindustry': row.get('subindustry', 'N/A'), 'industry': row.get('industry', 'N/A'),
            'volume': market['volume'],
            'cost_per_unit': cost, 'predicted_price': final_price,
            'predicted_price_per_unit': round(final_price / size, 2) if item['kind'] is not None else 0.0,
            'model_price_per_unit': round(item['model_pu'], 2),
            'porcentaje_de_ganancia': round(profit_margin, 2),
            'model_confidence': item['confidence'],
            'market_min_found': market['market_min_found'],
            'market_max_found': market['market_max_found'],
            'competitors_count': market['competitors_count'],
            'clamped_to_market': item['clamped'],
            'volume_outside_market': item['outside'],
            'market_median_found': round(band['median'] * size, 2) if band else 0.0,
            'market_p75_found': round(band['p75'] * size, 2) if band else 0.0,
            'ceiling_quantile': item.get('ceiling_quantile', 0.0) if band else 0.0,
            'market_match': band['match'] if band else '',
            'volume_capped': item['capped'],
            'has_size': item['kind'] is not None,
            'ceiling_source': market['ceiling_source'],
            'low_confidence': low_confidence,
            'previous_price': item['previous_price'],
            'stability_limited': item['limited'],
            'family_raised': family_raised,
            'is_refill': is_refill(row),
            'refill_lowered': refill_lowered,
            'hold_reason': held,
        })

    return pd.DataFrame(report_list)


def family_floor(items, finals, eligible=None):
    """Raises `finals` in place so that no SKU costs less in total than a strictly smaller SKU of
    the same subindustry, type of product, kind (volume or pieces) and refill flag; returns, per item, True
    where it raised the price. Items without a size, and those not `eligible` (held from the
    upload: their size or cost may be wrong), are left alone and never set another's price. The new price is a smaller
    SKU's final price, which already holds its own margin floor, and it is only ever raised, so the
    item's floor holds too."""
    raised = [False] * len(items)
    eligible = [True] * len(items) if eligible is None else eligible
    families = {}
    for index, item in enumerate(items):
        if item['kind'] is None or not finals[index] > 0 or not eligible[index]:
            continue
        row = item['row']
        families.setdefault((row.get('subindustry'), row.get('type_of_product'), item['kind'], is_refill(row)),
                            []).append(index)
    for members in families.values():
        members.sort(key=lambda index: items[index]['size'])
        dearest_smaller, position = 0.0, 0
        while position < len(members):
            size = items[members[position]]['size']
            same_size = [index for index in members[position:] if items[index]['size'] == size]
            for index in same_size:
                if finals[index] < dearest_smaller:
                    finals[index], raised[index] = dearest_smaller, True
            dearest_smaller = max([dearest_smaller] + [finals[index] for index in same_size])
            position += len(same_size)
    return raised


def is_refill(row):
    """True for a refill: Odoo `type` 'refill' (`Packaging_type`) or "refill" in the product name."""
    return (_text(row.get('Packaging_type')).strip().lower() == 'refill'
            or bool(_REFILL_RE.search(_text(row.get('Product_Name')))))


def refill_rule(items, finals, eligible=None):
    """Lowers `finals` in place so that a refill costs at most its normal SKU's price minus the
    packaging it saves; returns, per item, True where it lowered the price (Mafer, 2026-12-07).

    The normal SKUs of a refill are the sized, non-refill items of the same subindustry, type of
    product, kind and size, with a price and `eligible` (not held). For each of them the refill's
    target is `normal price - (normal cost - refill cost)` (a saving below 0 counts as 0), and the
    lowest target wins; it is then kept a cent under the cheapest normal price and raised to the
    refill's own margin floor (`apply_margin_floor`) and to its uploaded `market_min_found` (Odoo
    rejects a price under it). The refill only ever goes down, so a refill already cheaper keeps its
    price, and so does one with no normal SKU of its size, a held one or one whose floors are not
    under its price.
    """
    lowered = [False] * len(items)
    eligible = [True] * len(items) if eligible is None else eligible
    normals = {}
    for index, item in enumerate(items):
        if item['kind'] is None or not finals[index] > 0 or not eligible[index] or is_refill(item['row']):
            continue
        row = item['row']
        normals.setdefault((row.get('subindustry'), row.get('type_of_product'), item['kind'], item['size']),
                           []).append(index)
    for index, item in enumerate(items):
        row = item['row']
        if item['kind'] is None or not finals[index] > 0 or not eligible[index] or not is_refill(row):
            continue
        siblings = normals.get((row.get('subindustry'), row.get('type_of_product'), item['kind'], item['size']))
        if not siblings:
            continue
        cost = _cost(row)
        targets = [finals[other] - max(_cost(items[other]['row']) - cost, 0.0) for other in siblings]
        target = min(min(targets), round(min(finals[other] for other in siblings) - 0.01, 2))
        # Odoo rejects a suggestion under its uploaded market minimum (`_get_ai_suggestion`), and a
        # rejected 0.7 L can switch its whole family to cost-plus: never go under it.
        price = max(apply_margin_floor(target, floor_cost(cost)), _market_columns(item)['market_min_found'])
        if price < finals[index]:
            finals[index], lowered[index] = price, True
    return lowered


def targets_the_median(row, size):
    """True when the SKU's price per unit is lifted to at least its band median: a subindustry in
    MEDIAN_TARGET_SUBINDUSTRIES and neither its type nor its (type, size) in MEDIAN_TARGET_EXCLUDED."""
    if _text(row.get('subindustry')) not in MEDIAN_TARGET_SUBINDUSTRIES:
        return False
    product_type = _text(row.get('type_of_product'))
    for excluded in MEDIAN_TARGET_EXCLUDED:
        if excluded == product_type:
            return False
        if isinstance(excluded, tuple) and excluded[0] == product_type and abs(excluded[1] - size) < 1e-9:
            return False
    return True


def _cost(row):
    """The row's unit cost, 0 when missing or not positive."""
    cost = _number(row.get('Unit_cost_SAR'))
    return cost if cost > 0 else 0.0


def name_size_liters(name):
    """The liquid size written in brackets in a product name ("[700 mL Jasmine]" -> 0.7), or None."""
    match = _NAME_SIZE_RE.search(_text(name))
    if not match:
        return None
    value = float(match.group(1).replace(',', '.'))
    return value / 1000 if match.group(2).lower() == 'ml' else value


def hold_reason(row, has_size, low_confidence):
    """'' when the upload may send this SKU's price, else why it is held (audit 2026-11-26, D3 and
    E2): Odoo master data to fix first, or a model-only price in HOLD_LOW_CONFIDENCE_SUBINDUSTRIES.
    Products without a size are skipped by the upload anyway (no reason here)."""
    if not has_size:
        return ''
    reasons = []
    cost = _number(row.get('Unit_cost_SAR'))
    if not cost > 0:
        reasons.append('cost is 0 or missing in Odoo')
    named = name_size_liters(row.get('Product_Name'))
    volume = _number(row.get('Volume_Liters'))
    if named is not None and not (volume > 0 and abs(named - volume) <= 0.01 * volume):
        reasons.append(f'the name says {named:g} L but Volume_Liters is {volume:g}')
    if low_confidence and _text(row.get('subindustry')) in HOLD_LOW_CONFIDENCE_SUBINDUSTRIES:
        reasons.append(f"model-only price in {_text(row.get('subindustry'))} (held for review)")
    return '; '.join(reasons)


def _market_columns(item):
    """The report's market columns of one SKU, as the stability brake compares them."""
    band, size, row = item['band'], item['size'], item['row']
    return {
        'volume': f"{row['Volume_Liters']} L" if item['kind'] == 'volume' else f"{int(size)} units",
        'competitors_count': band['count'] if band else 0,
        'ceiling_source': band['ceiling_source'] if band else '',
        'market_min_found': round(band['low'] * size, 2) if band else 0.0,
        'market_max_found': round(band['max'] * size, 2) if band else 0.0,
    }


def _number(value):
    """A float, NaN for a missing or non-numeric value (as read back from a CSV)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return np.nan


def _text(value):
    """Stripped text, '' for a missing value (an empty CSV cell reads back as NaN)."""
    return '' if pd.isna(value) else str(value).strip()


def _same_value(new, old, tolerance=MARKET_CHANGE_TOLERANCE):
    """Both NaN, or within `tolerance` relative to the larger absolute value."""
    new, old = _number(new), _number(old)
    if math.isnan(new) or math.isnan(old):
        return math.isnan(new) and math.isnan(old)
    return abs(new - old) <= tolerance * max(abs(new), abs(old))


def _same_market(current, previous):
    """The stability brake's "same market": the same competitors count, ceiling source and size
    (`volume`, when the previous report has it; older reports do not); the minimum and the
    maximum within MARKET_CHANGE_TOLERANCE or both missing. Not the p75: a size-adjusted p75 moves
    with the elasticity, which is measured again every run, even with the same competitor rows.
    `current` is `_market_columns(item)`; `previous` a previous report row (a dict)."""
    same = (_number(current['competitors_count']) == _number(previous.get('competitors_count'))
            and _text(current['ceiling_source']) == _text(previous.get('ceiling_source'))
            and _same_value(current['market_min_found'], previous.get('market_min_found'))
            and _same_value(current['market_max_found'], previous.get('market_max_found')))
    if 'volume' in previous:  # the same SKU size (repeated Product_IDs)
        same = same and _text(current['volume']) == _text(previous['volume'])
    return same


def _previous_rows(product_ids, previous_report):
    """For each product, in order, its previous report row as a dict, or None. The n-th row of a
    Product_ID meets the n-th previous row of that Product_ID. Pure."""
    if previous_report is None or previous_report.empty:
        return [None] * len(product_ids)
    for column in ('Product_ID', 'predicted_price'):
        if column not in previous_report:
            raise ValueError(f"The previous report has no '{column}' column.")
    by_key = {}
    for previous in previous_report.to_dict('records'):
        by_key.setdefault(str(previous['Product_ID']), []).append(previous)
    seen, matched = {}, []
    for product in map(str, product_ids):
        occurrence = seen[product] = seen.get(product, -1) + 1
        candidates = by_key.get(product, [])
        matched.append(candidates[occurrence] if occurrence < len(candidates) else None)
    return matched


def load_previous_report(path):
    """The previous run's report, or None (logged) when the file does not exist."""
    if not os.path.exists(path):
        logger.warning(f"No previous report at '{path}': the stability brake does not apply this run.")
        return None
    previous = pd.read_csv(path)
    logger.info(f"Previous report for the stability brake: '{path}' ({len(previous)} rows).")
    return previous


def parse_args(argv=None):
    default = os.path.join(log_dir(), LAST_UPLOADED_REPORT)
    parser = argparse.ArgumentParser(description="Generates the price suggestion report.")
    parser.add_argument('--previous_report', default=default,
                        help="Report of the previous run for the stability brake (default: the report "
                             f"of the last real upload to Odoo, {default}). A missing file: no brake.")
    return parser.parse_args(argv)


def main(argv=None):
    """Orchestrates the complete prediction and report generation process."""
    args = parse_args(argv)
    logger.info("\n" + "="*60)
    logger.info("--- Starting Price Prediction Script ---")
    logger.info("="*60)

    artifacts = load_artifacts()
    model_vol, model_unit, vol_cols, unit_cols, vol_market, unit_market = artifacts
    vol_elasticity = load_size_elasticity()

    df_to_predict = prepare_prediction_data()
    lines = []
    report_df = generate_predictions(df_to_predict, model_vol, model_unit, vol_cols, unit_cols, vol_market, unit_market,
                                     vol_elasticity=vol_elasticity,
                                     previous_report=load_previous_report(args.previous_report), lines=lines)
    logger.info(f"Size-adjusted ceilings: {int((report_df['market_match'] == 'size_adjusted').sum())} SKUs. "
                f"Low confidence (model only, fewer than {MIN_COMPETITORS_FOR_CLAMP} competitor rows): "
                f"{int(report_df['low_confidence'].sum())} of {len(report_df)}. "
                f"Stability-limited (same market, model moved more than {STABILITY_LIMIT:.0%}): "
                f"{int(report_df['stability_limited'].sum())}. "
                f"Raised to a smaller size's price (family rule): {int(report_df['family_raised'].sum())}. "
                f"Held from the upload: {int((report_df['hold_reason'] != '').sum())}.")

    # Save and analyze final report
    output_filename = 'ml_model/wayakit_prediction_report.csv'
    report_df.to_csv(output_filename, index=False)
    logger.info(f"\n--- 4. Final report saved as '{output_filename}' ---")

    lines_filename = COMPETITORS_FILE
    pd.DataFrame(lines, columns=COMPETITOR_LINE_COLUMNS).to_csv(lines_filename, index=False)
    logger.info(f"Competitor lines saved as '{lines_filename}': {len(lines)} rows for "
                f"{len({line['report_row'] for line in lines})} of {len(report_df)} products.")

    loss_products_count = (report_df['predicted_price'] <= report_df['cost_per_unit']).sum()
    logger.info("\n" + "-"*50)
    logger.info("Profitability Analysis:")
    logger.warning(f"Found {loss_products_count} products whose suggested selling price is LOWER or EQUAL to their cost.")
    logger.info("-" * 50)
    
    logger.info("\n🎉 Prediction process completed successfully.")

if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("Price prediction failed.")
        sys.exit(1)