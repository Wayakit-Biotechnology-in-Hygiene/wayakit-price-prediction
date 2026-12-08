"""Refill rule in ``ml_model/3_predicted_prices.py`` (Mafer, 2026-12-07, decision card "Restar el ahorro
de envase"): a refill costs at most the price of the normal SKU of the same subindustry, type and size
minus the packaging it saves (normal cost - refill cost), never under its own 30 % margin floor.

Also: the product reader brings Odoo's ``type`` as ``Packaging_type`` and skips the baby kit and the
baby drinkware brush, and the prediction step treats Babies as B2C like training and the scraper.
"""
import numpy as np
import pandas as pd
import pytest

from tests.conftest import load_module

prediction = load_module("ml_model/3_predicted_prices.py")
training = load_module("ml_model/2_train_models.py")
products = load_module("ml_model/odoo_api_products.py")

pytestmark = pytest.mark.unit

MARKET_COLUMNS = ["type_of_product", "price_per_unit", "size", "is_reference"]


class FakeTree:
    def predict(self, X):
        return np.ones(len(X))


class FakeModel:
    """Returns the given prices per unit in order, one per predicted product."""

    def __init__(self, prices):
        self._prices = list(prices)
        self.estimators_ = [FakeTree()]

    def predict(self, X):
        return np.array([self._prices.pop(0)])


def _product(product_id, liters, cost, name=None, packaging="", product_type="H1-All purpose cleaner"):
    return {"Product_ID": product_id, "Product_Name": name or product_id, "type_of_product": product_type,
            "subindustry": "Home", "industry": "Households", "generic_product_type": "Cleaner",
            "company": "Wayakit", "channel": "B2C", "Volume_Liters": liters, "Pack_quantity_Units": 0.0,
            "Unit_cost_SAR": cost, "Packaging_type": packaging}


def _predict(items, prices_per_liter, vol_market=None):
    empty = pd.DataFrame([], columns=MARKET_COLUMNS)
    return prediction.generate_predictions(
        pd.DataFrame(items), FakeModel(prices_per_liter), FakeModel([]), ["volume_liters"], ["total_quantity"],
        empty if vol_market is None else vol_market, empty, vol_elasticity=None,
        previous_report=None).set_index("Product_ID")


def test_a_refill_priced_like_its_normal_sku_is_lowered_by_the_packaging_it_saves():
    report = _predict([_product("NORMAL", 0.7, 4.0), _product("REFILL", 0.7, 2.1, packaging="refill")],
                      [20.0, 20.0])
    assert report.loc["NORMAL", "predicted_price"] == 14.0
    # 14.00 - (4.00 - 2.10) = 12.10
    assert report.loc["REFILL", "predicted_price"] == pytest.approx(12.10)
    assert bool(report.loc["REFILL", "refill_lowered"]) and bool(report.loc["REFILL", "is_refill"])
    assert not report.loc["NORMAL", "refill_lowered"] and not report.loc["NORMAL", "is_refill"]


def test_a_refill_already_cheaper_keeps_its_price():
    report = _predict([_product("NORMAL", 0.7, 4.0), _product("REFILL", 0.7, 2.1, packaging="refill")],
                      [20.0, 10.0])
    assert report.loc["REFILL", "predicted_price"] == pytest.approx(7.0)
    assert not report.loc["REFILL", "refill_lowered"]


def test_the_name_marks_a_refill_when_odoo_has_no_type():
    report = _predict([_product("NORMAL", 0.7, 4.0, name="Cleaner [700 mL Jasmine]", packaging="new"),
                       _product("REFILL", 0.7, 2.1, name="Cleaner [700 mL refill Jasmine]", packaging="new")],
                      [20.0, 20.0])
    assert report.loc["REFILL", "predicted_price"] == pytest.approx(12.10)
    assert prediction.is_refill({"Product_Name": "Refillable spray bottle"}) is False
    assert prediction.is_refill({"Product_Name": "x", "Packaging_type": np.nan}) is False


def test_the_lowest_target_among_several_normal_skus_wins_and_stays_under_the_cheapest():
    report = _predict([_product("N1", 0.7, 4.0), _product("N2", 0.7, 3.0),
                       _product("REFILL", 0.7, 2.1, packaging="refill")], [20.0, 20.0, 20.0])
    # N1: 14 - 1.9 = 12.10; N2: 14 - 0.9 = 13.10 -> 12.10
    assert report.loc["REFILL", "predicted_price"] == pytest.approx(12.10)


