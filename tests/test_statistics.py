"""Run the real coordinator against an in-memory recorder with a fake API."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.energi_fyn.api import EnergiFynClient
from custom_components.energi_fyn.const import DOMAIN
from custom_components.energi_fyn.coordinator import DK, EnergiFynCoordinator


def _day(day: datetime, skip_hours=(), kwh=1.0):
    return {
        "period": None,
        "consumptionValues": [
            {
                "date": (day + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S"),
                "meassurements": [{"kWh": kwh}],
                "price": 2.0,
            }
            for h in range(24)
            if h not in skip_hours
        ],
    }


def _fake_client(calls):
    client = MagicMock(spec=EnergiFynClient)
    client.meter_id = EnergiFynClient.meter_id
    client.estates = AsyncMock(
        return_value=[
            {
                "estateId": 1,
                "squareMeters": 150,
                "heating": "Fjernvarme",
                "residents": {"adults": 2, "teenagers": 1, "children": 1},
                "electricCars": {"numberOfElectricCars": 0},
                "meters": [
                    {
                        "number": "3",
                        "installationId": "9",
                        "isActive": True,
                        "name": "Elmåler",
                        "counters": [
                            {
                                "unitType": "KWH",
                                "estimatedConsumption": 4753.0,
                                "readingMethod": "Net",
                                "latestReading": {
                                    "value": 22785.0,
                                    "date": "2022-03-31T00:00:00",
                                },
                            }
                        ],
                    }
                ],
            }
        ]
    )
    client.products = AsyncMock(
        return_value=[
            {
                "name": "SpotEl",
                "productType": "El",
                "toDate": None,
                "installationNumber": "9",
                "productLevel": "Main",
                "price": 105.34,
                "priceUnit": "Øre",
                "priceAddVat": True,
                "fromDate": "2022-11-01T00:00:00",
            },
            {
                "name": "Old",
                "productType": "El",
                "toDate": "2022-10-31T23:59:59",
                "installationNumber": "9",
            },
            {
                "name": "Fiber",
                "productType": "Internet",
                "toDate": None,
                "installationNumber": "70",
            },
        ]
    )

    async def consumption(cust, estate, meter, start, end, hourly):
        calls.append((start, end, hourly))
        if not hourly:  # month view
            days = [
                _day(start)["consumptionValues"][0]
                | {"date": (start + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00")}
                | {"meassurements": [{"kWh": 10.0 + i}], "price": 20.0 + i}
                for i in range(9)
            ]
            return {
                "period": {
                    "consumption": 150.0,
                    "price": 300.0,
                    "benchmarkValue": 100.0,
                },
                "consumptionValues": days,
            }
        if start.date() >= datetime.now(DK).date():
            raise aiohttp.ClientResponseError(MagicMock(), (), status=500)
        return _day(start, skip_hours=(2,))  # a gap must not break the sum

    client.consumption = AsyncMock(side_effect=consumption)
    client.prices = AsyncMock(side_effect=_prices)
    return client


def _price_row(start: datetime, spot: float, confidence="Actual"):
    """A marketandfeeprices row as the API sends it (øre, VAT included)."""
    return {
        "dateTimeOffset": start.isoformat(),
        "dateTime": start.replace(tzinfo=None).isoformat(),
        "marketPrice": {
            "elements": [{"price": spot, "tarifArt": None, "name": "Nordpool West"}],
            "totalPrice": round(spot),
        },
        "feesPrice": {
            "elements": [
                {"price": 8.75, "tarifArt": "EK-99", "name": "Handel"},
                {"price": 25.0, "tarifArt": "NT-10", "name": "Nettarif"},
            ],
            "totalPrice": 34,
        },
        "totalPrice": round(spot + 33.75),
        "priceLevelIndicator": "Mid",
        "isVatIncluded": True,
        "confidence": confidence,
    }


async def _prices(cust, estate, installation, day, forecast=True):
    """Two published days (spot = 100 + hour of day), then a forecast day."""
    assert installation == "9"
    midnight = day.replace(tzinfo=DK) if day.tzinfo is None else day
    return [
        _price_row(
            (midnight + timedelta(hours=h)).astimezone(DK),
            100.0 + h % 24,
            "Actual" if h < 48 else "Medium",
        )
        for h in range(72)
    ]


async def test_import_is_cumulative_and_idempotent(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
):
    entry = MockConfigEntry(
        domain=DOMAIN, data={"customer_id": "1", "refresh_token": "x", "username": "u"}
    )
    entry.add_to_hass(hass)
    calls = []
    coord = EnergiFynCoordinator(hass, entry, _fake_client(calls))
    await coord._async_setup()
    assert coord.meters[0].slug == "3_9"

    data = await coord._async_update_data()
    await async_wait_recording_done(hass)
    d = data["3_9"]
    # month and previous month are both served by the same fake: 9 days of 10..18 kWh
    assert d.month_kwh == 150.0 and d.month_vs_benchmark == 50.0
    assert d.prev_month_kwh == 150.0
    assert (
        d.day_kwh == 18.0
        and d.day_cost == 28.0
        and d.day_avg_price == round(28 / 18, 4)
    )
    assert d.week_kwh == 7 * 0 + sum(10.0 + i for i in range(2, 9))
    assert (
        d.product_name == "SpotEl" and d.product_price == 105.34 and d.product_vat_added
    )
    assert d.last_reading == 22785.0 and d.estimated_annual_kwh == 4753.0
    assert (d.area, d.residents, d.heating, d.electric_cars) == (
        150,
        4,
        "Fjernvarme",
        0,
    )
    assert d.day_peak_kwh == 1.0 and d.day_peak_hour is not None

    sid = f"{DOMAIN}:3_9_consumption"
    start = dt_util.utcnow() - timedelta(days=40)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {sid},
        "hour",
        None,
        {"sum", "state"},
    )
    rows = stats[sid]
    assert len(rows) == 30 * 23  # 30 backfilled days, 23 hours each (hour 2 missing)
    sums = [r["sum"] for r in rows]
    assert sums == sorted(sums) and sums[-1] == 30 * 23 * 1.0

    # second run re-imports the last day and must not double count
    await coord._async_update_data()
    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, None, {sid}, "hour", None, {"sum"}
    )
    assert stats[sid][-1]["sum"] == 30 * 23 * 1.0
    cost = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {f"{DOMAIN}:3_9_cost"},
        "hour",
        None,
        {"sum"},
    )
    assert cost[f"{DOMAIN}:3_9_cost"][-1]["sum"] == 30 * 23 * 2.0


async def test_full_setup_creates_sensors(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
):
    from unittest.mock import patch

    from homeassistant.helpers import entity_registry as er

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="1",
        data={"customer_id": "1", "refresh_token": "x", "username": "u"},
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.energi_fyn.EnergiFynClient", return_value=_fake_client([])
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(reg, entry.entry_id)
    by_key = {e.unique_id.split("_", 3)[-1]: e for e in entries}
    assert len(entries) == 23
    day = hass.states.get(by_key["day_consumption"].entity_id)
    assert day.state == "18.0" and day.attributes["date"]
    assert day.attributes["device_class"] == "energy"
    assert hass.states.get(by_key["month_vs_benchmark"].entity_id).state == "50.0"
    assert hass.states.get(by_key["product"].entity_id).state == "SpotEl"
    # static home profile sensors exist but are disabled until the user opts in
    assert by_key["home_area"].disabled_by is not None
    assert hass.states.get(by_key["home_area"].entity_id) is None


def test_parse_price_sums_elements():
    from custom_components.energi_fyn.coordinator import _parse_price

    start = datetime(2026, 12, 25, tzinfo=DK)
    p = _parse_price(_price_row(start, 114.05))
    # 114.05 + 8.75 + 25.0 øre, not the rounded totalPrice
    assert p.total == 1.478 and p.spot == 1.1405 and p.fees == 0.3375
    assert p.start == dt_util.as_utc(start) and not p.is_forecast
    assert _parse_price(_price_row(start, 1.0, "Low")).is_forecast


async def _setup(hass, options=None):
    from unittest.mock import patch

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="1",
        data={"customer_id": "1", "refresh_token": "x", "username": "u"},
        options=options or {},
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.energi_fyn.EnergiFynClient", return_value=_fake_client([])
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_price_sensor(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
):
    from homeassistant.helpers import entity_registry as er

    entry = await _setup(hass)
    reg = er.async_get(hass)
    ent = next(
        e
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if e.unique_id == "1_3_9_price"
    )
    state = hass.states.get(ent.entity_id)
    hour = dt_util.now(DK).hour
    assert float(state.state) == round((100.0 + hour + 33.75) / 100, 4)
    assert state.attributes["unit_of_measurement"] == "DKK/kWh"
    assert len(state.attributes["today"]) == 24
    assert len(state.attributes["tomorrow"]) == 24
    assert len(state.attributes["forecast"]) == 24
    assert state.attributes["tomorrow_available"] is True
    assert state.attributes["today_min"] == 1.3375


def _import_plug_stats(hass, plug: str, hours: int = 3, step_wh: float = 100.0):
    """Hourly history for a plug counting `step_wh` per hour, ending last hour."""
    from homeassistant.components.recorder.models import (
        StatisticData,
        StatisticMeanType,
        StatisticMetaData,
    )
    from homeassistant.components.recorder.statistics import async_import_statistics

    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    starts = [now - timedelta(hours=h) for h in range(hours, 0, -1)]
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name="Plug energy",
            source="recorder",
            statistic_id=plug,
            unit_class="energy",
            unit_of_measurement="Wh",
        ),
        [
            StatisticData(start=h, state=step_wh * (i + 1), sum=step_wh * (i + 1))
            for i, h in enumerate(starts)
        ],
    )
    return starts


async def test_device_cost_sensor(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
):
    """The sensor is the priced history plus what was used since, at today's price."""
    from homeassistant.helpers import entity_registry as er

    plug = "sensor.plug_energy"
    starts = _import_plug_stats(hass, plug)  # 100 Wh per hour, reading 300 Wh
    await async_wait_recording_done(hass)
    hass.states.async_set(plug, "300", {"unit_of_measurement": "Wh"})
    entry = await _setup(hass, {"cost_entities": [plug]})
    await async_wait_recording_done(hass)
    reg = er.async_get(hass)
    ent = next(
        e
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if "_cost_" in e.unique_id and "_cost_month_" not in e.unique_id
    )

    def price(hour: datetime) -> float:
        return round((100.0 + hour.astimezone(DK).hour + 33.75) / 100, 4)

    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        starts[0],
        None,
        {plug},
        "hour",
        {"energy": "kWh"},
        {"change"},
    )
    history = sum(
        r["change"] * price(dt_util.utc_from_timestamp(r["start"]))
        for r in stats[plug]
        if r["change"]
    )
    now_price = price(dt_util.utcnow())
    month_ent = next(
        e
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if "_cost_month_" in e.unique_id
    )
    assert month_ent.translation_key == "device_cost_month"
    month_state = hass.states.get(month_ent.entity_id)
    assert month_state.attributes["month"] == dt_util.now(DK).strftime("%Y-%m")
    cost = hass.states.get(ent.entity_id)
    assert history > 0
    assert float(cost.state) == pytest.approx(history, abs=1e-4)
    assert cost.attributes["device_class"] == "monetary"
    assert "state_class" not in cost.attributes

    # 0.2 kWh more since the last priced hour, at this hour's price
    hass.states.async_set(plug, "500", {"unit_of_measurement": "Wh"})
    await hass.async_block_till_done()
    assert float(hass.states.get(ent.entity_id).state) == pytest.approx(
        history + 0.2 * now_price, abs=1e-4
    )

    # unavailable keeps the priced history; a reset counts from zero
    hass.states.async_set(plug, "unavailable")
    await hass.async_block_till_done()
    assert float(hass.states.get(ent.entity_id).state) == pytest.approx(
        history, abs=0.01
    )
    hass.states.async_set(plug, "100", {"unit_of_measurement": "Wh"})
    await hass.async_block_till_done()
    assert float(hass.states.get(ent.entity_id).state) == pytest.approx(
        history + 0.1 * now_price, abs=1e-4
    )

    # deselecting the source reloads the entry and removes its cost sensor
    from unittest.mock import patch

    with patch(
        "custom_components.energi_fyn.EnergiFynClient", return_value=_fake_client([])
    ):
        hass.config_entries.async_update_entry(entry, options={"cost_entities": []})
        await hass.async_block_till_done()
    assert reg.async_get(ent.entity_id) is None
    assert reg.async_get(month_ent.entity_id) is None


