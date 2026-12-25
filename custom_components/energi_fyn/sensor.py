"""Sensors for Energi Fyn."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfArea,
    UnitOfEnergy,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device import async_entity_id_to_device
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from . import EnergiFynConfigEntry
from .const import CONF_COST_ENTITIES, DOMAIN
from .coordinator import (
    DK,
    EnergiFynCoordinator,
    Meter,
    MeterData,
    PricePoint,
    month_start_local,
    price_at,
)


@dataclass(frozen=True, kw_only=True)
class EnergiFynSensorDescription(SensorEntityDescription):
    value_fn: Callable[[MeterData], StateType | datetime]
    attr_fn: Callable[[MeterData], dict[str, Any]] | None = None


_KWH = UnitOfEnergy.KILO_WATT_HOUR


def _energy(
    key: str, field: str, precision: int = 2, **kw: Any
) -> EnergiFynSensorDescription:
    return EnergiFynSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=_KWH,
        suggested_display_precision=precision,
        value_fn=lambda d: getattr(d, field),
        **kw,
    )


def _cost(key: str, field: str) -> EnergiFynSensorDescription:
    return EnergiFynSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="DKK",
        suggested_display_precision=2,
        value_fn=lambda d: getattr(d, field),
    )


def _plain(key: str, field: str, **kw: Any) -> EnergiFynSensorDescription:
    return EnergiFynSensorDescription(
        key=key, translation_key=key, value_fn=lambda d: getattr(d, field), **kw
    )


def _day_attrs(d: MeterData) -> dict[str, Any]:
    return {
        "date": d.day.date().isoformat() if d.day else None,
        "estimated": d.day_estimated,
    }


_STATIC = {
    "entity_category": EntityCategory.DIAGNOSTIC,
    "entity_registry_enabled_default": False,
}

SENSORS: tuple[EnergiFynSensorDescription, ...] = (
    # latest published day
    _energy("day_consumption", "day_kwh", attr_fn=_day_attrs),
    _cost("day_cost", "day_cost"),
    _plain(
        "day_avg_price",
        "day_avg_price",
        native_unit_of_measurement="DKK/kWh",
        suggested_display_precision=3,
    ),
    EnergiFynSensorDescription(
        key="day_peak_hour",
        translation_key="day_peak_hour",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=_KWH,
        suggested_display_precision=2,
        value_fn=lambda d: d.day_peak_kwh,
        attr_fn=lambda d: {
            "hour_start": d.day_peak_hour.astimezone(DK).isoformat()
            if d.day_peak_hour
            else None
        },
    ),
    # last 7 published days
    _energy("week_consumption", "week_kwh", 1),
    _cost("week_cost", "week_cost"),
    # months
    _energy("month_consumption", "month_kwh", 1),
    _cost("month_cost", "month_cost"),
    _energy("month_benchmark", "month_benchmark", 1),
    _plain(
        "month_vs_benchmark",
        "month_vs_benchmark",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    _energy("prev_month_consumption", "prev_month_kwh", 1),
    _cost("prev_month_cost", "prev_month_cost"),
    _energy("prev_month_benchmark", "prev_month_benchmark", 1),
    _plain(
        "prev_month_vs_benchmark",
        "prev_month_vs_benchmark",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    # meter / settlement
    _energy(
        "last_meter_reading",
        "last_reading",
        0,
        entity_category=EntityCategory.DIAGNOSTIC,
        attr_fn=lambda d: {
            "reading_date": d.last_reading_date.date().isoformat()
            if d.last_reading_date
            else None,
            "reading_method": d.reading_method,
        },
    ),
    _energy(
        "estimated_annual_consumption",
        "estimated_annual_kwh",
        0,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # electricity product
    _plain(
        "product",
        "product_name",
        entity_category=EntityCategory.DIAGNOSTIC,
        attr_fn=lambda d: {
            "since": d.product_from.date().isoformat() if d.product_from else None
        },
    ),
    # Energi Fyn only labels this price "Øre"; what it is per is not stated, so don't claim a rate.
    _plain(
        "product_price",
        "product_price",
        native_unit_of_measurement="øre",
        entity_category=EntityCategory.DIAGNOSTIC,
        attr_fn=lambda d: {
            "price_unit_from_api": d.product_price_unit,
            "vat_added_on_top": d.product_vat_added,
        },
    ),
    # home profile (static)
    _plain(
        "home_area",
        "area",
        native_unit_of_measurement=UnitOfArea.SQUARE_METERS,
        **_STATIC,
    ),
    _plain("residents", "residents", **_STATIC),
    _plain("heating", "heating", **_STATIC),
    _plain("electric_cars", "electric_cars", **_STATIC),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergiFynConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        EnergiFynSensor(coordinator, meter, description)
        for meter in coordinator.meters
        for description in SENSORS
    ]
    entities += [EnergiFynPriceSensor(coordinator, m) for m in coordinator.meters]

    sources: list[str] = entry.options.get(CONF_COST_ENTITIES, [])
    if coordinator.meters:
        entities += [
            DeviceCostSensor(hass, coordinator, coordinator.meters[0], source, month)
            for source in sources
            for month in (False, True)
        ]
    # Drop cost sensors for sources the user has since deselected.
    reg = er.async_get(hass)
    keep = {
        _cost_unique_id(coordinator, s, month)
        for s in sources
        for month in (False, True)
    }
    for ent in er.async_entries_for_config_entry(reg, entry.entry_id):
        if ent.unique_id.startswith(_cost_unique_id(coordinator, "")) and (
            ent.unique_id not in keep
        ):
            reg.async_remove(ent.entity_id)
    async_add_entities(entities)


def _meter_device(coordinator: EnergiFynCoordinator, meter: Meter) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, f"{coordinator.customer_id}_{meter.slug}")},
        name=meter.name,
        manufacturer="Energi Fyn",
        model="Electricity meter",
    )


class EnergiFynSensor(CoordinatorEntity[EnergiFynCoordinator], SensorEntity):
    """Latest published day, or the month to date, for one meter."""

    _attr_has_entity_name = True
    entity_description: EnergiFynSensorDescription

    def __init__(
        self,
        coordinator: EnergiFynCoordinator,
        meter: Meter,
        description: EnergiFynSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._meter = meter
        self._attr_unique_id = (
            f"{coordinator.customer_id}_{meter.slug}_{description.key}"
        )
        self._attr_device_info = _meter_device(coordinator, meter)

    @property
    def native_value(self) -> StateType | datetime:
        return self.entity_description.value_fn(self.coordinator.data[self._meter.slug])

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attr_fn
        return fn(self.coordinator.data[self._meter.slug]) if fn else None


def _point_attrs(p: PricePoint) -> dict[str, Any]:
    return {
        "start": p.start.astimezone(DK).isoformat(),
        "price": p.total,
        "spot": p.spot,
        "fees": p.fees,
        "level": p.level,
        "confidence": p.confidence,
    }


class EnergiFynPriceSensor(CoordinatorEntity[EnergiFynCoordinator], SensorEntity):
    """The price right now, incl. fees and VAT, with the published and forecast hours."""

    _attr_has_entity_name = True
    _attr_translation_key = "price"
    _attr_native_unit_of_measurement = "DKK/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2
    # A week of hours is too big for the recorder (16 KiB attribute limit).
    _unrecorded_attributes = frozenset({"today", "tomorrow", "forecast"})

    def __init__(self, coordinator: EnergiFynCoordinator, meter: Meter) -> None:
        super().__init__(coordinator)
        self._meter = meter
        self._attr_unique_id = f"{coordinator.customer_id}_{meter.slug}_price"
        self._attr_device_info = _meter_device(coordinator, meter)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The price changes on the hour; the coordinator only polls every few hours.
        self.async_on_remove(
            async_track_time_change(self.hass, self._hour_changed, minute=0, second=0)
        )

    @callback
    def _hour_changed(self, _now: datetime) -> None:
        self.async_write_ha_state()

    @property
    def _prices(self) -> list[PricePoint]:
        data = self.coordinator.data.get(self._meter.slug)
        return data.prices if data else []

    @property
    def native_value(self) -> float | None:
        p = price_at(self._prices, dt_util.utcnow())
        return p.total if p else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        current = price_at(self._prices, now)
        today = dt_util.now(DK).date()
        tomorrow = today + timedelta(days=1)
        days: dict[str, list[dict[str, Any]]] = {
            "today": [],
            "tomorrow": [],
            "forecast": [],
        }
        for p in self._prices:
            day = p.start.astimezone(DK).date()
            if day < today:
                continue
            key = "today" if day == today else "tomorrow" if day == tomorrow else None
            if key and not p.is_forecast:
                days[key].append(_point_attrs(p))
            else:
                days["forecast"].append(_point_attrs(p))
        today_prices = [a["price"] for a in days["today"]]
        return {
            "spot": current.spot if current else None,
            "fees": current.fees if current else None,
            "level": current.level if current else None,
            "confidence": current.confidence if current else None,
            "today_min": min(today_prices, default=None),
            "today_max": max(today_prices, default=None),
            "today_average": round(sum(today_prices) / len(today_prices), 4)
            if today_prices
            else None,
            "tomorrow_available": bool(days["tomorrow"]),
            **days,
        }


def _cost_unique_id(
    coordinator: EnergiFynCoordinator, source: str, month: bool = False
) -> str:
    return f"{coordinator.customer_id}_cost_{'month_' if month else ''}{source}"


class DeviceCostSensor(CoordinatorEntity[EnergiFynCoordinator], SensorEntity):
    """Cost of one energy sensor in DKK: in total, or this calendar month.

    The coordinator prices the source's hourly history (see the
    energi_fyn:cost_<entity> statistic); on top of that this adds what the source
    has counted since the last priced hour, at the current hour's price. The next
    poll re-prices those hours exactly, so the value can move by a few øre.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "device_cost"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "DKK"
    _attr_suggested_display_precision = 2
    # No state_class: the hourly history is the energi_fyn:cost_<entity> statistic.
    # Long-term statistics of this state would count re-pricing as spending.

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: EnergiFynCoordinator,
        meter: Meter,
        source: str,
        month: bool = False,
    ) -> None:
        super().__init__(coordinator)
        self._meter = meter
        self._source = source
        self._month = month
        self._attr_unique_id = _cost_unique_id(coordinator, source, month)
        if month:
            self._attr_translation_key = "device_cost_month"
        # Sit on the source's own device, so the cost shows up next to its energy.
        if device := async_entity_id_to_device(hass, source):
            self.device_entry = device
        else:
            self._attr_has_entity_name = False
            state = hass.states.get(source)
            suffix = "cost this month" if month else "cost"
            self._attr_name = f"{state.name if state else source} {suffix}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._source], self._source_changed
            )
        )

    @callback
    def _source_changed(self, _event: Event[EventStateChangedData]) -> None:
        self.async_write_ha_state()

    def _source_kwh(self) -> float | None:
        state = self.hass.states.get(self._source)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            return EnergyConverter.convert(
                float(state.state),
                state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or _KWH,
                _KWH,
            )
        except (ValueError, TypeError, KeyError):
            return None

    @property
    def available(self) -> bool:
        return self._source in self.coordinator.device_costs

    @property
    def native_value(self) -> float | None:
        priced = self.coordinator.device_costs.get(self._source)
        if priced is None:
            return None
        now = dt_util.utcnow()
        if not self._month:
            cost = priced.total
        elif month_start_local(now) > priced.month_start:
            cost = 0.0  # a new month began since the last poll
        else:
            cost = priced.month
        kwh_now = self._source_kwh()
        if kwh_now is None or priced.kwh_then is None:
            return round(cost, 4)
        extra = kwh_now - priced.kwh_then
        if extra < 0:  # the source's counter was reset since the last priced hour
            extra = kwh_now
        data = self.coordinator.data.get(self._meter.slug)
        price = price_at(data.prices if data else [], now)
        if price is not None:
            cost += extra * price.total
        return round(cost, 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        priced = self.coordinator.device_costs.get(self._source)
        attrs: dict[str, Any] = {
            "source": self._source,
            "priced_until": priced.until.astimezone(DK).isoformat() if priced else None,
        }
        if self._month and priced:
            attrs["month"] = priced.month_start.strftime("%Y-%m")
        return attrs
