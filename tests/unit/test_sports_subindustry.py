"""Sports (2026-12-07): the existing, empty Sports subindustry becomes a B2C subindustry of Households
for the Sports products sold on Salla (Mafer), scraped on Amazon and Noon like Babies. Odoo types:
SP1-Cooling spray for athletes, SP2-Shoe and gear odor eliminator spray, SP3-Goalkeeper glove foam wash
(the set: foam wash + sponge + microfiber; only the foam wash is searched) and SP4-Yoga mat
disinfectant spray."""
import pytest

from tests.conftest import load_module

scraper_main = load_module("scraper/main.py")  # puts scraper/ and the repo root on sys.path
training = load_module("ml_model/2_train_models.py")
prediction = load_module("ml_model/3_predicted_prices.py")

pytestmark = pytest.mark.unit

SPORTS_TYPES = ("SP1-Cooling spray for athletes", "SP2-Shoe and gear odor eliminator spray",
                "SP3-Goalkeeper glove foam wash", "SP4-Yoga mat disinfectant spray")


def test_sports_is_b2c_in_the_scraper_training_and_prediction():
    assert scraper_main.channel_for("Sports") == "B2C"
    assert "Sports" in training.B2C_SUBINDUSTRIES
    assert "Sports" in prediction.B2C_SUBINDUSTRIES


def test_gyms_stays_b2b():
    assert scraper_main.channel_for("Gyms") == "B2B"


@pytest.mark.parametrize("type_of_product", SPORTS_TYPES)
def test_every_sports_type_is_searched_on_amazon_and_noon(type_of_product):
    plan = scraper_main.parse_instruction({"Type of product": type_of_product, "Generic product type": "x"})
    assert scraper_main.sites_for("Sports", plan["base_keyword"]) == ["amazon", "noon"]


def test_the_glove_set_is_searched_as_the_foam_wash():
    plan = scraper_main.parse_instruction({"Type of product": "SP3-Goalkeeper glove foam wash",
                                           "Generic product type": "Sports gear foam wash"})
    assert plan["base_keyword"] == "goalkeeper glove foam wash"
