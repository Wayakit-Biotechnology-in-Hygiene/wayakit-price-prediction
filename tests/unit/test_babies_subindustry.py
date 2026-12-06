"""Babies (2026-12-06): a new B2C subindustry inside Households, scraped on Amazon and Noon (Mafer's OK).
The baby kit and the drinkware brush are never searched (not applicable)."""
import pytest

from tests.conftest import load_module

scraper_main = load_module("scraper/main.py")  # puts scraper/ and the repo root on sys.path
training = load_module("ml_model/2_train_models.py")

pytestmark = pytest.mark.unit


def test_babies_is_b2c_in_the_scraper_and_in_training():
    assert scraper_main.channel_for("Babies") == "B2C"
    assert "Babies" in training.B2C_SUBINDUSTRIES


def test_the_scraper_and_the_training_agree_on_which_subindustries_are_b2c():
    assert sorted(s.lower() for s in training.B2C_SUBINDUSTRIES) == sorted(scraper_main.B2C_SUBINDUSTRIES)


def test_babies_is_scraped_on_amazon_and_noon_except_the_kit_and_the_brush():
    assert scraper_main.sites_for("Babies", "baby surface disinfectant spray") == ["amazon", "noon"]
    assert scraper_main.sites_for("Babies", "baby bottle foam wash") == ["amazon", "noon"]
    assert scraper_main.sites_for("Babies", "baby kit") == []
    assert scraper_main.sites_for("Babies", "baby drinkware cleaning brush") == []


def test_the_not_searched_list_only_affects_babies():
    assert scraper_main.sites_for("Home", "baby kit") == scraper_main.config.TARGET_MAP["Home"]


def test_the_kit_and_brush_keywords_match_what_parse_instruction_derives():
    for type_of_product, keyword in (("B3-Baby kit", "baby kit"),
                                     ("B2-Baby drinkware cleaning brush", "baby drinkware cleaning brush")):
        plan = scraper_main.parse_instruction({"Type of product": type_of_product, "Generic product type": "x"})
        assert plan["base_keyword"] == keyword
        assert keyword in scraper_main.config.NOT_SEARCHED["Babies"]
