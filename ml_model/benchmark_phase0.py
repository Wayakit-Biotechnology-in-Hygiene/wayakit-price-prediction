"""Phase 0 ("Medir") benchmark of the model-improvement plan (Mafer, 2026-12-06). Offline only.

Answers one question with data: does the RandomForest of `2_train_models.py` predict prices better
than the size-adjusted median of comparable competitor rows that `3_predicted_prices.py` already
computes (`market_band`)? Nothing here is used by the pipeline; it reads CSVs, writes CSVs and
calls no network service (no Odoo, AWS, Apify or Bedrock).

Two parts:

1. **Rules vs model** (`--report`): from a run's `wayakit_prediction_report.csv`, how many priced SKUs
   end more than 10 % away from the model's own price per unit (the rules override the model), and
   how many are model-only (`low_confidence`, fewer than 3 market rows), per subindustry and channel.
   Reports written before 2026-11-30 have no `model_price_per_unit`: there `predicted_price_per_unit`
   was the model's raw price, and the final price per unit is `predicted_price` / size.

2. **Leave-whole-type-out benchmark** on the training data `2_train_models.py` builds
   (`build_training_frames`: same preprocessing, trimming and quote recency weights). The types are
   split with `GroupKFold` by `type_of_product`; every fold holds out whole types. Scenarios:

   - `quotes_out` (target: Wayakit's approved quote price per liter or piece, median of each SKU's
     quotes): the Wayakit quotes of the held-out types leave training; their competitor rows stay,
     as in production, where every predicted type has competitor rows. This is the case of a SKU
     or type without quote history.
   - `type_out` (targets: the same Wayakit SKUs, and every competitor market row of the held-out
     types): every row of the held-out types leaves training (a type with no data at all). The
     median has no rows of the type either, so it borrows them: comparables of the same generic
     product type and channel, else the same subindustry and channel, else the channel.
   - `in_sample` (Wayakit target only): the run's report, i.e. the production model (trained with
     every quote, so optimistic) and the final price after every rule.

   Methods: `rf` (a RandomForest with `RF_PARAMS`, refitted per fold), `median_adj` (the median of
   `market_band`: similar size, half to double, when there are 3 such rows, else every row brought
   to the SKU's size with the channel's measured elasticity), `median_adj_cal` (`median_adj` times
   the median Wayakit-to-market ratio of the training SKUs of the same channel: an "anchor x
   position" proxy), `median_adj_cal_size` (the same ratio learned per channel and size band,
   `size_bucket`, when the band has 3 training SKUs: position plus Wayakit's own size curve; the
   closest proxy of Phase 2's "anchor x size curve x position"), `report_model` and `report_final`.
   The ratios are learned only from the SKUs of the training types of each fold.

   Metrics per method: MAPE, median absolute % error (MdAPE), median signed % error and the row
   count, overall, per subindustry and channel, and per market coverage (3+ market rows of the
   SKU's own type vs fewer). Methods are compared on the same rows (where all of them predict).

Usage (from the repo root; the inputs are git-ignored data):

    python ml_model/benchmark_phase0.py --input_dir data/phase0/inputs_2026-11-29/ml_model \\
        --report data/run_2026-11-29_instance/wayakit_prediction_report.csv \\
        --output_dir data/phase0/run_2026-11-29

`--input_dir` holds the four training files of `2_train_models.py`: `wayakit_cotizations.csv`,
`wayakit_products_to_predict_odoo.csv`, `competitor_volumetric_processed.csv` and
`competitor_unit_processed.csv`. Outputs in `--output_dir`: `report_rules_vs_model.csv` (part 1),
`benchmark_predictions.csv` (one row per evaluated SKU or competitor row and method) and
`benchmark_summary.csv` (the metrics table) and `benchmark_vs_rf.csv` (each method against the
RandomForest on the same rows, with a 95 % paired bootstrap interval). Results:
docs/phase0-benchmark.md.
"""
import argparse
import os
import sys
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.model_selection import GroupKFold

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(ROOT)
from log_config import get_logger  # noqa: E402

logger = get_logger()


