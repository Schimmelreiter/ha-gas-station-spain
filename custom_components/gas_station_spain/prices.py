"""One place for the price requests of all entries.

Every entry used to ask the website on its own: a request for the station
data at each start and one per station and product every two hours. With
many stations that is a burst of requests at each start of Home Assistant.

The hub collects the requests of all entries for a few seconds and answers
them together, with as few requests as possible:

- Per province it either asks for each product once (all stations of the
  province in one answer) or for each station once (all its products in one
  answer), whichever needs fewer requests.
- Station data (address, location, postal code) is asked for once and kept
  in a store, not at every start. Once a week the station list of each
  province refreshes it (one request per province) and finds stations that
  closed: a station missing from the list on two checks a day apart gets a
  repair issue.
- The requests run one after the other, not all at once.
"""

from __future__ import annotations

import asyncio
from dataclasses import fields
from datetime import datetime, timedelta
import logging
from typing import Any

import aiohttp
import gas_station_spain_api as gss
from gas_station_spain_api import GasStationServerUnavailableException
from gas_station_spain_api.gas_station import GasStation

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .search import format_address

_LOGGER = logging.getLogger(__name__)

HUB = f"{DOMAIN}_hub"
STORE_KEY = f"{DOMAIN}.stations"
STORE_VERSION = 1
# Requests of all entries arriving within this time are answered together
GATHER_SECONDS = 5
# Prices fetched less than this ago are not fetched again
FRESH = timedelta(minutes=10)
# The website fails about every other request at times, also when asked
# rarely. A failed request is tried once more after this many seconds.
RETRY_SECONDS = 10
_UNAVAILABLE = (GasStationServerUnavailableException, aiohttp.ClientError, TimeoutError)
# Station data is checked against the station list of its province this often
CHECK_EVERY = timedelta(days=7)
# A station missing from the list is checked again after this time
CHECK_MISSING_AGAIN = timedelta(days=1)
ISSUE_CLOSED = "station_closed_{}"
_FIELDS = [f.name for f in fields(GasStation)]


def get_hub(hass: HomeAssistant) -> PriceHub:
    """The price hub of this Home Assistant instance."""
    if (hub := hass.data.get(HUB)) is None:
        hub = hass.data[HUB] = PriceHub(hass)
    return hub


