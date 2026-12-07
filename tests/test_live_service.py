from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from fadebot.config import Settings
from fadebot.db import Database
from fadebot.live import LiveAttemptResult
from fadebot.mapping import USMarketMapping
from fadebot.models import MarketInfo
from fadebot.service import TradingService

from .test_models import sample_message


NOW = datetime(2026, 7, 23, 18, tzinfo=timezone.utc)


def make_message(outcome="YES", created_at="2026-07-23T18:00:00Z"):
    message = sample_message()
    message["data"]["created_at"] = created_at
    message["data"]["data"]["profitable_wallet"]["outcome"] = outcome
    message["data"]["data"]["profitable_wallet"]["price"] = 0.50
    return message


def make_market(slug, platform):
    return MarketInfo(
        market_id=slug, condition_id=slug, market_slug=slug, event_slug=slug,
        title="Will Lakers win?", event_time=NOW + timedelta(hours=2),
        expiration_time=NOW + timedelta(hours=5), category="sports",
        outcomes=["YES", "NO"], token_ids=[f"{slug}::YES", f"{slug}::NO"],
        outcome_prices=[0.5, 0.5], closed=False, fees_enabled=False,
        platform=platform, market_type="team_winner",
    )


class SourceClient:
    async def resolve_market(self, slug, title):
        return make_market("intl", "international")

    async def orderbook(self, market_side):
        return {"asks": [{"price": 0.5, "size": 100}], "tick_size": 0.01,
                "min_order_size": 1}


class Mapper:
    async def map_market(self, source):
        return USMarketMapping(make_market("us-market", "us"), "YES", "test")


class USClient:
    def __init__(self, prices=(0.50,), settlements=None):
        self.prices = list(prices)
        self.last_price = self.prices[-1]
        self.settlements = settlements or {}
        self.book_calls = 0

    async def orderbook(self, market_side):
        self.book_calls += 1
        if self.prices:
            self.last_price = self.prices.pop(0)
        return {"asks": [{"price": self.last_price, "size": 20}],
                "tick_size": 0.01, "min_order_size": 1}

    async def official_settlement(self, slug):
        value = self.settlements.get(slug)
        if isinstance(value, Exception):
            raise value
        return value


def attempt(classification, shares=0, price=0.50, order_id="order"):
    return LiveAttemptResult(
        order_id, "ORDER_STATE_TEST", shares, price if shares else None, 0,
        classification, {},
    )


class Executor:
    def __init__(self, results, buying_power=100.0):
        self.results = list(results)
        self.buying_power_result = buying_power
        self.calls = []

    async def buying_power(self):
        if isinstance(self.buying_power_result, Exception):
            raise self.buying_power_result
        return self.buying_power_result

    async def buy(self, **kwargs):
        self.calls.append(kwargs)
        return self.results.pop(0)


async def configured_service(
    tmp_path, results, *, prices=(0.50,), buying_power=100.0
):
    database = Database(tmp_path / "live.db")
    await database.initialize()
    settings = Settings(
        prediction_hunt_api_key="test", trading_mode="live",
        live_trading_enabled=True,
        live_trading_ack="I_UNDERSTAND_REAL_MONEY_IS_AT_RISK",
        polymarket_us_key_id="test", polymarket_us_secret_key="test",
        database_path=database.path,
    )
    service = TradingService(settings, database)
    service.polymarket = SourceClient()
    service.polymarket_us = USClient(prices)
    service.market_mapper = Mapper()
    service.live_executor = Executor(results, buying_power)

    async def no_sleep(_):
        return None

    service._sleep = no_sleep
    return service, database