def _load_script(name):
    """Imports `ml_model/<name>.py` by path (the names start with a digit); `main()` is not run."""
    import importlib.util
    path = os.path.join(ROOT, 'ml_model', f'{name}.py')
    spec = importlib.util.spec_from_file_location(f'phase0_{name}', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


training = _load_script('2_train_models')
prediction = _load_script('3_predicted_prices')

RULE_CHANGE_THRESHOLD = 0.10   # "the rules move the model's price more than 10 %"
DEFAULT_FOLDS = 5
INPUT_FILES = {
    'quotes': 'wayakit_cotizations.csv',
    'products': 'wayakit_products_to_predict_odoo.csv',
    'vol': 'competitor_volumetric_processed.csv',
    'unit': 'competitor_unit_processed.csv',
}
# kind -> (size column, target column, training frame, trimmed competitor frame, catalog size column)
KINDS = {
    'volume': ('volume_liters', 'price_per_liter', 'train_vol', 'vol_cleaned', 'Volume_Liters'),
    'units': ('total_quantity', 'price_per_item', 'train_unit', 'unit_cleaned', 'Pack_quantity_Units'),
}
# Comparables borrowed for a type with no rows of its own (scenario type_out), most specific first.
NEIGHBOR_KEYS = (('generic_product_type', 'channel'), ('subindustry', 'channel'), ('channel',))
# Size bands of the `median_adj_cal_size` position (upper limit in liters, name).
SIZE_BUCKETS = ((0.1, 'sachet <=0.1 L'), (1.0, 'bottle <=1 L'), (5.0, 'can <=5 L'), (float('inf'), 'bulk >5 L'))
MIN_CALIBRATION_SKUS = 3
BOOTSTRAP_SAMPLES = 2000
SUMMARY_GROUPS = {'all': [], 'subindustry_channel': ['subindustry', 'channel'], 'coverage': ['coverage']}


# --- Part 1: rules vs model in the report -------------------------------------------------------

def channel_of(subindustry):
    """B2C for the subindustries `2_train_models.py` sells B2C, else B2B."""
    return 'B2C' if str(subindustry).strip() in training.B2C_SUBINDUSTRIES else 'B2B'


def report_size(volume):
    """The SKU size from the report's `volume` text ("0.7 L", "4 units"); NaN when unreadable."""
    try:
        return float(str(volume).split()[0])
    except (ValueError, IndexError):
        return np.nan


def report_unit_prices(report):
    """The report with `size`, `channel`, `model_pu` (the model's price per unit), `final_pu`
    (`predicted_price` / size) and `priced` (has a size and a positive model price).

    `model_pu` is `model_price_per_unit` when the report has it (since 2026-11-30), else
    `predicted_price_per_unit` (before that date it was the model's raw price).
    """
    out = report.copy()
    out['size'] = out['volume'].map(report_size)
    out['channel'] = out['subindustry'].map(channel_of)
    model_column = 'model_price_per_unit' if 'model_price_per_unit' in out else 'predicted_price_per_unit'
    out['model_pu'] = pd.to_numeric(out[model_column], errors='coerce')
    out['final_pu'] = pd.to_numeric(out['predicted_price'], errors='coerce') / out['size']
    has_size = out['has_size'].astype(bool) if 'has_size' in out else out['size'] > 0
    out['priced'] = has_size & (out['size'] > 0) & (out['model_pu'] > 0) & out['final_pu'].notna()
    return out


def _flag(report, column):
    if column not in report:
        return pd.Series(False, index=report.index)
    values = report[column]
    if values.dtype == object:
        values = values.astype(str).str.strip().str.lower().isin({'true', '1'})
    return values.fillna(False).astype(bool)


def rules_vs_model(report, threshold=RULE_CHANGE_THRESHOLD):
    """Part 1 table: per subindustry and channel (plus a TOTAL row), the priced SKUs, how many end
    more than `threshold` away from the model's price per unit (raised / lowered), how many are
    model-only (`low_confidence`; reports without it: fewer than 3 competitors), how many are
    held, and how many carry each rule flag."""
    data = report_unit_prices(report)
    data = data[data['priced']].copy()
    change = data['final_pu'] / data['model_pu'] - 1
    data['rules_change'] = change.abs() > threshold
    data['raised'] = change > threshold
    data['lowered'] = change < -threshold
    data['abs_change_pct'] = change.abs() * 100
    if 'low_confidence' in data:
        data['model_only'] = _flag(data, 'low_confidence')
    else:
        data['model_only'] = pd.to_numeric(data['competitors_count'], errors='coerce').fillna(0) < 3
    held = data['hold_reason'].fillna('').astype(str).str.strip() != '' if 'hold_reason' in data else False
    data['held'] = held
    cost = pd.to_numeric(data.get('cost_per_unit'), errors='coerce')
    # The floor was cost x 1.30 until 2026-12-06 and cost / 0.70 since: a price at or under
    # cost / 0.70 (plus a cent) is counted as set by (or at) the margin floor.
    data['at_margin_floor'] = (cost > 0) & (pd.to_numeric(data['predicted_price'], errors='coerce') <= cost / 0.70 + 0.01)
    for column in ('clamped_to_market', 'stability_limited', 'volume_capped', 'family_raised', 'refill_lowered'):
        data[column] = _flag(data, column)

    def summarise(group):
        n = len(group)
        return pd.Series({
            'priced_skus': n,
            'rules_change_gt10': int(group['rules_change'].sum()),
            'rules_change_gt10_pct': round(100 * group['rules_change'].mean(), 1) if n else np.nan,
            'raised_gt10': int(group['raised'].sum()),
            'lowered_gt10': int(group['lowered'].sum()),
            'median_abs_change_pct_of_changed': (round(group.loc[group['rules_change'], 'abs_change_pct'].median(), 1)
                                                 if group['rules_change'].any() else np.nan),
            'model_only': int(group['model_only'].sum()),
            'model_only_pct': round(100 * group['model_only'].mean(), 1) if n else np.nan,
            'held': int(group['held'].sum()),
            'clamped_to_market': int(group['clamped_to_market'].sum()),
            'at_margin_floor': int(group['at_margin_floor'].sum()),
            'stability_limited': int(group['stability_limited'].sum()),
            'volume_capped': int(group['volume_capped'].sum()),
            'family_raised': int(group['family_raised'].sum()),
        })

    rows = [summarise(group).rename((subindustry, channel))
            for (subindustry, channel), group in data.groupby(['subindustry', 'channel'])]
    rows += [summarise(group).rename(('TOTAL', channel)) for channel, group in data.groupby('channel')]
    rows.append(summarise(data).rename(('TOTAL', 'ALL')))
    table = pd.DataFrame(rows)
    table.index = pd.MultiIndex.from_tuples(table.index, names=['subindustry', 'channel'])
    return table.reset_index()


# --- Part 2: leave-whole-type-out benchmark -----------------------------------------------------

def held_type_folds(types, n_splits=DEFAULT_FOLDS):
    """`GroupKFold` over the distinct types: a list of sets, each type in exactly one set."""
    distinct = pd.Series(sorted(set(types)))
    if len(distinct) < 2:  # one type: one fold that holds it out (type_out then has nothing to train on)
        return [set(distinct)]
    n_splits = max(2, min(n_splits, len(distinct)))
    return [set(distinct.iloc[test]) for _, test in GroupKFold(n_splits=n_splits).split(distinct, groups=distinct)]


def fold_training_rows(train, held, scenario):
    """The training rows of one fold: `quotes_out` drops the Wayakit rows of the held-out types,
    `type_out` drops every row of them."""
    in_held = train['type_of_product'].isin(held)
    if scenario == 'quotes_out':
        return train[~(in_held & (train['company'] == 'Wayakit'))]
    if scenario == 'type_out':
        return train[~in_held]
    raise ValueError(f"Unknown scenario {scenario!r}")


def fit_forest(train, size_col, target_col, n_estimators=None):
    """A RandomForest as `2_train_models.py` fits it (`RF_PARAMS`, `encode_features`, quote
    weights); without the OOB score, which the benchmark does not use. Returns (model, columns)."""
    params = dict(training.RF_PARAMS, oob_score=False)
    if n_estimators:
        params['n_estimators'] = n_estimators
    X = training.encode_features(train, size_col)
    weights = train['sample_weight'].to_numpy(dtype=float) if 'sample_weight' in train else None
    if weights is not None and np.all(weights == 1.0):
        weights = None
    model = RandomForestRegressor(**params).fit(X, train[target_col], sample_weight=weights)
    return model, X.columns


def predict_forest(model, columns, rows, size_col):
    """Predicts `rows` the way `3_predicted_prices.py` does: one-hot without drop_first, then
    reindexed to the training columns (an unseen category is all zeros)."""
    if rows.empty:
        return np.array([])
    X = pd.get_dummies(rows[[size_col] + training.CAT_FEATURES], columns=training.CAT_FEATURES)
    X = X.reindex(columns=columns, fill_value=0)
    return model.predict(X)


def market_frame(cleaned, size_col, target_col):
    """Trimmed competitor rows without multipacks (what `build_market_rows` keeps), with the
    columns `market_band` reads (`price_per_unit`, `size`) and the keys used to borrow neighbours."""
    multipack = cleaned['is_multipack'] if 'is_multipack' in cleaned else False
    multipack = pd.Series(multipack, index=cleaned.index).fillna(False).astype(bool)
    rows = cleaned[~multipack]
    return pd.DataFrame({
        'type_of_product': rows['type_of_product'].values,
        'generic_product_type': rows['generic_product_type'].values,
        'subindustry': rows['subindustry'].values,
        'industry': rows['industry'].values,
        'channel': rows['channel'].values,
        'company': rows['company'].values,
        'price_per_unit': rows[target_col].astype(float).values,
        'size': rows[size_col].astype(float).values,
    })


def band_median(rows, size, elasticity):
    """`market_band`'s median for one SKU or row; NaN without rows."""
    band = prediction.market_band(rows, size, elasticity)
    return np.nan if band is None else band['median']


def median_predictions(targets, market, kind, elasticities, borrow):
    """`median_adj` for each row of `targets` (columns `type_of_product`, `size`, `channel`,
    `generic_product_type`, `subindustry`). Without `borrow` the comparables are the market rows of
    the same type; with it (type_out) the type's own rows are never used and the comparables are
    borrowed from NEIGHBOR_KEYS. Returns (predictions, source of the comparables)."""
    by_type = {t: g for t, g in market.groupby('type_of_product')}
    preds, sources = [], []
    for _, row in targets.iterrows():
        elasticity = prediction.elasticity_for(elasticities, row['channel']) if kind == 'volume' else None
        rows, source = None, ''
        if not borrow:
            rows, source = by_type.get(row['type_of_product']), 'type'
        else:
            pool = market[market['type_of_product'] != row['type_of_product']]
            for keys in NEIGHBOR_KEYS:
                mask = np.ones(len(pool), dtype=bool)
                for key in keys:
                    mask &= (pool[key] == row[key]).to_numpy()
                if mask.any():
                    rows, source = pool[mask], '+'.join(keys)
                    break
        preds.append(band_median(rows, row['size'], elasticity) if rows is not None else np.nan)
        sources.append(source if rows is not None else '')
    return np.array(preds, dtype=float), sources


def wayakit_skus(train, products, kind, market):
    """One row per Wayakit SKU of `kind` with quotes: its features (as prediction builds them),
    `size`, `target` (the median of its quotes' price per unit) and `coverage` ('3+ rows' when its
    type has at least 3 market rows, else '<3 rows'). The kind is the prediction's: volume when the
    SKU has a volume, else pieces."""
    size_col, target_col, _, _, catalog_size = KINDS[kind]
    quotes = train[(train['company'] == 'Wayakit') & (train[target_col] > 0)]
    targets = quotes.groupby('Product_ID')[target_col].median().rename('target')
    catalog = products.rename(columns={
        'Industry': 'industry', 'SubIndustry': 'subindustry',
        'Generic product type': 'generic_product_type', 'Type_of_product': 'type_of_product'})
    catalog = catalog.drop_duplicates('Product_ID').set_index('Product_ID')
    volume = pd.to_numeric(catalog['Volume_Liters'], errors='coerce').fillna(0)
    pieces = pd.to_numeric(catalog['Pack_quantity_Units'], errors='coerce').fillna(0)
    own_kind = (volume > 0) if kind == 'volume' else ((volume <= 0) & (pieces > 0))
    ids = [pid for pid in targets.index if pid in catalog.index and own_kind.get(pid, False)]
    skus = catalog.loc[ids, ['type_of_product', 'generic_product_type', 'subindustry', 'industry']].copy()
    skus['company'] = 'Wayakit'
    skus['channel'] = skus['subindustry'].map(channel_of)
    skus['size'] = pd.to_numeric(catalog.loc[ids, catalog_size], errors='coerce')
    skus[size_col] = skus['size']
    skus['target'] = targets.loc[ids]
    counts = market['type_of_product'].value_counts()
    skus['coverage'] = np.where(skus['type_of_product'].map(counts).fillna(0) >= 3, '3+ rows', '<3 rows')
    skus['kind'] = kind
    return skus.reset_index().rename(columns={'index': 'Product_ID'})


def size_bucket(kind, size):
    """The size band the `median_adj_cal_size` position is learned per: pieces are one band;
    liquids are sachets (up to 0.1 L), bottles (up to 1 L), cans (up to 5 L) and bulk."""
    if kind != 'volume':
        return 'pieces'
    for limit, name in SIZE_BUCKETS:
        if size <= limit:
            return name
    return SIZE_BUCKETS[-1][1]


def calibration_ratios(skus, anchors, by_size=False):
    """Median target / anchor over `skus` (Wayakit SKUs of training types) with a positive anchor:
    where Wayakit's own prices sit against the market median. Keys: '' (every SKU), each channel
    and, with `by_size`, (channel, `size_bucket`) for the pairs with MIN_CALIBRATION_SKUS SKUs."""
    ratio = pd.Series(np.asarray(skus['target'], dtype=float) / np.asarray(anchors, dtype=float), index=skus.index)
    valid = np.isfinite(ratio) & (ratio > 0)
    ratio, rows = ratio[valid], skus[valid]
    out = {'': float(ratio.median()) if len(ratio) else 1.0}
    for channel, group in ratio.groupby(rows['channel']):
        out[channel] = float(group.median())
    if by_size:
        buckets = [size_bucket(kind, size) for kind, size in zip(rows['kind'], rows['size'])]
        for (channel, bucket), group in ratio.groupby([rows['channel'].values, buckets]):
            if len(group) >= MIN_CALIBRATION_SKUS:
                out[(channel, bucket)] = float(group.median())
    return out


def wayakit_lookup(targets, known):
    """`wayakit_lookup` for each row of `targets`: no model, the median price per unit of the
    `known` Wayakit SKUs (training types only) of the same generic product type and channel at a
    similar size (half to double), else the same generic product type and channel at any size,
    else the same subindustry at a similar size, else the channel at a similar size. Wayakit sells
    one liquid under several subindustries (the same generic product type), so this is its own
    price list. Returns (predictions, rule used)."""
    preds, sources = [], []
    for _, row in targets.iterrows():
        similar = ((known['size'] >= row['size'] / prediction.SIZE_MATCH_RATIO)
                   & (known['size'] <= row['size'] * prediction.SIZE_MATCH_RATIO)).to_numpy()
        same_generic = ((known['generic_product_type'] == row['generic_product_type'])
                        & (known['channel'] == row['channel'])).to_numpy()
        rules = (('generic+size', same_generic & similar), ('generic', same_generic),
                 ('subindustry+size', (known['subindustry'] == row['subindustry']).to_numpy() & similar),
                 ('channel+size', (known['channel'] == row['channel']).to_numpy() & similar))
        for name, mask in rules:
            if mask.any():
                preds.append(float(known.loc[mask, 'target'].median()))
                sources.append(name)
                break
        else:
            preds.append(np.nan)
            sources.append('')
    return np.array(preds, dtype=float), sources


def ratio_for(ratios, channel, kind, size):
    """The most specific calibration ratio of a SKU: (channel, size band), else channel, else all."""
    return ratios.get((channel, size_bucket(kind, size)), ratios.get(channel, ratios['']))


def _records(rows, scenario, target_name, method, preds, extra=None):
    out = pd.DataFrame({
        'scenario': scenario, 'target': target_name, 'method': method,
        'kind': rows['kind'].values, 'id': rows['id'].values,
        'type_of_product': rows['type_of_product'].values, 'subindustry': rows['subindustry'].values,
        'channel': rows['channel'].values, 'coverage': rows['coverage'].values,
        'size': rows['size'].values, 'actual': rows['target'].values, 'predicted': preds,
    })
    for column, values in (extra or {}).items():
        out[column] = values
    return out


def run_benchmark(frames, products, n_splits=DEFAULT_FOLDS, n_estimators=None, report=None):
    """Part 2: one long frame of predictions (`scenario`, `target`, `method`, `id`, `actual`,
    `predicted`, ...). `frames` is the output of `build_training_frames`; `products` the catalog to
    predict (`wayakit_products_to_predict_odoo.csv`); `report` (optional) adds `in_sample` rows."""
    records = []
    elasticities_all = training.size_elasticities(frames['vol_collapsed'])
    for kind, (size_col, target_col, train_key, cleaned_key, _) in KINDS.items():
        train = frames[train_key]
        market = market_frame(frames[cleaned_key], size_col, target_col)
        if train.empty or market.empty:
            continue
        skus = wayakit_skus(train, products, kind, market)
        skus['id'] = skus['Product_ID']
        # Competitor target: every market row (one competitor product), its own type's row count.
        comp = market.copy()
        comp['kind'], comp['id'], comp['target'] = kind, [f'{kind}-{i}' for i in range(len(comp))], comp['price_per_unit']
        comp[size_col] = comp['size']
        counts = market['type_of_product'].value_counts()
        comp['coverage'] = np.where(comp['type_of_product'].map(counts).fillna(0) >= 3, '3+ rows', '<3 rows')

        own_median, _ = median_predictions(skus, market, kind, elasticities_all, borrow=False)
        for held in held_type_folds(train['type_of_product'], n_splits):
            test_skus = skus[skus['type_of_product'].isin(held)]
            train_skus = skus[~skus['type_of_product'].isin(held)]
            train_anchors = own_median[~skus['type_of_product'].isin(held).to_numpy()]
            ratios = calibration_ratios(train_skus, train_anchors)
            size_ratios = calibration_ratios(train_skus, train_anchors, by_size=True)

            def ratio_of(rows, table=ratios):
                return np.array([ratio_for(table, c, kind, s) for c, s in zip(rows['channel'], rows['size'])])

            # quotes_out: the held-out types' quotes leave training, their competitor rows stay.
            if len(test_skus):
                model, columns = fit_forest(fold_training_rows(train, held, 'quotes_out'), size_col, target_col, n_estimators)
                held_mask = skus['type_of_product'].isin(held).to_numpy()
                records.append(_records(test_skus, 'quotes_out', 'wayakit_quote', 'rf',
                                        predict_forest(model, columns, test_skus, size_col)))
                records.append(_records(test_skus, 'quotes_out', 'wayakit_quote', 'median_adj', own_median[held_mask]))
                records.append(_records(test_skus, 'quotes_out', 'wayakit_quote', 'median_adj_cal',
                                        own_median[held_mask] * ratio_of(test_skus)))
                records.append(_records(test_skus, 'quotes_out', 'wayakit_quote', 'median_adj_cal_size',
                                        own_median[held_mask] * ratio_of(test_skus, size_ratios)))
                lookup, lookup_rules = wayakit_lookup(test_skus, train_skus)
                records.append(_records(test_skus, 'quotes_out', 'wayakit_quote', 'wayakit_lookup', lookup,
                                        {'comparables': lookup_rules}))

            # type_out: every row of the held-out types leaves training; comparables are borrowed.
            test_comp = comp[comp['type_of_product'].isin(held)]
            if not len(test_skus) and not len(test_comp):
                continue
            fold_train = fold_training_rows(train, held, 'type_out')
            if fold_train.empty:
                continue
            model, columns = fit_forest(fold_train, size_col, target_col, n_estimators)
            fold_market = market[~market['type_of_product'].isin(held)]
            collapsed = frames['vol_collapsed']
            fold_elasticities = (training.size_elasticities(collapsed[~collapsed['type_of_product'].isin(held)])
                                 if kind == 'volume' else None)
            for rows, target_name in ((test_skus, 'wayakit_quote'), (test_comp, 'competitor_row')):
                if rows.empty:
                    continue
                borrowed, sources = median_predictions(rows, fold_market, kind, fold_elasticities, borrow=True)
                records.append(_records(rows, 'type_out', target_name, 'rf', predict_forest(model, columns, rows, size_col)))
                records.append(_records(rows, 'type_out', target_name, 'median_adj', borrowed, {'comparables': sources}))
                if target_name == 'wayakit_quote':
                    records.append(_records(rows, 'type_out', target_name, 'median_adj_cal', borrowed * ratio_of(rows),
                                            {'comparables': sources}))
                    records.append(_records(rows, 'type_out', target_name, 'median_adj_cal_size',
                                            borrowed * ratio_of(rows, size_ratios), {'comparables': sources}))
                    lookup, lookup_rules = wayakit_lookup(rows, train_skus)
                    records.append(_records(rows, 'type_out', target_name, 'wayakit_lookup', lookup,
                                            {'comparables': lookup_rules}))

        if report is not None:
            data = report_unit_prices(report)
            data = data[data['priced']].drop_duplicates('Product_ID').set_index('Product_ID')
            in_report = skus[skus['Product_ID'].isin(data.index)]
            for method, column in (('report_model', 'model_pu'), ('report_final', 'final_pu')):
                records.append(_records(in_report, 'in_sample', 'wayakit_quote', method,
                                        data.loc[in_report['Product_ID'], column].to_numpy(dtype=float)))
            records.append(_records(in_report, 'in_sample', 'wayakit_quote', 'median_adj',
                                    own_median[skus['Product_ID'].isin(data.index).to_numpy()]))
    if not records:
        return pd.DataFrame()
    return pd.concat(records, ignore_index=True)


def error_metrics(actual, predicted):
    """MAPE, median absolute % error, median signed % error and the row count, in percent."""
    actual = np.asarray(actual, dtype=float)
    predicted = np.asarray(predicted, dtype=float)
    valid = np.isfinite(actual) & np.isfinite(predicted) & (actual > 0)
    if not valid.any():
        return {'n': 0, 'mape': np.nan, 'mdape': np.nan, 'median_signed_pct': np.nan}
    signed = (predicted[valid] - actual[valid]) / actual[valid]
    return {'n': int(valid.sum()), 'mape': round(100 * float(np.mean(np.abs(signed))), 1),
            'mdape': round(100 * float(np.median(np.abs(signed))), 1),
            'median_signed_pct': round(100 * float(np.median(signed)), 1)}


def common_rows(predictions):
    """Keeps, per scenario and target, only the rows every method of that scenario predicts (a
    finite, positive prediction), so the methods are compared on the same rows."""
    ok = np.isfinite(predictions['predicted']) & (predictions['predicted'] > 0)
    keyed = predictions.assign(_ok=ok)
    methods = keyed.groupby(['scenario', 'target'])['method'].transform('nunique')
    good = keyed[keyed['_ok']].groupby(['scenario', 'target', 'kind', 'id'])['method'].transform('nunique')
    keyed['_methods_ok'] = good.reindex(keyed.index).fillna(0)
    return predictions[(keyed['_methods_ok'] == methods) & keyed['_ok']].copy()


def summarise(predictions):
    """The metrics table: per scenario, target and method, overall ('all'), per subindustry and
    channel, and per market coverage, on `common_rows`."""
    data = common_rows(predictions)
    rows = []
    for group_name, keys in SUMMARY_GROUPS.items():
        by = ['scenario', 'target', 'method'] + keys
        for values, group in data.groupby(by):
            values = values if isinstance(values, tuple) else (values,)
            label = dict(zip(by, values))
            rows.append({'scenario': label['scenario'], 'target': label['target'], 'method': label['method'],
                         'group': group_name,
                         'subindustry': label.get('subindustry', ''), 'channel': label.get('channel', ''),
                         'coverage': label.get('coverage', ''),
                         **error_metrics(group['actual'], group['predicted'])})
    return pd.DataFrame(rows)


def compare_to_rf(predictions, n_boot=BOOTSTRAP_SAMPLES, seed=0):
    """Paired comparison of each method with `rf` on `common_rows`, per scenario and target:
    MdAPE of both, the difference (method - rf, in points) with a 95 % bootstrap interval over the
    rows, and the share of rows where `rf` is closer. A difference whose interval excludes 0 is not
    noise from the sample."""
    data = common_rows(predictions)
    data = data.assign(ape=np.abs(data['predicted'] - data['actual']) / data['actual'])
    rng = np.random.default_rng(seed)
    rows = []
    for (scenario, target), group in data.groupby(['scenario', 'target']):
        wide = group.pivot_table(index=['kind', 'id'], columns='method', values='ape')
        if 'rf' not in wide:
            continue
        rf = wide['rf'].to_numpy()
        samples = rng.integers(0, len(rf), size=(n_boot, len(rf)))
        for method in wide.columns.drop('rf'):
            other = wide[method].to_numpy()
            diffs = np.median(other[samples], axis=1) - np.median(rf[samples], axis=1)
            rows.append({'scenario': scenario, 'target': target, 'method': method, 'n': len(rf),
                         'mdape_method': round(100 * float(np.median(other)), 1),
                         'mdape_rf': round(100 * float(np.median(rf)), 1),
                         'mdape_diff_pts': round(100 * float(np.median(other) - np.median(rf)), 1),
                         'ci95_low_pts': round(100 * float(np.quantile(diffs, 0.025)), 1),
                         'ci95_high_pts': round(100 * float(np.quantile(diffs, 0.975)), 1),
                         'rf_closer_pct': round(100 * float(np.mean(rf < other)), 1)})
    return pd.DataFrame(rows)


def load_inputs(input_dir):
    """The four training files of `2_train_models.py` from `input_dir`."""
    missing = [name for name in INPUT_FILES.values() if not os.path.exists(os.path.join(input_dir, name))]
    if missing:
        raise FileNotFoundError(f"Missing in {input_dir}: {missing}")
    return {key: pd.read_csv(os.path.join(input_dir, name)) for key, name in INPUT_FILES.items()}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Phase 0 benchmark (offline): rules vs model, and RandomForest "
                                                 "vs size-adjusted median of comparables with whole types held out.")
    parser.add_argument('--input_dir', required=True, help="Folder with the four training CSVs of 2_train_models.py.")
    parser.add_argument('--report', help="The run's wayakit_prediction_report.csv (part 1 and in-sample rows).")
    parser.add_argument('--output_dir', required=True, help="Where the result CSVs are written (git-ignored data/).")
    parser.add_argument('--folds', type=int, default=DEFAULT_FOLDS, help="GroupKFold splits over the types.")
    parser.add_argument('--trees', type=int, default=None, help="Trees per forest (default: RF_PARAMS).")
    parser.add_argument('--today', default=None, help="Reference date of the quote recency weights (YYYY-MM-DD).")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    os.makedirs(args.output_dir, exist_ok=True)
    report = pd.read_csv(args.report) if args.report else None
    if report is not None:
        table = rules_vs_model(report)
        table.to_csv(os.path.join(args.output_dir, 'report_rules_vs_model.csv'), index=False)
        logger.info("Rules vs model (part 1):\n" + table.to_string(index=False))

    inputs = load_inputs(args.input_dir)
    today = pd.Timestamp(args.today).date() if args.today else datetime.now(timezone.utc).date()
    frames = training.build_training_frames(inputs['quotes'], inputs['products'], inputs['vol'], inputs['unit'], today)
    predictions = run_benchmark(frames, inputs['products'], args.folds, args.trees, report)
    if predictions.empty:
        raise ValueError("No predictions: no Wayakit quotes or competitor rows to evaluate.")
    predictions.to_csv(os.path.join(args.output_dir, 'benchmark_predictions.csv'), index=False)
    summary = summarise(predictions)
    summary.to_csv(os.path.join(args.output_dir, 'benchmark_summary.csv'), index=False)
    overall = summary[summary['group'].isin(['all', 'coverage'])]
    logger.info("Benchmark (part 2):\n" + overall.to_string(index=False))
    versus = compare_to_rf(predictions)
    versus.to_csv(os.path.join(args.output_dir, 'benchmark_vs_rf.csv'), index=False)
    logger.info("Each method vs the RandomForest (paired bootstrap):\n" + versus.to_string(index=False))
    return summary


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logger.exception("Phase 0 benchmark failed.")
        sys.exit(1)
