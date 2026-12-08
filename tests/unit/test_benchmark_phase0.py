"""Phase 0 benchmark (``ml_model/benchmark_phase0.py``): rules vs model in a report, and the
leave-whole-type-out comparison of the RandomForest with the size-adjusted median of comparables.

Offline and synthetic: tiny frames, a few trees. Also checks that the training refactor it relies
on (``build_training_frames``, ``encode_features``, ``size_elasticities``) keeps ``main``'s data.
"""
import numpy as np
import pandas as pd
import pytest

from tests.conftest import load_module

bench = load_module("ml_model/benchmark_phase0.py")
training = bench.training

pytestmark = pytest.mark.unit


def report_rows():
    """Five priced SKUs and one without a size, in the pre-2026-11-30 layout (no model column)."""
    return pd.DataFrame([
        # model 10/L, final 10/L -> unchanged
        dict(Product_ID='A', subindustry='Home', volume='1.0 L', predicted_price=10.0, predicted_price_per_unit=10.0,
             has_size=True, low_confidence=False, cost_per_unit=2.0, hold_reason=np.nan, clamped_to_market=False),
        # model 10/L, final 15/L -> raised 50 %
        dict(Product_ID='B', subindustry='Home', volume='2.0 L', predicted_price=30.0, predicted_price_per_unit=10.0,
             has_size=True, low_confidence=False, cost_per_unit=2.0, hold_reason=np.nan, clamped_to_market=False),
        # model 10/L, final 5/L -> lowered 50 %, clamped
        dict(Product_ID='C', subindustry='Home', volume='1.0 L', predicted_price=5.0, predicted_price_per_unit=10.0,
             has_size=True, low_confidence=False, cost_per_unit=1.0, hold_reason=np.nan, clamped_to_market=True),
        # B2B model-only and held, 1.05x -> not over 10 %
        dict(Product_ID='D', subindustry='Aviation', volume='4 units', predicted_price=42.0, predicted_price_per_unit=10.0,
             has_size=True, low_confidence=True, cost_per_unit=1.0, hold_reason='model-only price', clamped_to_market=False),
        # B2B at the margin floor (cost / 0.70)
        dict(Product_ID='E', subindustry='Hotels', volume='1.0 L', predicted_price=14.29, predicted_price_per_unit=14.0,
             has_size=True, low_confidence=False, cost_per_unit=10.0, hold_reason=np.nan, clamped_to_market=False),
        dict(Product_ID='F', subindustry='Hotels', volume='nan', predicted_price=3.0, predicted_price_per_unit=0.0,
             has_size=False, low_confidence=False, cost_per_unit=2.0, hold_reason=np.nan, clamped_to_market=False),
    ])


def test_report_unit_prices_reads_both_report_layouts():
    old = bench.report_unit_prices(report_rows())
    assert old.loc[1, 'model_pu'] == 10.0 and old.loc[1, 'final_pu'] == 15.0
    assert list(old['priced']) == [True, True, True, True, True, False]
    new = report_rows().assign(model_price_per_unit=8.0)
    assert bench.report_unit_prices(new).loc[1, 'model_pu'] == 8.0


def test_rules_vs_model_counts_per_subindustry_and_channel():
    table = bench.rules_vs_model(report_rows()).set_index(['subindustry', 'channel'])
    home = table.loc[('Home', 'B2C')]
    assert home['priced_skus'] == 3
    assert home['rules_change_gt10'] == 2 and home['raised_gt10'] == 1 and home['lowered_gt10'] == 1
    assert home['clamped_to_market'] == 1 and home['median_abs_change_pct_of_changed'] == 50.0
    aviation = table.loc[('Aviation', 'B2B')]
    assert aviation['model_only'] == 1 and aviation['held'] == 1 and aviation['rules_change_gt10'] == 0
    assert table.loc[('Hotels', 'B2B'), 'at_margin_floor'] == 1
    assert table.loc[('Hotels', 'B2B'), 'priced_skus'] == 1  # the SKU without a size is left out
    total = table.loc[('TOTAL', 'ALL')]
    assert total['priced_skus'] == 5 and total['rules_change_gt10'] == 2 and total['rules_change_gt10_pct'] == 40.0


def test_model_only_falls_back_to_competitor_count_in_old_reports():
    old = report_rows().drop(columns='low_confidence').assign(competitors_count=[5, 5, 5, 1, 2, 0])
    table = bench.rules_vs_model(old).set_index(['subindustry', 'channel'])
    assert table.loc[('TOTAL', 'ALL'), 'model_only'] == 2


def test_folds_hold_out_every_type_exactly_once():
    types = ['t1'] * 5 + ['t2'] * 3 + ['t3', 't4', 't5', 't6', 't7']
    folds = bench.held_type_folds(types, n_splits=3)
    assert len(folds) == 3
    seen = [t for fold in folds for t in fold]
    assert sorted(seen) == sorted(set(types))


