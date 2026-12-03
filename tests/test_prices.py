"""The price hub answers all entries with as few requests as possible."""

# pylint: disable=protected-access

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from custom_components.gas_station_spain.prices import STORE_KEY, PriceHub
from gas_station_spain_api.exceptions import GasStationServerUnavailableException
from gas_station_spain_api.gas_station import GasStation
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

GIRONA = range(1, 11)  # ten stations in province 17


def _station(station_id: int, postal_code: str = "17001") -> GasStation:
    return GasStation(
        id=station_id,
        marquee="Repsol",
        address=f"CALLE {station_id}",
        province="GIRONA",
        latitude=41.98,
        longitude=2.82,
        municipality="Girona",
        postal_code=postal_code,
    )


@pytest.fixture
def api():
    """The library calls the hub makes."""
    with (
        patch("custom_components.gas_station_spain.prices.gss.get_gas_station", AsyncMock(side_effect=_station)) as station,
        patch(
            "custom_components.gas_station_spain.prices.gss.get_prices_by_province",
            AsyncMock(side_effect=lambda province, product: {s: 1.0 + product / 100 + s / 1000 for s in GIRONA}),
        ) as by_province,
        patch(
            "custom_components.gas_station_spain.prices.gss.get_prices",
            AsyncMock(side_effect=lambda station_id: {1: 1.5, 3: 1.6, 4: 1.7, 5: 1.8}),
        ) as prices,
        patch("custom_components.gas_station_spain.prices.gss.get_price", AsyncMock(return_value=1.7)) as price,
    ):
        yield {"station": station, "by_province": by_province, "prices": prices, "price": price}


async def _ask_all(hub: PriceHub, station_ids) -> list[dict[int, float]]:
    return await asyncio.gather(*(hub.prices(s) for s in station_ids))


async def test_ten_stations_one_product_need_one_request(hass: HomeAssistant, api) -> None:
    hub = PriceHub(hass)
    for s in GIRONA:
        hub.want(s, 4)
    answers = await _ask_all(hub, GIRONA)
    assert api["by_province"].await_count == 1
    assert api["by_province"].await_args.args == (17, 4)
    assert answers[0] == {4: pytest.approx(1.041)}
    assert api["prices"].await_count == 0 and api["price"].await_count == 0


async def test_requests_of_all_entries_are_answered_together(hass: HomeAssistant, api) -> None:
    hub = PriceHub(hass)
    for s in GIRONA:
        hub.want(s, 4)
    await _ask_all(hub, GIRONA)
    await _ask_all(hub, GIRONA)  # within FRESH: no new request
    assert api["by_province"].await_count == 1


async def test_few_stations_are_asked_for_one_by_one(hass: HomeAssistant, api) -> None:
    hub = PriceHub(hass)
    hub.want(1)
    hub.want(2)
    await _ask_all(hub, [1, 2])
    assert api["prices"].await_count == 2 and api["by_province"].await_count == 0


async def test_cheapest_way_per_province(hass: HomeAssistant, api) -> None:
    """Ten stations for one product and one for all: four product requests, not eleven."""
    hub = PriceHub(hass)
    for s in GIRONA:
        hub.want(s, 4)
    hub.want(10)  # station 10 also for all its products (unknown at first)
    await _ask_all(hub, GIRONA)
    # products of station 10 unknown: asked for on its own, the other nine together
    assert api["prices"].await_count == 1 and api["by_province"].await_count == 1
    assert api["price"].await_count == 0
    api["by_province"].reset_mock()
    hub._fetched -= timedelta(hours=1)
    api["prices"].reset_mock()
    await _ask_all(hub, GIRONA)
    assert api["prices"].await_count == 0
    assert sorted(c.args[1] for c in api["by_province"].await_args_list) == [1, 3, 4, 5]


async def test_single_station_needs_no_station_data(hass: HomeAssistant, api) -> None:
    hub = PriceHub(hass)
    hub.want(1, 4)
    assert await hub.prices(1) == {4: 1.7}
    assert api["station"].await_count == 0 and api["price"].await_count == 1


async def test_station_data_is_asked_for_once_and_kept(hass: HomeAssistant, hass_storage, api) -> None:
    hub = PriceHub(hass)
    first = await hub.station(5)
    again = await hub.station(5)
    assert first == again and first.postal_code == "17001"
    assert api["station"].await_count == 1
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert hass_storage[STORE_KEY]["data"]["stations"]["5"]["address"] == "CALLE 5"
    # after a restart: from the store
    assert (await PriceHub(hass).station(5)).address == "CALLE 5"
    assert api["station"].await_count == 1


async def test_unavailable_website_reaches_every_entry_and_keeps_prices(hass: HomeAssistant, api) -> None:
    hub = PriceHub(hass)
    for s in GIRONA:
        hub.want(s, 4)
    await _ask_all(hub, GIRONA)
    hub._fetched -= timedelta(hours=1)
    api["by_province"].side_effect = GasStationServerUnavailableException(503)
    results = await asyncio.gather(*(hub.prices(s) for s in GIRONA), return_exceptions=True)
    assert all(isinstance(r, GasStationServerUnavailableException) for r in results)
    assert api["by_province"].await_count == 3  # one request and its retry, not one per station
    assert hub._prices[1] == {4: pytest.approx(1.041)}


async def test_a_failed_request_is_tried_once_more(hass: HomeAssistant, api) -> None:
    hub = PriceHub(hass)
    for s in GIRONA:
        hub.want(s, 4)
    batch = {s: 1.5 for s in GIRONA}
    api["by_province"].side_effect = [GasStationServerUnavailableException(503), batch]
    assert await hub.prices(3) == {4: 1.5}
    assert api["by_province"].await_count == 2


async def test_what_was_read_is_kept_when_another_request_fails(hass: HomeAssistant, api) -> None:
    """Diesel can be read, petrol not: diesel stations get prices, petrol stations an error."""
    hub = PriceHub(hass)
    for s in range(1, 6):
        hub.want(s, 4)
    for s in range(6, 11):
        hub.want(s, 1)

    async def by_province(province, product):
        if product == 1:
            raise GasStationServerUnavailableException(503)
        return {s: 1.7 for s in GIRONA}

    api["by_province"].side_effect = by_province
    results = await asyncio.gather(*(hub.prices(s) for s in GIRONA), return_exceptions=True)
    assert results[:5] == [{4: 1.7}] * 5
    assert all(isinstance(r, GasStationServerUnavailableException) for r in results[5:])
    # a failed station is not answered from the cache, the next call asks again
    api["by_province"].side_effect = lambda province, product: {s: 1.6 for s in GIRONA}
    assert await hub.prices(7) == {1: 1.6}
