"""The competitors behind each suggestion (2026-12-06): market rows with identity, the lines
`3_predicted_prices.py` writes per SKU, and their upload to `product.price.suggestion.competitor`."""
import math

import numpy as np
import pandas as pd
import pytest

from pi_odoo import OdooSession
from tests.conftest import load_module
from tests.unit.test_prediction_per_unit import FakeModel, _market, _product
from tests.unit.test_price_suggestion_upload import SUG, FakeOdoo, OdooDown, _row

prediction = load_module("ml_model/3_predicted_prices.py")
training = load_module("ml_model/2_train_models.py")
up = load_module("ml_model/odoo_api_price_suggestion.py")

pytestmark = pytest.mark.unit

DETAIL = ["product", "company", "source", "url", "date", "price_sar", "origin", "source_channel"]


def _market_rows(sizes_prices, reference=None, with_detail=True):
    rows = []
    for i, (size, price) in enumerate(sizes_prices):
        row = {"type_of_product": "T0", "price_per_unit": price, "size": size,
               "is_reference": bool(reference and i in reference)}
        if with_detail:
            row.update(product=f"P{i}", company=f"B{i}", source="amazon", url=f"https://x.test/{i}",
                       date="2026-11-24", price_sar=round(price * size, 2), origin="imported", source_channel="")
        rows.append(row)
    return pd.DataFrame(rows)


def _band(rows, size, elasticity=None, ceiling_source="all"):
    band = prediction.market_band(rows, size, elasticity)
    band["ceiling_source"] = ceiling_source if band["count"] >= prediction.MIN_COMPETITORS_FOR_CLAMP else ""
    return band


# --- 2_train_models.build_market_rows ---------------------------------------------------------------

def test_market_rows_carry_the_competitor_identity_only_when_the_input_has_it():
    base = pd.DataFrame({"type_of_product": ["T0", "T0"], "price_per_liter": [10.0, 20.0],
                         "volume_liters": [1.0, 2.0], "price_sar": [10.0, 40.0], "company": ["A", "B"],
                         "is_multipack": [False, True], "origin": ["local", "imported"],
                         "source_channel": ["retail", ""]})
    plain = training.build_market_rows(base, "price_per_liter", "volume_liters")
    assert plain.columns.tolist() == training.MARKET_ROWS_COLUMNS

    rich = base.assign(comp_product=["Fake A 1 L", "Fake B 2 L"], comp_source=["noon", "amazon"],
                       comp_url=["u1", "u2"], comp_date=["2026-11-24", "2026-11-25"])
    market = training.build_market_rows(rich, "price_per_liter", "volume_liters")
    assert market.columns.tolist() == training.MARKET_ROWS_COLUMNS + list(training.MARKET_ROW_DETAIL_COLUMNS)
    assert len(market) == 1  # the multipack stays out, identity or not
    assert market.iloc[0][["product", "company", "source", "url", "date", "price_sar", "origin",
                           "source_channel"]].tolist() == ["Fake A 1 L", "A", "noon", "u1", "2026-11-24", 10.0, "local", "retail"]


# --- competitor_lines -------------------------------------------------------------------------------

def test_lines_flag_the_min_the_max_and_the_similar_size_ceiling_rows():
    rows = _market_rows([(0.1, 50.0), (0.4, 30.0), (0.5, 28.0), (0.7, 25.0), (1.0, 22.0), (5.0, 9.0)])
    band = _band(rows, 0.5)
    assert band["match"] == "size"  # 0.4, 0.5, 0.7, 1.0 are within 0.25 to 1.0 L
    lines = prediction.competitor_lines(7, "FP-1", "volume", rows, 0.5, band)
    by = {line["product"]: line for line in lines}
    assert set(by) == {"P0", "P1", "P2", "P3", "P4", "P5"}  # the complete market of the type
    assert sorted(p for p, line in by.items() if line["in_ceiling"]) == ["P1", "P2", "P3", "P4"]
    assert by["P0"]["sets_max"] and not by["P0"]["in_ceiling"]
    assert by["P5"]["sets_min"] and not by["P5"]["sets_max"]
    assert {line["report_row"] for line in lines} == {7} and {line["Product_ID"] for line in lines} == {"FP-1"}
    assert by["P2"]["price_sar"] == 14.0 and by["P2"]["url"] == "https://x.test/2"


def test_lines_without_enough_similar_rows_use_every_row_of_the_set():
    rows = _market_rows([(0.1, 50.0), (2.0, 20.0), (5.0, 9.0), (8.0, 7.0)])
    band = _band(rows, 0.5, elasticity=-0.6)
    assert band["match"] == "size_adjusted"
    lines = prediction.competitor_lines(0, "FP-1", "volume", rows, 0.5, band)
    assert len(lines) == 4 and all(line["in_ceiling"] for line in lines)
    assert [line["sets_min"] for line in lines].count(True) == 1 and [line["sets_max"] for line in lines].count(True) == 1