def test_fold_training_rows_drop_the_held_types():
    train = pd.DataFrame({'type_of_product': ['a', 'a', 'b', 'b'],
                          'company': ['Wayakit', 'Brand', 'Wayakit', 'Brand']})
    quotes_out = bench.fold_training_rows(train, {'a'}, 'quotes_out')
    assert list(zip(quotes_out['type_of_product'], quotes_out['company'])) == [('a', 'Brand'), ('b', 'Wayakit'), ('b', 'Brand')]
    type_out = bench.fold_training_rows(train, {'a'}, 'type_out')
    assert set(type_out['type_of_product']) == {'b'}
    with pytest.raises(ValueError):
        bench.fold_training_rows(train, {'a'}, 'other')


def test_error_metrics():
    metrics = bench.error_metrics([10, 10, 20, np.nan], [11, 5, 20, 3])
    assert metrics == {'n': 3, 'mape': round(100 * (0.1 + 0.5 + 0) / 3, 1), 'mdape': 10.0, 'median_signed_pct': 0.0}
    assert bench.error_metrics([0], [1])['n'] == 0


def test_size_bucket_and_calibration_ratios():
    assert bench.size_bucket('volume', 0.02) == 'sachet <=0.1 L'
    assert bench.size_bucket('volume', 0.7) == 'bottle <=1 L'
    assert bench.size_bucket('volume', 20) == 'bulk >5 L'
    assert bench.size_bucket('units', 20) == 'pieces'
    skus = pd.DataFrame({'channel': ['B2C'] * 4 + ['B2B'], 'kind': 'volume',
                         'size': [0.7, 0.7, 0.7, 4.0, 4.0], 'target': [5.0, 6.0, 7.0, 6.0, 1.0]})
    anchors = np.array([10.0, 10.0, 10.0, 10.0, np.nan])
    ratios = bench.calibration_ratios(skus, anchors, by_size=True)
    assert ratios['B2C'] == 0.6 and ratios[''] == 0.6 and 'B2B' not in ratios
    assert ratios[('B2C', 'bottle <=1 L')] == 0.6
    assert ('B2C', 'can <=5 L') not in ratios  # one SKU only
    assert bench.ratio_for(ratios, 'B2C', 'volume', 4.0) == 0.6
    assert bench.ratio_for(ratios, 'B2B', 'volume', 4.0) == 0.6  # falls back to every SKU


def market(rows):
    return pd.DataFrame(rows, columns=['type_of_product', 'generic_product_type', 'subindustry', 'industry',
                                       'channel', 'company', 'price_per_unit', 'size'])


def test_median_predictions_use_the_type_or_borrow_neighbours():
    rows = market([
        ['t1', 'g1', 'Home', 'H', 'B2C', 'x', 10.0, 1.0],
        ['t1', 'g1', 'Home', 'H', 'B2C', 'x', 20.0, 1.0],
        ['t1', 'g1', 'Home', 'H', 'B2C', 'x', 30.0, 1.0],
        ['t2', 'g1', 'Home', 'H', 'B2C', 'x', 100.0, 1.0],
        ['t3', 'g9', 'Home', 'H', 'B2C', 'x', 7.0, 1.0],
        ['t4', 'g8', 'Hotels', 'H', 'B2B', 'x', 3.0, 1.0],
    ])
    targets = pd.DataFrame({'type_of_product': ['t1', 't5'], 'generic_product_type': ['g1', 'g7'],
                            'subindustry': ['Home', 'Hotels'], 'channel': ['B2C', 'B2B'], 'size': [1.0, 1.0]})
    own, sources = bench.median_predictions(targets, rows, 'volume', None, borrow=False)
    assert own[0] == 20.0 and np.isnan(own[1]) and sources == ['type', '']
    borrowed, sources = bench.median_predictions(targets, rows, 'volume', None, borrow=True)
    # t1's own rows are never used: the same generic type (t2) is borrowed.
    assert borrowed[0] == 100.0 and sources[0] == 'generic_product_type+channel'
    assert borrowed[1] == 3.0 and sources[1] == 'subindustry+channel'


def test_wayakit_lookup_prefers_the_same_generic_type_at_a_similar_size():
    known = pd.DataFrame({'generic_product_type': ['g1', 'g1', 'g2'], 'channel': 'B2C',
                          'subindustry': 'Home', 'size': [0.7, 4.0, 0.7], 'target': [30.0, 10.0, 50.0]})
    targets = pd.DataFrame({'generic_product_type': ['g1', 'g1', 'g3'], 'channel': 'B2C',
                            'subindustry': 'Home', 'size': [0.5, 20.0, 0.7]})
    preds, rules = bench.wayakit_lookup(targets, known)
    assert list(preds) == [30.0, 20.0, 40.0]
    assert rules == ['generic+size', 'generic', 'subindustry+size']


# --- End to end on synthetic training files ------------------------------------------------------