@pytest.mark.asyncio
@pytest.mark.parametrize("zero_count", [1, 2])
async def test_confirmed_zero_fill_retries_then_fills(tmp_path, zero_count):
    results = [attempt("confirmed_zero_fill", order_id=f"zero-{i}")
               for i in range(zero_count)]
    results.append(attempt("filled", 10, 0.49, "filled"))
    service, database = await configured_service(tmp_path, results)
    try:
        await service.process_message(make_message(), NOW)
        executor = service.live_executor
        assert len(executor.calls) == zero_count + 1
        assert [call["requested_shares"] for call in executor.calls] == [10] * (zero_count + 1)
        trades = await database.recent_trades(mode="live")
        assert len(trades) == 1
        assert trades[0]["shares"] == pytest.approx(10)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_refreshed_price_above_original_ceiling_stops_chase(tmp_path):
    service, database = await configured_service(
        tmp_path, [attempt("confirmed_zero_fill")], prices=(0.50, 0.61)
    )
    try:
        await service.process_message(make_message(), NOW)
        assert len(service.live_executor.calls) == 1
        assert await database.recent_trades(mode="live") == []
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_partial_fills_are_combined_into_one_trade(tmp_path):
    service, database = await configured_service(tmp_path, [
        attempt("partial_fill", 4, 0.48, "one"),
        attempt("filled", 6, 0.50, "two"),
    ])
    try:
        await service.process_message(make_message(), NOW)
        calls = service.live_executor.calls
        assert [call["requested_shares"] for call in calls] == [10, 6]
        trades = await database.recent_trades(mode="live")
        assert len(trades) == 1
        assert trades[0]["shares"] == pytest.approx(10)
        assert trades[0]["fill_avg_price"] == pytest.approx(0.492)
        assert trades[0]["external_order_id"] == "one,two"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_partial_fill_is_saved_when_chase_times_out(tmp_path):
    service, database = await configured_service(
        tmp_path, [attempt("partial_fill", 4, 0.48, "one")]
    )
    clock = iter([0.0, 0.0, 16.0])
    service._monotonic = lambda: next(clock)
    try:
        await service.process_message(make_message(), NOW)
        trades = await database.recent_trades(mode="live")
        assert len(trades) == 1
        assert trades[0]["shares"] == pytest.approx(4)
        assert trades[0]["external_status"] == "partially_filled"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_ten_confirmed_zero_fills_create_no_trade(tmp_path):
    service, database = await configured_service(
        tmp_path, [attempt("confirmed_zero_fill", order_id=str(i)) for i in range(10)]
    )
    try:
        await service.process_message(make_message(), NOW)
        assert len(service.live_executor.calls) == 10
        assert await database.recent_trades(mode="live") == []
        assert (await database.summary("live"))["rejections"] == [
            {"reason": "live_order_attempt_limit", "count": 1}
        ]
    finally:
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("classification", ["rejected", "submission_unknown"])
async def test_unsafe_result_never_retries(tmp_path, classification):
    service, database = await configured_service(
        tmp_path, [attempt(classification)]
    )
    try:
        await service.process_message(make_message(), NOW)
        assert len(service.live_executor.calls) == 1
        assert await database.recent_trades(mode="live") == []
        assert (await database.summary("live"))["rejections"][0]["reason"] == f"live_order_{classification}"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_repeated_missing_created_at_message_is_deduplicated(tmp_path):
    service, database = await configured_service(tmp_path, [attempt("filled", 10)])
    message = make_message(created_at=None)
    try:
        await service.process_message(message, NOW)
        await service.process_message(message, NOW + timedelta(seconds=5))
        assert (await database.summary("paper"))["total_trades"] == 1
        assert (await database.summary("live"))["total_trades"] == 1
        assert len(service.live_executor.calls) == 1
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_reversal_is_rejected_after_first_live_order(tmp_path):
    service, database = await configured_service(tmp_path, [attempt("filled", 10)])
    service.polymarket_us = USClient((0.60, 0.60))
    async def near_event(slug, title):
        market = make_market("intl", "international")
        market = replace(market, event_time=NOW + timedelta(minutes=30))
        return market
    service.polymarket.resolve_market = near_event
    try:
        await service.process_message(make_message("YES"), NOW)
        await service.process_message(make_message("NO", "2026-07-23T18:01:00Z"), NOW)
        assert len(service.live_executor.calls) == 1
        reasons = (await database.summary("live"))["rejections"]
        assert any(row["reason"] == "live_conflicting_event_position" for row in reasons)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_enough_buying_power_continues_to_order(tmp_path):
    service, database = await configured_service(
        tmp_path, [attempt("filled", 10)], buying_power=6.3
    )
    try:
        await service.process_message(make_message(), NOW)
        assert len(service.live_executor.calls) == 1
        assert len(await database.recent_trades(mode="live")) == 1
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_insufficient_buying_power_places_no_order_or_lock(tmp_path):
    service, database = await configured_service(
        tmp_path, [attempt("filled", 10)], buying_power=5.0
    )
    try:
        await service.process_message(make_message(), NOW)
        assert service.live_executor.calls == []
        assert (await database.summary("live"))["rejections"] == [
            {"reason": "live_insufficient_buying_power", "count": 1}
        ]
        assert await database.claim_live_position(
            "us-market", "another-market", "YES", "next"
        ) is None
    finally:
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "balance_error", [RuntimeError("account unavailable"), ValueError("malformed")]
)
async def test_unavailable_or_malformed_balance_places_no_order(
    tmp_path, balance_error
):
    service, database = await configured_service(
        tmp_path, [attempt("filled", 10)], buying_power=balance_error
    )
    try:
        await service.process_message(make_message(), NOW)
        assert service.live_executor.calls == []
        assert (await database.summary("live"))["rejections"] == [
            {"reason": "live_balance_unavailable", "count": 1}
        ]
    finally:
        await service.stop()


