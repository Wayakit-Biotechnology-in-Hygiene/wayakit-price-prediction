# Phase 0 benchmark: does the RandomForest beat a size-adjusted median of comparables?

Phase 0 ("Medir") of the model-improvement plan approved by Mafer on 2026-12-06 (Claude Doc
"Price Intelligence: cómo mejorar la predicción de precios", section "Plan de mejora por fases").
Offline only: no Odoo, AWS, Apify or Bedrock call; production is untouched. Measured on 2026-12-07.

**Conclusion.** The RandomForest beats the size-adjusted median of comparable competitor rows in
every scenario on both datasets, by 10 to 25 points of median absolute % error, and the gap is
larger than the sampling noise (95 % bootstrap interval above 0) in every main-dataset comparison.
A per-channel or per-size "Wayakit vs market" position does not close the gap: the competitor
median is a poor anchor for Wayakit's own approved prices, whose level and size curve differ from
the market's (4 L cans at a fifth of the market's median price per liter or less; 20 mL sachets
far above it). When a whole type has no data at all, a no-ML lookup of Wayakit's own prices of the
same generic product ties the forest. The forest is still imprecise in absolute terms (33 to 48 %
median error out of sample against 6 % in sample): it reproduces Wayakit's past quotes when it has
seen them and is only a rough guide when it has not. Recommendation for Phase 2 in the last section.

## How it was measured

Script: [`ml_model/benchmark_phase0.py`](../ml_model/benchmark_phase0.py) (tests:
`tests/unit/test_benchmark_phase0.py`). It reuses `2_train_models.py` (`build_training_frames`,
`encode_features`, `RF_PARAMS`, `size_elasticities`: same preprocessing, implausible sizes, variant
collapse, p10-p90 trimming and quote recency weights) and `3_predicted_prices.py` (`market_band`,
`elasticity_for`). The training refactor that exposes those functions does not change what `main`
trains.

Data (git-ignored, in the main checkout's `data/`):

- **Main: the 2026-11-29 run** (the prices uploaded to Odoo KSA on 2026-11-29). Its training inputs
  were not archived, so they were rebuilt with the current `1a` and `1b` from the same sources the
  instance used: `run_2026-11-26_gogreen_aerosense/scraper/competitors_complete.csv` plus the
  2026-11-24 Odoo reads (`run_2026-11-24_dryrun/ml_model/`: competitor products, catalog, quotes).
  Result in `data/phase0/inputs_2026-11-29/`: 1,232 SKUs to predict (the report has 1,232 rows),
  4,595 volumetric and 304 per-piece competitor rows. The report is
  `run_2026-11-29_instance/wayakit_prediction_report.csv`.
- **Second check: the F1 data** (`f1_before_2026-11-15/`, the 2026-11-14 run, before every F-phase
  fix), with its own processed files and report.

The quotes of both datasets predate `Order_date` (2026-12-06), so every quote weighs 1 here.

Target and scenarios:

- **Wayakit quote** (the reference the plan asked for): each SKU's median approved quote price per
  liter or per piece. 180 SKUs with quotes in the main data (124 Home B2C, 28 Facilities
  management, 16 Pets, the rest under 8 each; 3 per-piece SKUs), 84 in F1.
- `GroupKFold` (5 folds) by `type_of_product`: each fold holds out whole types.
  - `quotes_out`: the held-out types' quotes leave training; their competitor rows stay. This is
    production's case for a SKU or type without quote history (every predicted type has competitor
    rows).
  - `type_out`: every row of the held-out types leaves training, including the competitor rows, so
    the median borrows comparables (same generic product type and channel, else subindustry and
    channel, else channel).
  - `in_sample`: the uploaded report itself (the production model saw every quote).
- **Competitor row** (`type_out` only): every trimmed, single-product competitor row of the held-out
  types, predicted without any row of its type.

Methods:

