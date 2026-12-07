import pytest

from fadebot.config import Settings


def test_safe_live_filter_and_price_defaults(monkeypatch):
    monkeypatch.setattr("fadebot.config._load_dotenv", lambda: None)
    monkeypatch.setenv("PREDICTION_HUNT_API_KEY", "test")
    monkeypatch.setenv("TRADING_MODE", "paper")
    monkeypatch.delenv("LIVE_CATEGORY_FILTERS", raising=False)
    monkeypatch.delenv("LIVE_MARKET_TYPE_FILTERS", raising=False)
    monkeypatch.delenv("LIVE_MIN_ENTRY_PRICE", raising=False)
    monkeypatch.delenv("LIVE_MAX_ENTRY_PRICE", raising=False)
    settings = Settings.from_env()
    assert settings.live_category_filters == ("sports",)
    assert settings.live_market_type_filters == ("team_winner",)
    assert settings.live_min_entry_price == pytest.approx(0.30)
    assert settings.live_max_entry_price == pytest.approx(0.90)


@pytest.mark.parametrize(
    ("minimum", "maximum"),
    [("0", "0.90"), ("0.90", "0.30"), ("0.30", "1"), ("0.50", "0.50")],
)
def test_invalid_live_price_band_is_rejected(monkeypatch, minimum, maximum):
    monkeypatch.setenv("PREDICTION_HUNT_API_KEY", "test")
    monkeypatch.setenv("TRADING_MODE", "paper")
    monkeypatch.setenv("LIVE_MIN_ENTRY_PRICE", minimum)
    monkeypatch.setenv("LIVE_MAX_ENTRY_PRICE", maximum)
    with pytest.raises(ValueError, match="LIVE_MIN_ENTRY_PRICE"):
        Settings.from_env()


@pytest.mark.parametrize("side", ["YES", "NO"])
@pytest.mark.parametrize("minimum,maximum,hours", [
    ("0", "0.8", "1"), ("0.2", "1", "1"), ("0.8", "0.2", "1"),
    ("nan", "0.8", "1"), ("0.2", "inf", "1"),
    ("0.2", "0.8", "-1"), ("0.2", "0.8", "nan"),
    ("0.2", "0.8", "inf"),
])
def test_invalid_strategy_env(monkeypatch, side, minimum, maximum, hours):
    monkeypatch.setattr("fadebot.config._load_dotenv", lambda: None)
    monkeypatch.setenv("PREDICTION_HUNT_API_KEY", "test")
    monkeypatch.setenv("TRADING_MODE", "paper")
    monkeypatch.setenv(f"LIVE_{side}_MIN_PRICE", minimum)
    monkeypatch.setenv(f"LIVE_{side}_MAX_PRICE", maximum)
    monkeypatch.setenv(f"LIVE_{side}_MAX_HOURS_BEFORE_EVENT", hours)
    with pytest.raises(ValueError, match=f"LIVE_{side}"):
        Settings.from_env()


def test_strategy_env_overrides_and_defaults(monkeypatch):
    monkeypatch.setattr("fadebot.config._load_dotenv", lambda: None)
    monkeypatch.setenv("PREDICTION_HUNT_API_KEY", "test")
    monkeypatch.setenv("TRADING_MODE", "paper")
    for side, expected in [("YES", (.25, .85, 48)), ("NO", (.5, .99, 1))]:
        suffixes = ["MIN_PRICE", "MAX_PRICE", "MAX_HOURS_BEFORE_EVENT"]
        for suffix in suffixes:
            monkeypatch.delenv(f"LIVE_{side}_{suffix}", raising=False)
        settings = Settings.from_env()
        assert tuple(getattr(settings, f"live_{side.lower()}_{suffix.lower()}") for suffix in suffixes) == expected
        for suffix, value in zip(suffixes, [.4, .4, 0]):
            monkeypatch.setenv(f"LIVE_{side}_{suffix}", str(value))
        settings = Settings.from_env()
        assert tuple(getattr(settings, f"live_{side.lower()}_{suffix.lower()}") for suffix in suffixes) == (.4, .4, 0)