def test_a_reference_ceiling_lists_only_the_reference_rows_as_ceiling_rows():
    rows = _market_rows([(0.5, 30.0), (0.5, 28.0), (0.5, 12.0), (0.5, 11.0), (0.5, 10.0)], reference={2, 3, 4})
    band = _band(rows, 0.5, ceiling_source="reference")
    lines = prediction.competitor_lines(0, "FP-1", "volume", rows, 0.5, band)
    ceiling = {line["product"] for line in lines if line["in_ceiling"]}
    assert ceiling == {"P2", "P3", "P4"}
    assert {line["product"] for line in lines} == {"P0", "P1", "P2", "P3", "P4"}  # the whole market is listed
    assert not any(line["in_ceiling"] for line in lines if line["product"] in {"P0", "P1"})
    assert all(line["is_reference"] for line in lines if line["product"] in ceiling)


def test_with_fewer_than_three_rows_every_row_is_listed_and_none_is_flagged():
    rows = _market_rows([(0.5, 30.0), (0.5, 20.0)])
    lines = prediction.competitor_lines(0, "FP-1", "volume", rows, 0.5, _band(rows, 0.5))
    assert len(lines) == 2
    assert not any(line["in_ceiling"] or line["sets_min"] or line["sets_max"] for line in lines)


def test_every_market_row_is_listed_with_the_extremes_first_then_the_ceiling_rows_then_the_rest():
    prices = [(0.5 + i * 0.01, 10.0 + i) for i in range(60)]  # sizes 0.50 to 1.09 L, prices 10 to 69
    rows = _market_rows(prices)
    band = _band(rows, 0.5)
    lines = prediction.competitor_lines(0, "FP-1", "volume", rows, 0.5, band)
    assert len(lines) == 60 and len({line["product"] for line in lines}) == 60
    assert {line["product"] for line in lines[:2]} == {"P0", "P59"}
    assert all(line["sets_min"] or line["sets_max"] for line in lines[:2])
    flagged = [line["in_ceiling"] for line in lines[2:]]
    assert flagged == sorted(flagged, reverse=True)  # ceiling rows before the rest
    ceiling = [line["size"] for line in lines[2:] if line["in_ceiling"]]
    assert ceiling == sorted(ceiling)  # nearest to 0.5 L first (all rows are at or above it)


def test_a_limit_never_drops_the_flagged_rows_first():
    rows = _market_rows([(0.5 + i * 0.01, 10.0 + i) for i in range(10)])
    lines = prediction.competitor_lines(0, "FP-1", "volume", rows, 0.5, _band(rows, 0.5), limit=3)
    assert len(lines) == 3 and {line["product"] for line in lines[:2]} == {"P0", "P9"}


def test_lines_of_an_older_artifact_have_empty_competitor_columns():
    rows = _market_rows([(0.5, 30.0), (0.5, 28.0), (0.5, 25.0)], with_detail=False)
    lines = prediction.competitor_lines(0, "FP-1", "volume", rows, 0.5, _band(rows, 0.5))
    assert len(lines) == 3
    assert all(line[column] == "" for line in lines for column in DETAIL)


def test_no_market_or_band_gives_no_lines():
    assert prediction.competitor_lines(0, "FP-1", "volume", None, 0.5, None) == []
    assert prediction.competitor_lines(0, "FP-1", "volume", _market_rows([]), 0.5, None) == []


def test_generate_predictions_fills_lines_without_changing_the_report():
    rows = _market_rows([(0.4, 30.0), (0.5, 28.0), (0.7, 25.0), (1.0, 22.0)])
    products = [_product("FP-1", liters=0.5), _product("FP-2", liters=0.7, product_type="T9")]

    def run(lines):
        return prediction.generate_predictions(
            pd.DataFrame(products), FakeModel([26.0, 20.0]), FakeModel([]), ["volume_liters"], ["total_quantity"],
            rows, _market([]), vol_elasticity=None, previous_report=None, lines=lines)

    lines = []
    with_lines, without = run(lines), run(None)
    pd.testing.assert_frame_equal(with_lines, without)
    assert {line["report_row"] for line in lines} == {0}  # FP-2's type has no market rows
    assert {line["Product_ID"] for line in lines} == {"FP-1"} and {line["kind"] for line in lines} == {"volume"}
    assert len(lines) == 4


# --- the upload -------------------------------------------------------------------------------------