| Method | What it is |
|---|---|
| `rf` | The production RandomForest, refitted per fold |
| `median_adj` | `market_band`'s median: similar-size rows (half to double) when there are 3, else every row adjusted to the SKU's size with the channel's measured elasticity |
| `median_adj_cal` | `median_adj` × the median Wayakit-to-market ratio of the training SKUs of the same channel (an "anchor × position" proxy) |
| `median_adj_cal_size` | The same ratio learned per channel and size band (≤0.1 L, ≤1 L, ≤5 L, larger): position plus Wayakit's own size curve |
| `wayakit_lookup` | No model: median price per unit of Wayakit's training SKUs of the same generic product type and channel at a similar size (Wayakit sells one liquid under several subindustries) |
| `report_model` / `report_final` | The report's model price per unit and its final price per unit (`predicted_price` / size) |

Metrics: MAPE, median absolute % error (MdAPE), median signed % error (positive: the method prices
above the target), the row count, and a paired bootstrap (2,000 samples) of the MdAPE difference with
the forest. Methods are compared on the same rows.

## 1. How often the rules override the model (2026-11-29 report)

Of 1,206 priced SKUs, the final price per unit is more than 10 % away from the model's for
**222 (18.4 %)**: 170 lowered (mostly clamped to the market band) and 52 raised; among those the
median change is 26 %. **447 (37.1 %) are model-only** (fewer than 3 market rows, no band), almost
all B2B: 446 of 665 B2B SKUs (67 %) against 1 of 541 B2C SKUs. F1 check: 19.4 % moved more than 10 %
and 20.8 % model-only.

| Subindustry | Channel | Priced SKUs | Moved >10 % | Model-only |
|---|---|---|---|---|
| Airports | B2B | 8 | 1 | 8 (100 %) |
| Automotive | B2C | 89 | 13 (15 %) | 0 |
| Aviation | B2B | 50 | 0 | 50 (100 %, all held) |
| Facilities management | B2B | 104 | 21 (20 %) | 55 (53 %) |
| Faith | B2B | 61 | 14 (23 %) | 41 (67 %) |
| Gyms | B2B | 56 | 11 (20 %) | 40 (71 %) |
| Healthcare | B2B | 80 | 6 (8 %) | 36 (45 %) |
| Home | B2C | 430 | 86 (20 %) | 1 |
| Hotels | B2B | 108 | 21 (19 %) | 76 (70 %) |
| Industrial facilities | B2B | 68 | 18 (26 %) | 40 (59 %) |
| Pets | B2C | 22 | 6 (27 %) | 0 |
| Restaurants | B2B | 74 | 13 (18 %) | 60 (81 %) |
| Spas and salons | B2B | 56 | 12 (21 %) | 40 (71 %) |
| **Total** | | **1,206** | **222 (18.4 %)** | **447 (37.1 %)** |

So in B2C the band (the rules) decides a fifth of the prices and the model the rest inside the
band; in B2B two thirds of the prices are the model alone.

## 2. Benchmark (main dataset, 2026-11-29)

MdAPE in %, with MAPE in brackets; n = rows compared.

| Scenario | Target | n | `rf` | `median_adj` | `median_adj_cal` | `median_adj_cal_size` | `wayakit_lookup` |
|---|---|---|---|---|---|---|---|
| quotes_out | Wayakit quote | 179 | **33.2** (67) | 58.2 (148) | 42.9 (104) | 50.9 (140) | 44.6 (66) |
| type_out | Wayakit quote | 183 | **42.4** (63) | 69.5 (162) | 54.8 (116) | 57.2 (161) | 44.2 (65) |
| type_out | Competitor row | 3,360 | **39.6** (64) | 55.4 (117) | | | |
| in_sample | Wayakit quote | 180 | `report_model` 6.0 (12), `report_final` 10.2 (29), `median_adj` 58.3 (148) | | | | |

Difference with the forest (method minus `rf`, MdAPE points, 95 % bootstrap interval):

| Scenario | Target | `median_adj` | `median_adj_cal` | `median_adj_cal_size` | `wayakit_lookup` |
|---|---|---|---|---|---|
| quotes_out | Wayakit quote | +25.0 [13.8, 35.4] | +9.8 [0.3, 16.3] | +17.8 [6.6, 25.5] | +11.4 [0.3, 17.6] |
| type_out | Wayakit quote | +27.1 [7.7, 48.4] | +12.4 [2.1, 20.7] | +14.8 [6.8, 26.1] | +1.8 [−5.6, 6.0] |
| type_out | Competitor row | +15.8 [13.9, 18.4] | | | |

