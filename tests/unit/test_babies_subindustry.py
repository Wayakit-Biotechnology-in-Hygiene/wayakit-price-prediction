"""Babies (2026-12-06): a new B2C subindustry inside Households. Scraping it (TARGET_MAP) waits for
Mafer's OK on the extra Apify cost and for a checks-only change to the F6 differential test."""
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