def _lines(**over):
    base = {"report_row": 0, "Product_ID": "FP-000", "kind": "volume", "size": 0.5, "price_per_unit": 20.0,
            "is_reference": False, "product": "Fake wash", "company": "Brand", "source": "noon",
            "url": "https://x.test/a", "date": "2026-11-24", "price_sar": 10.0, "origin": "local",
            "source_channel": "", "sets_min": True, "sets_max": False, "in_ceiling": True}
    base.update(over)
    return base


def test_competitor_records_map_the_lines_to_their_suggestions_and_skip_the_rest():
    df = pd.DataFrame([_lines(), _lines(report_row=1, kind="units", date=float("nan"), url=float("nan")),
                       _lines(report_row=9)])
    records = up.competitor_records(df, {0: 501, 1: 502})
    assert [r["suggestion_id"] for r in records] == [501, 502]  # row 9 has no suggestion (held, no size...)
    first, second = records
    assert first == {"suggestion_id": 501, "name": "Fake wash", "brand": "Brand", "source": "noon",
                     "url": "https://x.test/a", "capture_date": "2026-11-24", "price_sar": 10.0, "size": 0.5,
                     "size_uom": "L", "price_per_unit": 20.0, "origin": "local", "source_channel": "",
                     "is_reference": False, "sets_min": True, "sets_max": False, "in_ceiling": True}
    assert second["size_uom"] == "units" and second["capture_date"] is False and second["url"] == ""


def test_competitor_records_read_booleans_from_a_csv_round_trip(tmp_path):
    path = tmp_path / "lines.csv"
    pd.DataFrame([_lines(), _lines(report_row=1, sets_min=False, in_ceiling=False)]).to_csv(path, index=False)
    records = up.competitor_records(pd.read_csv(path), {0: 1, 1: 2})
    assert [(r["sets_min"], r["in_ceiling"]) for r in records] == [(True, True), (False, False)]


def test_kept_report_rows_skips_the_rows_build_records_rejected():
    df = pd.DataFrame([_row(0), _row(1, predicted_price="oops"), _row(2)])
    records, skipped = up.build_records(df)
    assert len(records) == 2 and [s[0] for s in skipped] == [2]
    assert up.kept_report_rows(df, skipped) == [0, 2]
    filtered = df.drop(index=0)  # a held row filtered out earlier keeps the report's own index
    records, skipped = up.build_records(filtered)
    assert up.kept_report_rows(filtered, skipped) == [2]


class FakeOdooWithLines(FakeOdoo):
    """FakeOdoo plus the competitor model; `unlink` of a suggestion removes its lines (cascade)."""
    LINES = "product.price.suggestion.competitor"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lines = {}

    def execute_kw(self, db, uid, token, model, method, args, kwargs=None):
        if model == self.LINES:
            self.calls.append((model, method))
            if (model, method) in self.fail:
                raise OdooDown(f"fake failure on {model}.{method}")
            assert method == "create"
            return [self._insert(self.lines, r) for r in args[0]]
        result = super().execute_kw(db, uid, token, model, method, args, kwargs)
        if model == SUG and method == "unlink":
            self.lines = {i: r for i, r in self.lines.items() if r["suggestion_id"] in self.table}
        return result


def _competitors(rows, per_row=2):
    lines = pd.DataFrame([_lines(report_row=r, product=f"C{r}-{k}") for r in rows for k in range(per_row)])
    return {"lines": lines, "rows": list(rows)}


def test_a_full_upload_creates_the_lines_right_after_the_suggestions_and_replaces_the_old_ones(tmp_path):
    odoo = FakeOdooWithLines(existing=2)
    old_ids = sorted(odoo.table)
    odoo.lines = {1: {"suggestion_id": old_ids[0]}, 2: {"suggestion_id": old_ids[1]}}
    ids_file = tmp_path / "ids.json"
    new_ids = up.upload(odoo.session(), [{"product_id_str": "A"}, {"product_id_str": "B"}], "full", str(ids_file),
                        competitors=_competitors([0, 1]))
    calls = odoo.calls
    assert calls.index((SUG, "create")) < calls.index((odoo.LINES, "create")) < calls.index((SUG, "unlink"))
    assert sorted(r["suggestion_id"] for r in odoo.lines.values()) == sorted(new_ids * 2)  # the old lines went too
    assert sorted(odoo.table) == sorted(new_ids)


def test_lines_are_created_in_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "COMPETITOR_CHUNK", 3)
    odoo = FakeOdooWithLines(existing=0)
    up.upload(odoo.session(), [{"product_id_str": "A"}, {"product_id_str": "B"}], "partial", str(tmp_path / "i.json"),
              competitors=_competitors([0, 1], per_row=4))
    assert [c for c in odoo.calls if c[0] == odoo.LINES] == [(odoo.LINES, "create")] * 3  # 8 lines: 3 + 3 + 2
    assert len(odoo.lines) == 8


