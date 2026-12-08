"""Recency weights of Wayakit's own quotes in ``ml_model/2_train_models.py`` (Mafer, 2026-12-06).

A quote weighs 0.5 ** (age in days / QUOTE_HALF_LIFE_DAYS) from the run date; competitor rows
weigh 1. Without an ``Order_date`` column every quote weighs 1 and the models are exactly those of
the unweighted fit (so frozen data and the differential tests keep their results).
"""
import logging
from datetime import date

import numpy as np
import pandas as pd
import pytest

from tests.conftest import load_module

training = load_module("ml_model/2_train_models.py")

pytestmark = pytest.mark.unit

RUN = date(2026, 12, 31)


@pytest.fixture
def logs(caplog):
    """Captures the training logger (the test log_config does not propagate to the root logger)."""
    logger = training.logger
    caplog.set_level(logging.DEBUG, logger=logger.name)
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


def test_weights_halve_every_half_life():
    half = training.QUOTE_HALF_LIFE_DAYS
    dates = [RUN, pd.Timestamp(RUN) - pd.Timedelta(days=half), pd.Timestamp(RUN) - pd.Timedelta(days=2 * half)]
    np.testing.assert_allclose(training.quote_recency_weights(dates, RUN), [1.0, 0.5, 0.25])


def test_default_half_life_is_six_months():
    assert training.QUOTE_HALF_LIFE_DAYS == 182


def test_time_of_day_and_future_dates_do_not_matter():
    w = training.quote_recency_weights(["2026-12-31 23:59:59", "2027-01-05", "2026-12-30"], RUN)
    assert w[0] == 1.0 and w[1] == 1.0
    assert 0.99 < w[2] < 1.0


def test_weights_never_increase_with_age():
    dates = pd.date_range(end=pd.Timestamp(RUN), periods=400, freq="D")
    w = training.quote_recency_weights(list(dates), RUN)
    assert np.all(np.diff(w) >= 0)  # dates ascending -> weights ascending
    assert np.all((w > 0) & (w <= 1))


@pytest.mark.parametrize("bad", [None, "", "not a date", float("nan")])
def test_an_undated_quote_is_an_error(bad):
    with pytest.raises(ValueError, match="Order_date"):
        training.quote_recency_weights(["2026-12-01", bad], RUN)


def test_without_order_date_every_quote_weighs_1(logs):
    df = pd.DataFrame({"Product_ID": ["P1", "P2"], "approved_quote_price": [10.0, 12.0]})
    out = training.add_quote_weights(df, RUN)
    assert out["sample_weight"].tolist() == [1.0, 1.0]
    assert "no recency weighting" in logs.text
    assert "sample_weight" not in df  # the input is not modified


def test_with_order_date_weights_are_added():
    df = pd.DataFrame({"Product_ID": ["P1", "P2"], "Order_date": ["2026-12-31", "2026-07-02"]})
    out = training.add_quote_weights(df, RUN)
    assert out["sample_weight"].iloc[0] == 1.0
    assert out["sample_weight"].iloc[1] == pytest.approx(0.5, abs=0.01)


def _data(n=80):
    rng = np.random.default_rng(1)
    X = pd.DataFrame({"volume_liters": rng.uniform(0.1, 20, n), "t_B": rng.integers(0, 2, n)})
    y = pd.Series(3 + 2 * X["t_B"] + rng.normal(0, 0.1, n))
    return X, y


def _same_trees(a, b):
    for tree_a, tree_b in zip(a.estimators_, b.estimators_):
        np.testing.assert_array_equal(tree_a.tree_.threshold, tree_b.tree_.threshold)
        np.testing.assert_array_equal(tree_a.tree_.value, tree_b.tree_.value)


def test_all_weights_1_gives_exactly_the_unweighted_model():
    X, y = _data()
    _same_trees(training.train_and_evaluate(X, y, "t"),
                training.train_and_evaluate(X, y, "t", sample_weight=np.ones(len(y))))


def test_lower_weight_pulls_the_prediction_toward_the_heavier_rows():
    """Two groups of identical rows that differ only in price: the heavier group wins."""
    X = pd.DataFrame({"volume_liters": [1.0] * 40, "t_B": [0] * 40})
    y = pd.Series([10.0] * 20 + [20.0] * 20)  # first 20: old quotes at 10; last 20: recent at 20
    w = np.array([0.1] * 20 + [1.0] * 20)
    plain = training.train_and_evaluate(X, y, "t").set_params(n_jobs=1).predict(X.iloc[:1])[0]
    weighted = training.train_and_evaluate(X, y, "t", sample_weight=w).set_params(n_jobs=1).predict(X.iloc[:1])[0]
    assert plain == pytest.approx(15.0, abs=1.5)
    assert weighted > plain + 2.5


def test_weights_must_match_the_rows():
    X, y = _data()
    with pytest.raises(ValueError, match="weights"):
        training.train_and_evaluate(X, y, "t", sample_weight=np.ones(len(y) - 1))