async def create_live_trade(database, outcome="YES"):
    signal = __import__("fadebot.models", fromlist=["FadeSignal"]).FadeSignal.from_message(make_message(outcome))
    await database.add_signal(signal)
    from fadebot.models import PaperFill
    await database.create_trade(
        signal, make_market("us-market", "us"), f"us-market::{outcome}",
        PaperFill(10, 5, 0, 5, 0.5, True), NOW,
        execution_mode="live", max_price=0.6, platform="us", outcome=outcome,
    )


@pytest.mark.asyncio
async def test_us_settlement_uses_only_official_endpoint(tmp_path):
    database = Database(tmp_path / "settle.db")
    await database.initialize()
    await create_live_trade(database, "NO")
    service = TradingService(Settings(prediction_hunt_api_key="test", database_path=database.path), database)
    service.polymarket_us = USClient(settlements={"us-market": 1.0})
    try:
        await service.settle_open_trades()
        trade = (await database.recent_trades(mode="live"))[0]
        assert trade["status"] == "settled"
        assert trade["final_price"] == pytest.approx(0)
        assert trade["resolved_outcome"] == "YES"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_unavailable_us_settlement_leaves_open(tmp_path):
    database = Database(tmp_path / "settle.db")
    await database.initialize()
    await create_live_trade(database)
    service = TradingService(Settings(prediction_hunt_api_key="test", database_path=database.path), database)
    service.polymarket_us = USClient(settlements={})
    try:
        await service.settle_open_trades()
        assert (await database.recent_trades(mode="live"))[0]["status"] == "open"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_reconciliation_repairs_and_reopens_historical_settlements(tmp_path):
    database = Database(tmp_path / "repair.db")
    await database.initialize()
    await create_live_trade(database)
    trade = (await database.recent_trades(mode="live"))[0]
    await database.settle_trade(trade["id"], final_price=0, resolved_outcome="NO", settled_at=NOW)
    service = TradingService(Settings(prediction_hunt_api_key="test", database_path=database.path), database)
    service.polymarket_us = USClient(settlements={"us-market": 1.0})
    try:
        assert await service.reconcile_live_settlements() == {"settled": 1, "reopened": 0, "errors": 0}
        fixed = (await database.recent_trades(mode="live"))[0]
        assert fixed["final_price"] == 1
        assert fixed["payout"] == 10
        service.polymarket_us = USClient(settlements={})
        assert (await service.reconcile_live_settlements())["reopened"] == 1
        reopened = (await database.recent_trades(mode="live"))[0]
        assert reopened["status"] == "open"
        assert reopened["pnl"] is None
        assert reopened["settled_at"] is None
    finally:
        await service.stop()