def synthetic_inputs(seed=0):
    """Three generic types x two subindustries, competitor rows at three sizes, Wayakit quotes."""
    rng = np.random.default_rng(seed)
    products, quotes, vol = [], [], []
    base = {'g1': 40.0, 'g2': 20.0, 'g3': 60.0}
    for sub, channel_factor in (('Home', 1.0), ('Hotels', 0.6)):
        for generic, price in base.items():
            type_name = f'{sub[:3]}-{generic}'
            for size in (0.7, 4.0):
                pid = f'FP-{type_name}-{size}'
                products.append({'create_date': '2026-01-01', 'Product_ID': pid, 'Product_Name': pid,
                                 'Volume_Liters': size, 'Pack_quantity_Units': 0, 'Type_of_product': type_name,
                                 'Generic product type': generic, 'SubIndustry': sub, 'Industry': 'Households',
                                 'Unit_cost_SAR': 1.0})
                per_liter = price * channel_factor * 0.5 * size ** -0.4
                for _ in range(2):
                    quotes.append({'Product_ID': pid, 'Description': pid,
                                   'approved_quote_price': round(per_liter * size * rng.uniform(0.9, 1.1), 2)})
            for size in (0.5, 1.0, 5.0):
                for brand in ('b1', 'b2', 'b3'):
                    per_liter = price * channel_factor * size ** -0.4 * rng.uniform(0.8, 1.2)
                    vol.append({'industry': 'Households', 'subindustry': sub, 'type_of_product': type_name,
                                'generic_product_type': generic, 'price_sar': round(per_liter * size, 2),
                                'company': brand, 'unit_of_measurement': 'l', 'total_quantity': size,
                                'channel': 'B2C' if sub == 'Home' else 'B2B', 'is_multipack': False,
                                'origin': 'unknown', 'source_channel': '', 'volume_liters': size,
                                'price_per_liter': round(per_liter * size, 2) / size})
    # A pieces type with competitor rows only (no Wayakit SKU of that kind to evaluate).
    unit = pd.DataFrame([{'industry': 'Households', 'subindustry': 'Home', 'type_of_product': 'Ho-cloth',
                          'generic_product_type': 'cloth', 'price_sar': 10.0 * pieces, 'company': brand,
                          'unit_of_measurement': 'units', 'total_quantity': pieces, 'channel': 'B2C',
                          'is_multipack': False, 'origin': 'unknown', 'source_channel': '', 'price_per_item': 10.0}
                         for pieces, brand in ((1, 'b1'), (5, 'b2'), (10, 'b3'))])
    return pd.DataFrame(quotes), pd.DataFrame(products), pd.DataFrame(vol), unit


def test_build_training_frames_marks_wayakit_rows_with_their_sku():
    quotes, products, vol, unit = synthetic_inputs()
    frames = training.build_training_frames(quotes, products, vol, unit, pd.Timestamp('2026-12-07').date())
    train = frames['train_vol']
    wayakit = train[train['company'] == 'Wayakit']
    assert len(wayakit) == len(quotes) and wayakit['Product_ID'].notna().all()
    assert train.loc[train['company'] != 'Wayakit', 'Product_ID'].isna().all()
    # Product_ID is never a feature.
    assert not any(column.startswith('Product_ID') for column in training.encode_features(train, 'volume_liters'))
    elasticities = training.size_elasticities(frames['vol_collapsed'])
    assert set(elasticities) == {'', 'B2B', 'B2C'}
    assert all(training.ELASTICITY_BOUNDS[0] <= b <= training.ELASTICITY_BOUNDS[1] for b in elasticities.values())


def test_benchmark_end_to_end_on_synthetic_data(tmp_path):
    quotes, products, vol, unit = synthetic_inputs()
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    for frame, name in ((quotes, 'wayakit_cotizations.csv'), (products, 'wayakit_products_to_predict_odoo.csv'),
                        (vol, 'competitor_volumetric_processed.csv'), (unit, 'competitor_unit_processed.csv')):
        frame.to_csv(inputs / name, index=False)
    out = tmp_path / 'out'
    summary = bench.main(['--input_dir', str(inputs), '--output_dir', str(out), '--folds', '3', '--trees', '10',
                          '--today', '2026-12-07'])
    for name in ('benchmark_predictions.csv', 'benchmark_summary.csv', 'benchmark_vs_rf.csv'):
        assert (out / name).exists()
    overall = summary[summary['group'] == 'all'].set_index(['scenario', 'target', 'method'])
    assert {'rf', 'median_adj', 'median_adj_cal', 'median_adj_cal_size', 'wayakit_lookup'} <= set(
        overall.loc[('quotes_out', 'wayakit_quote')].index)
    assert set(overall.loc[('type_out', 'competitor_row')].index) == {'rf', 'median_adj'}
    # Every Wayakit SKU is evaluated once per method, and the methods share the same rows.
    assert (overall.loc[('quotes_out', 'wayakit_quote'), 'n'] == len(products)).all()
    predictions = pd.read_csv(out / 'benchmark_predictions.csv')
    quotes_out = predictions[(predictions['scenario'] == 'quotes_out') & (predictions['method'] == 'rf')]
    assert quotes_out['id'].is_unique
    versus = pd.read_csv(out / 'benchmark_vs_rf.csv')
    assert (versus['ci95_low_pts'] <= versus['ci95_high_pts']).all()