def test_a_refill_never_goes_under_its_market_minimum_because_odoo_would_reject_it():
    market = pd.DataFrame([["H1-All purpose cleaner", price, 0.7, False] for price in (15.0, 16.0, 17.0, 18.0)],
                          columns=MARKET_COLUMNS)
    report = _predict([_product("NORMAL", 0.7, 4.0), _product("REFILL", 0.7, 2.1, packaging="refill")],
                      [20.0, 20.0], vol_market=market)
    normal, refill = report.loc["NORMAL"], report.loc["REFILL"]
    # The normal SKU is clamped to the p75 (17.25/L -> about 12.08); 12.08 - 1.90 = 10.18 is under the
    # market minimum 15/L x 0.7 = 10.50, so the refill stops there, still cheaper than the normal SKU.
    assert refill["market_min_found"] == pytest.approx(10.5)
    assert refill["predicted_price"] == pytest.approx(10.5)
    assert refill["predicted_price"] < normal["predicted_price"]
    assert bool(refill["refill_lowered"])


def test_the_margin_floor_still_wins():
    # A refill dearer to make than its normal SKU saves nothing: a cent under the normal price...
    report = _predict([_product("NORMAL", 0.7, 4.0), _product("REFILL", 0.7, 5.0, packaging="refill")],
                      [20.0, 20.0])
    assert report.loc["REFILL", "predicted_price"] == pytest.approx(13.99)
    # ...unless its own floor (5.00 x 1.05 / 0.70 = 7.50) is higher: then the floor wins.
    report = _predict([_product("NORMAL", 0.7, 4.0), _product("REFILL", 0.7, 5.0, packaging="refill")],
                      [10.0, 20.0])
    assert report.loc["NORMAL", "predicted_price"] == pytest.approx(7.0)
    assert report.loc["REFILL", "predicted_price"] == pytest.approx(7.5)
    assert prediction.margin_on_price(report.loc["REFILL", "predicted_price"], 5.0) >= prediction.MIN_MARGIN


def test_only_a_normal_sku_of_the_same_size_and_type_counts():
    report = _predict([_product("NORMAL_4L", 4.0, 10.0), _product("OTHER_TYPE", 0.7, 4.0, product_type="H2-Glass"),
                       _product("REFILL", 0.7, 2.1, packaging="refill")], [10.0, 20.0, 20.0])
    assert report.loc["REFILL", "predicted_price"] == pytest.approx(14.0)
    assert not report.loc["REFILL", "refill_lowered"]


def test_a_held_normal_sku_sets_no_refill_price():
    # Cost 0 holds the normal SKU from the upload, so it cannot set the refill's price.
    report = _predict([_product("NORMAL", 0.7, 0.0), _product("REFILL", 0.7, 2.1, packaging="refill")],
                      [20.0, 20.0])
    assert report.loc["REFILL", "predicted_price"] == pytest.approx(14.0)
    assert not report.loc["REFILL", "refill_lowered"]


def test_refills_and_normal_skus_are_separate_families():
    # Before 2026-12-07 the 4 L refill was raised to the 0.7 L normal price (one family).
    report = _predict([_product("NORMAL_07", 0.7, 4.0), _product("REFILL_4L", 4.0, 3.0, packaging="refill")],
                      [20.0, 2.5])
    assert report.loc["REFILL_4L", "predicted_price"] == pytest.approx(10.0)
    assert not report.loc["REFILL_4L", "family_raised"]


def test_a_larger_refill_never_costs_less_than_a_smaller_refill_after_the_rule():
    report = _predict([_product("NORMAL_07", 0.7, 4.0), _product("REFILL_07", 0.7, 2.1, packaging="refill"),
                       _product("NORMAL_4L", 4.0, 12.0), _product("REFILL_4L", 4.0, 7.3, packaging="refill")],
                      [20.0, 20.0, 3.0, 3.0])
    # 0.7 L refill: 14 - 1.9 = 12.10. 4 L refill: model 12.00, under its target 17.15 - 4.70 = 12.45, so
    # the rule keeps it; the family rule then lifts it to the 0.7 L refill price.
    assert report.loc["REFILL_07", "predicted_price"] == pytest.approx(12.10)
    assert report.loc["REFILL_4L", "predicted_price"] >= report.loc["REFILL_07", "predicted_price"]
    assert report.loc["REFILL_4L", "predicted_price"] < report.loc["NORMAL_4L", "predicted_price"]


def test_babies_is_b2c_in_prediction_as_in_training():
    assert sorted(prediction.B2C_SUBINDUSTRIES) == sorted(training.B2C_SUBINDUSTRIES)


def test_the_product_reader_keeps_the_odoo_type_and_skips_the_baby_kit_and_brush():
    assert "B3-Baby kit" in products.PRODUCTS_TO_EXCLUDE
    assert "B2-Baby drinkware cleaning brush" in products.PRODUCTS_TO_EXCLUDE
    record = {field: 1.0 for field in products.FIELDS_TO_GET}
    record.update(product_id="FP-1", type_of_product_id=[3, "H1"], subindustry_id=[2, "Home"],
                  industry_id=[1, "Households"], create_date="2026-11-01 10:00:00")
    for odoo_value, expected in (("refill", "refill"), ("new", "new"), (False, "")):
        df = products.records_to_dataframe([{**record, "type": odoo_value}])
        assert df.loc[0, "Packaging_type"] == expected