@pytest.mark.parametrize('side,price,hours,reason', [
    ('YES', .50, 1, None), ('NO', .75, 1, None),
    ('YES', .25, 0, None), ('YES', .85, 48, None),
    ('NO', .50, 0, None), ('NO', .99, 1, None),
    ('YES', .249, 1, 'yes_price_outside_range'),
    ('YES', .851, 1, 'yes_price_outside_range'),
    ('NO', .499, 1, 'no_price_outside_range'),
    ('NO', .991, 1, 'no_price_outside_range'),
    ('YES', .50, 48.001, 'yes_outside_time_window'),
    ('NO', .70, 1.001, 'no_outside_time_window'),
    ('YES', .50, -.001, 'event_started'),
    ('NO', .70, -.001, 'event_started'),
    ('YES', .50, None, 'missing_event_time'),
    ('YES', float('nan'), 1, 'yes_price_outside_range'),
])
def test_strategy_boundaries(side, price, hours, reason):
    from fadebot.service import live_strategy_reason
    event = NOW + timedelta(hours=hours) if hours is not None else None
    assert live_strategy_reason(side, price, event, NOW, Settings(prediction_hunt_api_key="test")) == (
        f'live_strategy_{reason}' if reason else None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('side,price,hours,reason', [
    ('YES', .86, 2, 'yes_price_outside_range'),
    ('NO', .49, .5, 'no_price_outside_range'),
    ('NO', .70, 2, 'no_outside_time_window'),
    ('YES', .50, -.1, 'event_started'),
    ('YES', .50, 49, 'yes_outside_time_window'),
    ('YES', .50, None, 'missing_event_time'),
])
async def test_strategy_rejection_precedes_balance_and_lock(tmp_path, side, price, hours, reason):
    from unittest.mock import AsyncMock
    service, database = await configured_service(tmp_path, [], prices=(price,))
    source = make_market('intl', 'international')
    source = replace(source, event_time=NOW + timedelta(hours=hours) if hours is not None else None)
    target = make_market('us-market', 'us')
    target = replace(target, event_time=None)
    service.polymarket.resolve_market = AsyncMock(return_value=source)
    service.market_mapper.map_market = AsyncMock(return_value=USMarketMapping(target, 'YES', 'test'))
    service.live_executor.buying_power = AsyncMock()
    service.database.claim_live_position = AsyncMock()
    try:
        await service.process_message(make_message(side), NOW)
        assert service.live_executor.calls == []
        service.live_executor.buying_power.assert_not_awaited()
        service.database.claim_live_position.assert_not_awaited()
        assert (await database.summary('live'))['rejections'] == [
            {'reason': f'live_strategy_{reason}', 'count': 1}]
        assert len(await database.recent_trades(mode='paper')) == 1
    finally:
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('side,initial,refresh', [
    ('YES', .84, .86), ('YES', .26, .24),
    ('NO', .98, 1.0), ('NO', .51, .49),
])
async def test_chase_strategy_bands(tmp_path, side, initial, refresh):
    from unittest.mock import AsyncMock
    service, database = await configured_service(
        tmp_path, [attempt('confirmed_zero_fill')], prices=(initial, refresh))
    source = make_market('intl', 'international')
    source = replace(source, event_time=NOW + timedelta(minutes=30))
    service.polymarket.resolve_market = AsyncMock(return_value=source)
    message = make_message(side)
    message['data']['data']['profitable_wallet']['price'] = initial
    try:
        await service.process_message(message, NOW)
        assert len(service.live_executor.calls) == 1
        assert service.live_executor.calls[0]['max_price'] <= (.85 if side == 'YES' else .99)
        assert (await database.summary('live'))['rejections'] == [
            {'reason': 'live_order_strategy_price_outside_range', 'count': 1}]
    finally:
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('source_hours,target_hours,mapping_side,price', [
    (48, 60, 'YES', .25), (None, 48, 'YES', .85),
    (.5, 60, 'NO', .99), (None, 1, 'NO', .50),
])
async def test_strategy_uses_mapped_side_start_time_and_allows_repeats(
    tmp_path, source_hours, target_hours, mapping_side, price
):
    from unittest.mock import AsyncMock
    service, database = await configured_service(
        tmp_path, [attempt('filled', 10, price), attempt('filled', 10, price)], prices=(price,))
    source = make_market('intl', 'international')
    source = replace(source, event_time=NOW + timedelta(hours=source_hours) if source_hours is not None else None)
    target = make_market('us-market', 'us')
    target = replace(target, event_time=NOW + timedelta(hours=target_hours))
    service.polymarket.resolve_market = AsyncMock(return_value=source)
    service.market_mapper.map_market = AsyncMock(return_value=USMarketMapping(target, mapping_side, 'test'))
    try:
        for created in ['2026-07-23T18:00:00Z', '2026-07-23T18:00:01Z']:
            message = make_message('YES', created)
            message['data']['data']['profitable_wallet']['price'] = price
            await service.process_message(message, NOW)
        assert len(service.live_executor.calls) == 2
        assert all(c['requested_shares'] == 10 for c in service.live_executor.calls)
        assert all(c['token_id'].endswith(mapping_side) for c in service.live_executor.calls)
    finally:
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("side,initial,refresh", [("YES", .55, .61), ("NO", .55, .39)])
async def test_custom_strategy_controls_chase(tmp_path, side, initial, refresh):
    from unittest.mock import AsyncMock
    service, database = await configured_service(
        tmp_path, [attempt("confirmed_zero_fill")], prices=(initial, refresh))
    service.settings = replace(service.settings, **{
        f"live_{side.lower()}_min_price": .4,
        f"live_{side.lower()}_max_price": .6,
        f"live_{side.lower()}_max_hours_before_event": 3,
    })
    try:
        await service.process_message(make_message(side), NOW)
        assert len(service.live_executor.calls) == 1
        assert service.live_executor.calls[0]["max_price"] == .6
        assert (await database.summary("live"))["rejections"] == [
            {"reason": "live_order_strategy_price_outside_range", "count": 1}]
    finally:
        await service.stop()


def test_custom_strategy_time_and_logging(caplog):
    import logging
    from fadebot.service import live_strategy_reason
    settings = Settings(prediction_hunt_api_key="test", live_yes_max_hours_before_event=2)
    with caplog.at_level(logging.INFO):
        assert live_strategy_reason("YES", .5, NOW + timedelta(hours=3), NOW, settings) == "live_strategy_yes_outside_time_window"
        assert live_strategy_reason("YES", .5, NOW + timedelta(hours=2), NOW, settings) is None
    assert "us_best_ask=0.5" in caplog.text
    assert "price_range=(0.25, 0.85) max_hours=2 result=allow" in caplog.text