class PriceHub:
    """Prices and station data for all entries."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the hub."""
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, STORE_KEY)
        self._stations: dict[str, dict[str, Any]] | None = None
        self._checked: dict[str, str] = {}  # province -> last check (ISO)
        self._missing: dict[str, str] = {}  # station -> first time missing (ISO)
        self._wanted: dict[int, set[int] | None] = {}
        self._prices: dict[int, dict[int, float]] = {}
        self._fetched: datetime | None = None
        self._failed: dict[int, Exception] = {}
        self._pending: asyncio.Future[None] | None = None
        self._lock = asyncio.Lock()
        self.requests = 0

    def want(self, station_id: int, product_id: int | None = None) -> None:
        """Register a station, for one product or (None) for all it sells."""
        current = self._wanted.get(station_id, set())
        if product_id is None or current is None:
            self._wanted[station_id] = None
        else:
            current.add(product_id)
            self._wanted[station_id] = current

    async def _load(self) -> None:
        if self._stations is None:
            data = (await self._store.async_load()) or {}
            self._stations = data.get("stations", {})
            self._checked = data.get("checked", {})
            self._missing = data.get("missing", {})

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"stations": self._stations, "checked": self._checked, "missing": self._missing}, 10)

    def _keep(self, station: GasStation) -> None:
        self._stations[str(station.id)] = {
            name: value for name in _FIELDS if isinstance(value := getattr(station, name, None), (str, int, float))
        }

    async def stored_station(self, station_id: int) -> GasStation | None:
        """Station data from the store only, without asking the website."""
        await self._load()
        if (stored := self._stations.get(str(station_id))) is None:
            return None
        return GasStation(**{name: stored.get(name) for name in _FIELDS})

    async def station(self, station_id: int) -> GasStation:
        """Station data, from the store or asked for once."""
        await self._load()
        key = str(station_id)
        if key not in self._stations:
            async with self._lock:
                if key not in self._stations:
                    self.requests += 1
                    self._keep(await gss.get_gas_station(station_id))
                    self._save()
        return GasStation(**{name: self._stations[key].get(name) for name in _FIELDS})

    async def prices(self, station_id: int) -> dict[int, float]:
        """Prices of a station by product id; raises if the website cannot be read."""
        if self._fetched and dt_util.utcnow() - self._fetched < FRESH and station_id in self._prices and station_id not in self._failed:
            return self._prices[station_id]
        if self._pending is None:
            self._pending = self.hass.loop.create_future()
            self.hass.async_create_background_task(self._fetch_later(self._pending), f"{DOMAIN} prices")
        await asyncio.shield(self._pending)
        if (err := self._failed.get(station_id)) is not None:
            raise err
        return self._prices.get(station_id, {})

    async def _request(self, call, *args, **kwargs):
        """One request; a failed one is tried once more a little later."""
        self.requests += 1
        try:
            return await call(*args, **kwargs)
        except _UNAVAILABLE:
            await asyncio.sleep(RETRY_SECONDS)
            self.requests += 1
            return await call(*args, **kwargs)

    async def _fetch_later(self, pending: asyncio.Future[None]) -> None:
        await asyncio.sleep(GATHER_SECONDS)
        self._pending = None
        try:
            await self._fetch()
        except Exception as err:  # noqa: BLE001 - handed to every waiting entry
            pending.set_exception(err)
        else:
            pending.set_result(None)

    async def _fetch(self) -> None:
        """Fetch the prices of all registered stations, with as few requests as possible."""
        by_province: dict[str, list[int]] = {}
        for station_id in list(self._wanted):
            province = ""
            if len(self._wanted) > 1:  # a province request only pays off for several stations
                try:
                    postal_code = (await self.station(station_id)).postal_code
                except Exception as err:  # noqa: BLE001 - then this station is asked for on its own
                    _LOGGER.debug("No station data for station=%s: %s", station_id, err)
                else:
                    if isinstance(postal_code, str) and len(postal_code) == 5:
                        province = postal_code[:2]
            by_province.setdefault(province, []).append(station_id)

        new: dict[int, dict[int, float]] = {}
        failed: dict[int, Exception] = {}
        for province, station_ids in by_province.items():
            # A station wanted for all products whose products are not known
            # yet is asked for on its own; then it is known for the next time.
            unknown = [s for s in station_ids if self._wanted[s] is None and not self._prices.get(s)]
            known = [s for s in station_ids if s not in unknown]
            needed: set[int] = set()
            for station_id in known:
                wanted = self._wanted[station_id]
                needed |= set(self._prices[station_id]) if wanted is None else wanted
            if province and len(needed) < len(known):
                for product_id in sorted(needed):
                    try:
                        batch = await self._request(gss.get_prices_by_province, int(province), product_id)
                    except _UNAVAILABLE as err:
                        for station_id in known:
                            wanted = self._wanted[station_id]
                            if wanted is None or product_id in wanted:
                                failed[station_id] = err
                        continue
                    for station_id in known:
                        wanted = self._wanted[station_id]
                        if station_id in batch and (wanted is None or product_id in wanted):
                            new.setdefault(station_id, {})[product_id] = batch[station_id]
            else:
                unknown += known
            for station_id in unknown:
                wanted = self._wanted[station_id]
                try:
                    if wanted is not None and len(wanted) == 1:
                        (product_id,) = wanted
                        price = await self._request(gss.get_price, station_id=station_id, product_id=product_id)
                        new[station_id] = {} if price is None else {product_id: price}
                    else:
                        new[station_id] = await self._request(gss.get_prices, station_id)
                except _UNAVAILABLE as err:
                    failed[station_id] = err
        _LOGGER.debug("Prices of %s stations in %s provinces fetched, %s failed", len(new), len(by_province), len(failed))
        # what was read is kept, also when other requests failed
        for station_id, prices in new.items():
            self._prices[station_id] = {**self._prices.get(station_id, {}), **prices}
        self._failed = failed
        self._fetched = dt_util.utcnow()
        await self._check_one_province([p for p in by_province if p])

    async def _check_one_province(self, provinces: list[str]) -> None:
        """Refresh station data and find closed stations, one due province per round."""
        await self._load()
        now = dt_util.utcnow()
        due = [p for p in provinces if (last := dt_util.parse_datetime(self._checked.get(p, ""))) is None or now - last >= CHECK_EVERY]
        if not due:
            return
        province = min(due, key=lambda p: self._checked.get(p, ""))
        try:
            listed = {s.id: s for s in await self._request(gss.get_gas_stations, province_id=int(province))}
        except _UNAVAILABLE as err:
            _LOGGER.debug("Station list of province %s not available: %s", province, err)
            return
        if not listed:
            return  # an empty answer is no proof that all stations closed
        next_check = now
        for station_id in self._wanted:
            key = str(station_id)
            stored = self._stations.get(key, {})
            postal_code = stored.get("postal_code")
            if not (isinstance(postal_code, str) and postal_code[:2] == province):
                continue
            if station_id in listed:
                self._keep(listed[station_id])
                if self._missing.pop(key, None) is not None:
                    ir.async_delete_issue(self.hass, DOMAIN, ISSUE_CLOSED.format(station_id))
                continue
            first = dt_util.parse_datetime(self._missing.get(key, ""))
            if first is None:
                self._missing[key] = now.isoformat()
                # check again soon instead of in a week
                next_check = min(next_check, now - CHECK_EVERY + CHECK_MISSING_AGAIN)
            elif now - first >= CHECK_MISSING_AGAIN:
                _LOGGER.warning("Station %s is no longer listed by the website, it may have closed", station_id)
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    ISSUE_CLOSED.format(station_id),
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="station_closed",
                    translation_placeholders={
                        "station": f"{stored.get('marquee', '')} {format_address(str(stored.get('address', station_id)))}".strip()
                    },
                )
        self._checked[province] = next_check.isoformat()
        self._save()
