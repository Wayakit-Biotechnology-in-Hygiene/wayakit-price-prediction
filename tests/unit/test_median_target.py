"""Median target in ``ml_model/3_predicted_prices.py`` (Mafer, 2026-12-08): Babies and Sports SKUs with
3 or more market rows are priced per unit at least at the band median (still at most the ceiling),
except the types and (type, size) pairs in MEDIAN_TARGET_EXCLUDED and sizes above the market."""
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
    def __init__(self, prices):
        self._prices = list(prices)
        self.estimators_ = [FakeTree()]

    def predict(self, X):
        return np.array([self._prices.pop(0)])


def _product(product_type, subindustry, liters):
    return {"Product_ID": "SKU", "Product_Name": "SKU", "type_of_product": product_type,
            "subindustry": subindustry, "industry": "Households", "generic_product_type": "Cleaner",
            "company": "Wayakit", "channel": "B2C", "Volume_Liters": liters, "Pack_quantity_Units": 0.0,
            "Unit_cost_SAR": 1.0, "Packaging_type": ""}


def _price_per_liter(product_type, subindustry, liters, market_size, model_price=10.0):
    market = pd.DataFrame([(product_type, p, market_size, False) for p in (10.0, 20.0, 30.0, 40.0, 50.0)],
                          columns=MARKET_COLUMNS)
    empty = pd.DataFrame([], columns=MARKET_COLUMNS)
    report = prediction.generate_predictions(
        pd.DataFrame([_product(product_type, subindustry, liters)]), FakeModel([model_price]), FakeModel([]),
        ["volume_liters"], ["total_quantity"], market, empty, vol_elasticity=None, previous_report=None)
    return report.iloc[0]["predicted_price_per_unit"]


@pytest.mark.parametrize("subindustry, product_type", [
    ("Babies", "B2-Baby bottle cleanser"),
    ("Sports", "SP1-Sports gear cleaner"),
])
def test_babies_and_sports_are_lifted_to_the_band_median(subindustry, product_type):
    assert _price_per_liter(product_type, subindustry, 0.5, 0.5) == pytest.approx(30.0)


def test_a_price_above_the_median_is_kept():
    assert _price_per_liter("B2-Baby bottle cleanser", "Babies", 0.5, 0.5, model_price=35.0) == pytest.approx(35.0)


def test_other_subindustries_keep_the_band_minimum():
    assert _price_per_liter("H1-All purpose cleaner", "Home", 0.5, 0.5) == pytest.approx(10.0)


@pytest.mark.parametrize("product_type, liters", [
    ("SP2-Shoe and gear odor eliminator spray", 0.5),
    ("SP4-Yoga mat disinfectant spray", 0.5),
    ("B1-Baby surface disinfectant spray", 0.7),
])
def test_excluded_types_and_sizes_keep_the_band_minimum(product_type, liters):
    subindustry = "Sports" if product_type.startswith("SP") else "Babies"
    assert _price_per_liter(product_type, subindustry, liters, liters) == pytest.approx(10.0)


def test_the_excluded_baby_spray_size_does_not_exclude_its_other_sizes():
    assert _price_per_liter("B1-Baby surface disinfectant spray", "Babies", 0.3, 0.3) == pytest.approx(30.0)


def test_a_size_above_the_market_is_not_lifted():
    assert _price_per_liter("B2-Baby bottle cleanser", "Babies", 4.0, 0.5) < 30.0


@pytest.mark.parametrize("row, size, expected", [
    ({"subindustry": "Babies", "type_of_product": "B2-Baby bottle cleanser"}, 0.5, True),
    ({"subindustry": "Sports", "type_of_product": "SP2-Shoe and gear odor eliminator spray"}, 0.5, False),
    ({"subindustry": "Babies", "type_of_product": "B1-Baby surface disinfectant spray"}, 0.7, False),
    ({"subindustry": "Babies", "type_of_product": "B1-Baby surface disinfectant spray"}, 4.0, True),
    ({"subindustry": "Pets", "type_of_product": "P1-Pet odor eliminator"}, 0.5, False),
    ({"subindustry": None, "type_of_product": None}, 0.5, False),
])
def test_targets_the_median(row, size, expected):
    assert prediction.targets_the_median(row, size) is expected