def test_a_failed_lines_create_deletes_the_new_suggestions_and_leaves_the_previous_batch(tmp_path):
    odoo = FakeOdooWithLines(existing=3, fail={(FakeOdooWithLines.LINES, "create")})
    old_ids = sorted(odoo.table)
    ids_file = tmp_path / "ids.json"
    with pytest.raises(up.UploadError, match="deleted again"):
        up.upload(odoo.session(), [{"product_id_str": "A"}, {"product_id_str": "B"}], "full", str(ids_file),
                  competitors=_competitors([0, 1]))
    assert sorted(odoo.table) == old_ids and odoo.history == {} and not ids_file.exists()


def test_a_failed_lines_create_and_a_failed_rollback_say_which_state_odoo_is_in(tmp_path):
    odoo = FakeOdooWithLines(existing=1, fail={(FakeOdooWithLines.LINES, "create")})
    ids_file = tmp_path / "ids.json"
    original_execute = odoo.execute_kw

    def execute(db, uid, token, model, method, args, kwargs=None):
        if model == SUG and method == "unlink":
            raise OdooDown("fake failure on unlink")
        return original_execute(db, uid, token, model, method, args, kwargs)
    odoo.execute_kw = execute
    with pytest.raises(up.UploadError, match="old and new rows"):
        up.upload(odoo.session(), [{"product_id_str": "A"}], "full", str(ids_file), competitors=_competitors([0]))
    assert not ids_file.exists()  # no created_ids on file: --cleanup-previous cannot delete the old batch


def test_lines_and_suggestions_that_do_not_match_are_refused_before_anything_else(tmp_path):
    odoo = FakeOdooWithLines(existing=1)
    with pytest.raises(up.UploadError, match="cannot be matched"):
        up.upload(odoo.session(), [{"product_id_str": "A"}], "full", str(tmp_path / "i.json"),
                  competitors=_competitors([0, 1]))


def test_main_dry_run_writes_the_lines_with_their_report_row_and_never_touches_odoo(tmp_path):
    report = tmp_path / "report.csv"
    pd.DataFrame([_row(0), _row(1, hold_reason="cost is 0"), _row(2)]).to_csv(report, index=False)
    lines = tmp_path / "competitors.csv"
    pd.DataFrame([_lines(report_row=0), _lines(report_row=1), _lines(report_row=2, product="Second")]).to_csv(lines, index=False)
    out, lines_out = tmp_path / "dry.csv", tmp_path / "lines_dry.csv"
    code = up.main(["--dry-run", "--input", str(report), "--dry-run-output", str(out),
                    "--competitors-input", str(lines), "--competitors-dry-run-output", str(lines_out)])
    assert code == 0
    written = pd.read_csv(lines_out)
    assert written["report_row"].tolist() == [0, 2] and written["name"].tolist() == ["Fake wash", "Second"]  # row 1 is held


def test_main_uploads_the_lines_of_the_rows_that_have_a_suggestion(tmp_path):
    report = tmp_path / "report.csv"
    pd.DataFrame([_row(0), _row(1, hold_reason="cost is 0"), _row(2)]).to_csv(report, index=False)
    lines = tmp_path / "competitors.csv"
    pd.DataFrame([_lines(report_row=0), _lines(report_row=1), _lines(report_row=2)]).to_csv(lines, index=False)
    odoo = FakeOdooWithLines(existing=0)
    code = up.main(["--run_mode", "partial", "--input", str(report), "--competitors-input", str(lines),
                    "--ids-file", str(tmp_path / "ids.json"), "--state-file", str(tmp_path / "state.csv")],
                   session=odoo.session())
    assert code == 0
    by_product = {rec["product_id_str"]: i for i, rec in odoo.table.items()}
    assert sorted(r["suggestion_id"] for r in odoo.lines.values()) == sorted([by_product["FP-000"], by_product["FP-002"]])


def test_main_without_the_lines_file_uploads_the_suggestions_only(tmp_path):
    report = tmp_path / "report.csv"
    pd.DataFrame([_row(0)]).to_csv(report, index=False)
    odoo = FakeOdooWithLines(existing=0)
    code = up.main(["--run_mode", "partial", "--input", str(report), "--competitors-input", str(tmp_path / "none.csv"),
                    "--ids-file", str(tmp_path / "ids.json"), "--state-file", str(tmp_path / "state.csv")],
                   session=odoo.session())
    assert code == 0 and len(odoo.table) == 1 and odoo.lines == {}