F1 second check (84 SKUs, 1,633 competitor rows): same ranking. `quotes_out` forest 37.6 against
53.3 calibrated (+15.7 [5.1, 29.4]); `type_out` forest 48.2 against 53.9 calibrated (+5.7
[−11.6, 27.2], not distinguishable on 82 SKUs) and 57.0 for the lookup; competitor rows 46.5 against
62.7.

By subindustry (main data, `quotes_out`, MdAPE): Home B2C (124 SKUs) forest 35.7, calibrated median
43.2, lookup 46.8; Facilities management B2B (27) forest 17.1, calibrated median 41.2, lookup 22.4;
Pets B2C (16) forest 41.6, calibrated median 39.0; Automotive B2C (6) forest 69.1, calibrated median
38.6. The other subindustries have 4 SKUs or fewer. By market coverage: on the 15 SKUs whose type
has fewer than 3 market rows (the model-only case) the forest's MdAPE is 19.6 against 41.7 for the
calibrated median and 26.0 for the lookup. Full tables in `data/phase0/<dataset>/`.

What the numbers say:

- **The raw market median is far from Wayakit's prices** (it prices 32 % above the median quote,
  with errors over 100 % on bulk sizes): Wayakit's approved prices sit below the market median and
  fall faster with size. A position learned per channel removes the level bias (signed error about
  0) but not the spread; learning it per size band makes it worse (too few SKUs per band).
- **The forest's advantage comes mostly from Wayakit's own quotes.** With the type's quotes in
  training (`in_sample`) it is within 6 % of them: it memorises past quotes, which the random 80/20
  holdout of `train_and_evaluate` cannot show. Without them it falls to 33 % (type's competitor rows
  known) or 42 % (nothing of the type known), and in that last case a plain lookup of Wayakit's own
  price list for the same generic product does as well.
- **The final price (`report_final`) stays close to past quotes** for quoted SKUs (10 % median gap):
  the band moves the price of quoted SKUs less than the gap between the market and the quotes. Only
  180 of the 1,206 priced SKUs have quotes, so the other 85 % are priced by what the forest learned
  from the quoted ones.
- **Caveat on the competitor-row target in B2B.** The B2B stores (GoGreen, OfficeSupply, Fine,
  AeroSense) are searched per subindustry, so the same catalog row appears under the types of
  Faith, Gyms, Hotels, Industrial facilities, Spas and salons: holding out a type does not hide its
  rows, and both methods score about 0 % there. The competitor-row result is carried by the B2C rows
  (Home 1,745, Automotive 725, Pets 323), where the forest also wins (Home 50.8 against 69.3). For
  competitor rows the forest also uses the brand (`company`), which a Wayakit SKU never has.

## Recommendation for Phase 2

**Keep the RandomForest as the estimator; do not replace it with "competitor median × size curve ×
position".** That replacement is Phase 2's success criterion ("beats the RandomForest on the Phase 0
benchmark, holding out whole types") and on this data it loses by 10 to 15 points even with the
best position we could learn. Instead, mixed:

1. Phase 1 stays: the band (market minimum and ceiling quantile) is the explicit, auditable position.
   The benchmark shows it is a constraint, not an estimator.
2. The "anchor" for a SKU or type without quotes should come from Wayakit's own price ladder of the
   same generic product (the lookup ties the forest there), with the market band around it, not from
   the competitor median.
3. Measure the forest honestly: replace the random 80/20 holdout in `train_and_evaluate` with this
   leave-type-out evaluation, and judge any model change (log price target, LightGBM, quantiles for
   Phase 3) on `ml_model/benchmark_phase0.py` before the ML differential.
4. Do not trust the model-only B2B prices (67 % of B2B): their out-of-sample median error is 20 to 40 %.
   Phase 3's uncertainty flag should start there.

Limits: 180 quoted SKUs (124 Home); quotes are negotiated prices, so "error" against them is distance
to Wayakit's past pricing, not to the right price; the 2026-11-29 training inputs were rebuilt, not
archived (the 1,232 SKUs match the report; the competitor rows follow the rules in force that day).
Reproduce with:

```bash
python ml_model/benchmark_phase0.py --input_dir data/phase0/inputs_2026-11-29/ml_model --report data/run_2026-11-29_instance/wayakit_prediction_report.csv --output_dir data/phase0/run_2026-11-29
```