async def test_device_cost_sensor_joins_plug_device(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    plug_entry = MockConfigEntry(domain="esphome")
    plug_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=plug_entry.entry_id,
        identifiers={("esphome", "plug")},
        name="Rack plug",
    )
    reg = er.async_get(hass)
    plug = reg.async_get_or_create(
        "sensor", "esphome", "plug_energy", device_id=device.id
    ).entity_id
    hass.states.async_set(plug, "1.0", {"unit_of_measurement": "kWh"})

    entry = await _setup(hass, {"cost_entities": [plug]})
    cost = next(
        e
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
        if "_cost_" in e.unique_id and "_cost_month_" not in e.unique_id
    )
    assert cost.device_id == device.id
    assert hass.states.get(cost.entity_id).name == "Rack plug Electricity cost"


async def test_device_cost_statistics_backfill(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
):
    """A plug's past hourly kWh is priced hour by hour and imported as DKK."""
    from homeassistant.components.recorder.models import (
        StatisticData,
        StatisticMeanType,
        StatisticMetaData,
    )
    from homeassistant.components.recorder.statistics import async_import_statistics

    plug = "sensor.plug_energy"
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    hours = [now - timedelta(hours=h) for h in range(48, 0, -1)]
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name="Plug energy",
            source="recorder",
            statistic_id=plug,
            unit_class="energy",
            unit_of_measurement="Wh",
        ),
        [
            StatisticData(start=h, state=100.0 * (i + 1), sum=100.0 * (i + 1))
            for i, h in enumerate(hours)
        ],
    )
    await async_wait_recording_done(hass)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"customer_id": "1", "refresh_token": "x", "username": "u"},
        options={"cost_entities": [plug]},
    )
    entry.add_to_hass(hass)
    client = _fake_client([])
    coord = EnergiFynCoordinator(hass, entry, client)
    await coord._async_setup()

    for _ in range(2):  # a second poll must not double count
        await coord._async_update_data()
        await async_wait_recording_done(hass)

    sid = f"{DOMAIN}:cost_sensor_plug_energy"
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        hours[0],
        None,
        {sid, plug},
        "hour",
        {"energy": "kWh"},
        {"change", "sum"},
    )

    def price(hour: datetime) -> float:  # matches _prices: spot 100 + local hour
        return round((100.0 + hour.astimezone(DK).hour + 33.75) / 100, 4)

    expected = sum(
        r["change"] * price(dt_util.utc_from_timestamp(r["start"]))
        for r in stats[plug]
        if r["change"]
    )
    assert expected > 0
    assert stats[sid][-1]["sum"] == pytest.approx(expected)

    # this month = the cost of the hours since local midnight on the 1st
    from custom_components.energi_fyn.coordinator import month_start_local

    month_start = month_start_local(dt_util.utcnow())
    priced = coord.device_costs[plug]
    assert priced.total == pytest.approx(expected)
    assert priced.month == pytest.approx(
        sum(
            r["change"]
            for r in stats[sid]
            if dt_util.utc_from_timestamp(r["start"]) >= month_start
        )
    )
    # yesterday's prices came from the price API's past-day answer
    assert any(not c.kwargs.get("forecast", True) for c in client.prices.call_args_list)
