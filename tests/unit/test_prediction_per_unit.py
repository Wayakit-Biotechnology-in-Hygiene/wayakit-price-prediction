"""Concrete examples for the report's price per unit in ``ml_model/3_predicted_prices.py``.

Since 2026-11-30 ``predicted_price_per_unit`` (uploaded to Odoo next to the suggested price) is the
final ``predicted_price`` / size, after the band, the brake, the sibling cap, the margin floor and
the family rule; ``model_price_per_unit`` keeps the model's own price per unit (report only).
Before, the uploaded value was the model's raw price and disagreed with the suggested price in
about a quarter of the rows (FP-RES-02100 0.7 L: 7.52 SAR suggested, 68.30 per liter shown).
"""
import numpy as np
import pandas as pd
import pytest

from tests.conftest import load_module

prediction = load_module("ml_model/3_predicted_prices.py")

pytestmark = pytest.mark.unit

MARKET_COLUMNS = ["type_of_product", "price_per_unit", "size", "is_reference"]


class FakeTree:
    def predict(self, X):
        return np.ones(len(X))


class FakeModel:
    """Returns the given prices per unit in order, one per predicted product."""

    def __init__(self, prices):
        self._prices = list(prices)
        self.estimators_ = [FakeTree()]  # only calculate_confidence reads them

    def predict(self, X):
        assert len(X) == 1, "generate_predictions predicts one product at a time"
        return np.array([self._prices.pop(0)])


def _product(product_id, liters=0.0, pieces=0.0, cost=1.0, product_type="T0", subindustry="Home"):
    return {"Product_ID": product_id, "Product_Name": product_id, "type_of_product": product_type,
            "subindustry": subindustry, "industry": "Households", "generic_product_type": "Cleaner",
            "company": "Wayakit", "channel": "B2B", "Volume_Liters": liters, "Pack_quantity_Units": pieces,
            "Unit_cost_SAR": cost}


def _market(rows):
    return pd.DataFrame(rows, columns=MARKET_COLUMNS)


def _predict(products, vol_prices, vol_market=None, unit_prices=(), unit_market=None, previous=None):
    return prediction.generate_predictions(
        pd.DataFrame(products), FakeModel(vol_prices), FakeModel(unit_prices),
        ["volume_liters"], ["total_quantity"],
        _market([]) if vol_market is None else vol_market,
        _market([]) if unit_market is None else unit_market,
        vol_elasticity=None, previous_report=previous)


def test_a_clamped_price_shows_the_clamped_price_per_liter_not_the_model_one():
    """The FP-RES-02100 shape (2026-11-29 upload): 0.7 L, model 68.30/L, band p75 about 10.74/L.

    B2B, so since 2026-12-06 the ceiling is the p60 (Mafer, decision card): 10.296/L x 0.7 L."""
    market = _market([("T0", p, 0.7, False) for p in (8.0, 9.0, 10.0, 10.74, 10.74)])
    row = _predict([_product("FP-RES-02100", liters=0.7, cost=1.0)], [68.30], market).iloc[0]
    assert row["clamped_to_market"]
    assert row["ceiling_quantile"] == 0.60
    assert row["predicted_price"] == pytest.approx(7.21)
    assert row["predicted_price_per_unit"] == pytest.approx(10.30)
    assert row["model_price_per_unit"] == pytest.approx(68.30)


def test_a_price_lifted_to_the_margin_floor_shows_the_floor_per_liter():
    row = _predict([_product("FLOOR", liters=4.0, cost=40.0)], [5.0]).iloc[0]
    assert row["predicted_price"] == pytest.approx(60.0)  # 40 x 1.05 / 0.70, above the model's 4 x 5
    assert row["predicted_price_per_unit"] == pytest.approx(15.0)
    assert row["model_price_per_unit"] == pytest.approx(5.0)


def test_the_floor_protects_the_expected_cost_but_the_report_keeps_odoos_cost():
    """Mafer and Luisa, 2026-12-08: costs rise 5 % in every subindustry. The floor is cost x 1.05 / 0.70,
    so the price keeps a 30 % margin on the higher cost; cost_per_unit and the margin stay on Odoo's cost."""
    assert prediction.COST_INCREASE == pytest.approx(0.05)
    row = _predict([_product("FLOOR", liters=1.0, cost=7.0)], [1.0]).iloc[0]
    assert row["predicted_price"] == pytest.approx(10.5)  # 7 x 1.05 = 7.35, / 0.70 = 10.50
    assert prediction.margin_on_price(row["predicted_price"], prediction.floor_cost(7.0)) >= prediction.MIN_MARGIN
    assert row["cost_per_unit"] == pytest.approx(7.0)
    assert row["porcentaje_de_ganancia"] == pytest.approx(50.0)  # (10.5 - 7) / 7
    # A price above the higher floor does not move.
    assert _predict([_product("HIGH", liters=1.0, cost=7.0)], [20.0]).iloc[0]["predicted_price"] == pytest.approx(20.0)
    assert prediction.floor_cost(0.0) == 0.0 and prediction.floor_cost(-1.0) == -1.0


def test_a_family_raised_price_shows_the_raised_price_per_liter():
    """The 4 L is raised to the 0.7 L total price (family rule): 80.21 / 4 per liter."""
    products = [_product("SMALL", liters=0.7, cost=1.0), _product("BIG", liters=4.0, cost=1.0)]
    report = _predict(products, [80.21 / 0.7, 78.18 / 4.0])
    big = report.iloc[1]
    assert big["family_raised"] and big["predicted_price"] == pytest.approx(80.21)
    assert big["predicted_price_per_unit"] == pytest.approx(20.05)  # 80.21 / 4 = 20.0525
    assert big["model_price_per_unit"] == pytest.approx(19.55)  # 78.18 / 4 = 19.545


def test_a_braked_price_shows_the_braked_price_per_liter():
    market = _market([("T0", p, 1.0, False) for p in (20.0, 60.0, 100.0, 140.0, 300.0)])
    products = [_product("FP-1", liters=2.0, cost=1.0)]
    first = _predict(products, [50.0], market)
    first["predicted_price"] = 100.0  # what the last upload sent: 50 per liter
    row = _predict(products, [70.0], market, previous=first).iloc[0]
    assert row["stability_limited"] and row["predicted_price"] == pytest.approx(115.0)
    assert row["predicted_price_per_unit"] == pytest.approx(57.5)
    assert row["model_price_per_unit"] == pytest.approx(70.0)


def test_a_pack_of_pieces_divides_by_its_pieces():
    row = _predict([_product("PACK", pieces=20.0, cost=1.0)], [], unit_prices=[3.0]).iloc[0]
    assert row["predicted_price"] == pytest.approx(60.0)
    assert row["predicted_price_per_unit"] == pytest.approx(3.0)


def test_a_product_without_a_size_has_no_price_per_unit():
    row = _predict([_product("NO-SIZE", cost=10.0)], []).iloc[0]
    assert not row["has_size"] and row["predicted_price"] == pytest.approx(15.0)  # 10 x 1.05 / 0.70
    assert row["predicted_price_per_unit"] == 0.0 and row["model_price_per_unit"] == 0.0


def test_the_price_per_unit_is_rounded_to_the_cent():
    row = _predict([_product("THIRD", liters=3.0, cost=1.0)], [10.0 / 3.0]).iloc[0]
    assert row["predicted_price"] == pytest.approx(10.0)
    assert row["predicted_price_per_unit"] == 3.33
