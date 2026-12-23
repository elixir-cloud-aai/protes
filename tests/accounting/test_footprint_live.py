"""Tests of live carbon intensities in the estimates of tasks (#626).

The estimates take the carbon intensity of a TES instance from the same
chain as the carbon routing plugins of FOCA (foca-plugins#127): a recent
live value of its grid zone (Wattnet, through the plugins' shared module),
else its label `carbon.intensity`, else the zone's static value
(`intensities`), else none. Each estimate records the value, its source
and the time that it refers to. The provider is a fake: no network.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import threading
import time
from typing import Any

from foca_plugins.generic.routing.carbon import live as shared
from foca_plugins.generic.routing.carbon.live import (
    LiveConfig,
    LiveIntensities,
    ProviderError,
    Reading,
)
from pydantic import ValidationError
import pytest
import tes

from pro_tes.accounting import Footprint, backend_parameters, usage_record
from pro_tes.accounting import footprint as footprint_module
from pro_tes.accounting.footprint import (
    SOURCE_LABEL,
    SOURCE_SETTINGS,
    close_live_intensities,
    estimate,
    live_intensities,
)

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
# a value of 45 minutes before NOW, as Wattnet's newest are about an hour old
LIVE_TIME = NOW - timedelta(minutes=45)
LIVE = {"zones": ["FI", "CZ"]}


def settings(**values: Any) -> Footprint:
    """Get settings of the estimates, as from the configuration.

    Args:
        **values: Settings (`custom.accounting.footprint`).

    Returns:
        The validated settings.
    """
    return Footprint.model_validate(values)


class FakeProvider:
    """Provider with fixed values, by zone; refuses unknown zones.

    Attributes:
        name: Name of the source.
        readings: Value of each zone.
        closed: Whether the provider was closed.
    """

    name = "wattnet"

    def __init__(self, readings: dict[str, Reading]) -> None:
        """Create the provider.

        Args:
            readings: Value of each zone.
        """
        self.readings = readings
        self.closed = False
        self.fetched = threading.Event()

    def fetch(self, zone: str) -> Reading:
        """Get the value of a zone.

        Args:
            zone: Normalized zone.

        Returns:
            The value.

        Raises:
            ProviderError: The zone has no value.
        """
        self.fetched.set()
        if zone not in self.readings:
            raise ProviderError(f"No current carbon intensity of zone {zone}")
        return self.readings[zone]

    def close(self) -> None:
        """Release resources."""
        self.closed = True


def cache(
    readings: dict[str, Reading], now: datetime = NOW, max_age: float = 10800.0
) -> LiveIntensities:
    """Get a cache of live values, filled once from a fake provider.

    Args:
        readings: Value of each zone.
        now: Current time of the cache's clock.
        max_age: Seconds after a value's time up to which it is used.

    Returns:
        The cache, without a thread.
    """
    provider = FakeProvider(readings)
    intensities = LiveIntensities(
        lambda: provider,
        zones=["FI", "CZ"],
        refresh_interval=900.0,
        max_age=max_age,
        clock=now.timestamp,
    )
    intensities.refresh(provider, threading.Event())
    return intensities


def reading(intensity: float, time: datetime = LIVE_TIME) -> Reading:
    """Get a live value of Wattnet.

    Args:
        intensity: Carbon intensity, in gCO2e/kWh.
        time: Time that the value refers to.

    Returns:
        The value.
    """
    return Reading(intensity=intensity, time=time, source="wattnet")


@pytest.fixture(autouse=True)
def no_live_caches() -> Iterator[None]:
    """Close the caches of live values of the process after each test."""
    yield
    close_live_intensities()


def test_config_live_default_off() -> None:
    """Live values are off by default."""
    assert Footprint().live is None
    assert Footprint().intensities_time is None


def test_config_live_shared_settings() -> None:
    """The settings of live values are those of the carbon routing plugins.

    15-minute refreshes, values used up to 3 hours, Wattnet's provider.
    """
    config = settings(live=LIVE)
    assert isinstance(config.live, LiveConfig)
    assert config.live.provider == "wattnet"
    assert config.live.zones == ["FI", "CZ"]
    assert config.live.refresh_interval == 900.0
    assert config.live.max_age == 10800.0


@pytest.mark.parametrize(
    "wattnet",
    [{"client_secret": "s3cr3t"}, {"client_id": "id"}, {"token": "t"}],
    ids=["secret", "client id", "token"],
)
def test_config_live_no_credentials(wattnet: dict[str, str]) -> None:
    """Credentials are refused in the settings (environment or files only)."""
    with pytest.raises(ValidationError, match="extra"):
        settings(live={**LIVE, "wattnet": wattnet})


def test_config_intensities_time() -> None:
    """The time of the static values is a date-time with a time zone."""
    config = settings(intensities_time="2024-01-01T00:00:00Z")
    assert config.intensities_time == datetime(2024, 1, 1, tzinfo=UTC)
    with pytest.raises(ValidationError):
        settings(intensities_time="2024-01-01T00:00:00")


def test_parameters_time_fraction() -> None:
    """Fractions of seconds of `intensities_time` are kept (UTC, RFC 3339)."""
    config = settings(
        intensities={"FI": 75.71}, intensities_time="2024-01-01T02:00:00.25+02:00"
    )
    parameters = backend_parameters({"carbon.zone": "FI"}, config)
    assert parameters.carbon_intensity_time == "2024-01-01T00:00:00.250000Z"


def test_parameters_live() -> None:
    """A recent live value of the zone counts, with its source and time."""
    config = settings(intensities={"FI": 75.71})
    live = cache({"FI": reading(41.5)})
    parameters = backend_parameters({"carbon.zone": "fi"}, config, live)
    assert parameters.carbon_intensity == 41.5
    assert parameters.carbon_intensity_source == "wattnet"
    assert parameters.carbon_intensity_time == "2026-12-15T11:15:00Z"


def test_parameters_live_over_label() -> None:
    """A live value of the zone takes precedence over `carbon.intensity`.

    As in the carbon routing plugins.
    """
    live = cache({"FI": reading(41.5)})
    labels = {"carbon.zone": "FI", "carbon.intensity": "10"}
    parameters = backend_parameters(labels, Footprint(), live)
    assert parameters.carbon_intensity == 41.5
    assert parameters.carbon_intensity_source == "wattnet"


def test_parameters_label_without_zone() -> None:
    """Without a zone, the label counts, also with live values."""
    live = cache({"FI": reading(41.5)})
    parameters = backend_parameters({"carbon.intensity": "10"}, Footprint(), live)
    assert parameters.carbon_intensity == 10.0
    assert parameters.carbon_intensity_source == SOURCE_LABEL
    assert parameters.carbon_intensity_time is None


def test_parameters_live_stale() -> None:
    """A value older than `max_age` (3 hours) gives way to the static one."""
    config = settings(
        intensities={"FI": 75.71}, intensities_time="2024-01-01T00:00:00Z"
    )
    live = cache({"FI": reading(41.5, NOW - timedelta(hours=3, seconds=1))})
    parameters = backend_parameters({"carbon.zone": "FI"}, config, live)
    assert parameters.carbon_intensity == 75.71
    assert parameters.carbon_intensity_source == SOURCE_SETTINGS
    assert parameters.carbon_intensity_time == "2024-01-01T00:00:00Z"


def test_parameters_live_up_to_max_age() -> None:
    """A value of exactly `max_age` still counts."""
    live = cache({"FI": reading(41.5, NOW - timedelta(hours=3))})
    parameters = backend_parameters({"carbon.zone": "FI"}, Footprint(), live)
    assert parameters.carbon_intensity_source == "wattnet"


def test_parameters_live_missing() -> None:
    """A zone without a live value has the static one, without a time."""
    config = settings(intensities={"CZ": 480.57})
    live = cache({"FI": reading(41.5)})
    parameters = backend_parameters({"carbon.zone": "CZ"}, config, live)
    assert parameters.carbon_intensity == 480.57
    assert parameters.carbon_intensity_source == SOURCE_SETTINGS
    assert parameters.carbon_intensity_time is None


def test_parameters_unrated() -> None:
    """Neither a live nor a static value: no carbon intensity, no source."""
    live = cache({})
    parameters = backend_parameters({"carbon.zone": "CZ"}, Footprint(), live)
    assert parameters.carbon_intensity is None
    assert parameters.carbon_intensity_source is None
    assert parameters.carbon_intensity_time is None


def test_estimate_records_source_and_time() -> None:
    """The estimate holds the value, its source and its time."""
    live = cache({"FI": reading(41.5)})
    parameters = backend_parameters({"carbon.zone": "FI"}, Footprint(), live)
    result = estimate(3600.0, 0.0, parameters)
    assert result["parameters"]["carbon_intensity"] == 41.5
    assert result["parameters"]["carbon_intensity_source"] == "wattnet"
    assert result["parameters"]["carbon_intensity_time"] == "2026-12-15T11:15:00Z"
    assert result["g_co2e"] == pytest.approx(12 * 1.56 / 1000 * 41.5)


def test_record_holds_source() -> None:
    """Records hold the source and time with the estimate."""
    live = cache({"FI": reading(41.5)})
    document: dict[str, Any] = {
        "user_id": "alice@example.org",
        "task": {"id": "TASK01", "resources": {"cpu_cores": 1}},
    }
    logs = [tes.TaskLog(start_time=NOW - timedelta(hours=1), end_time=NOW)]
    record = usage_record(
        document=document,
        logs=logs,
        backend="https://tes.example.org",
        state="COMPLETE",
        now=NOW,
        footprint=backend_parameters({"carbon.zone": "FI"}, Footprint(), live),
    )
    assert record["footprint"]["parameters"]["carbon_intensity_source"] == "wattnet"


def test_live_intensities_off() -> None:
    """Without live values (the default), there is no cache."""
    assert live_intensities(Footprint()) is None


def test_live_intensities_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    """One cache per process and settings, from the plugins' providers.

    It is started on each use (again after a fork); new settings replace
    it, and the old one is closed.
    """
    provider = FakeProvider({"FI": reading(41.5)})
    monkeypatch.setitem(shared.PROVIDERS, "wattnet", lambda config: provider)
    started: list[LiveIntensities] = []

    def start(self: LiveIntensities) -> None:
        started.append(self)

    monkeypatch.setattr(LiveIntensities, "start", start)
    config = settings(live=LIVE)
    first = live_intensities(config)
    assert isinstance(first, LiveIntensities)
    assert first.zones == ("FI", "CZ")
    assert first.max_age == 10800.0
    assert live_intensities(settings(live=LIVE)) is first
    assert started == [first, first]
    second = live_intensities(settings(live={"zones": ["FI"]}))
    assert second is not first
    assert first._closed is True
    assert second is not None
    close_live_intensities()
    assert second._closed is True
    assert footprint_module._LIVE is None


def test_live_intensities_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings without live values stop the cache of earlier settings.

    So that no requests go out once `live` is unset.
    """
    provider = FakeProvider({})
    monkeypatch.setitem(shared.PROVIDERS, "wattnet", lambda config: provider)
    monkeypatch.setattr(LiveIntensities, "start", lambda self: None)
    live = live_intensities(settings(live=LIVE))
    assert live is not None
    assert live_intensities(Footprint()) is None
    assert live._closed is True
    assert footprint_module._LIVE is None


def test_live_intensities_fetch_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    """The started cache gets values from the provider, in the background."""
    provider = FakeProvider({"FI": reading(41.5, datetime.now(UTC))})
    monkeypatch.setitem(shared.PROVIDERS, "wattnet", lambda config: provider)
    monkeypatch.setattr(shared, "START_DELAY", (0.0, 0.0))
    live = live_intensities(settings(live=LIVE))
    assert live is not None
    assert provider.fetched.wait(timeout=10)
    # stored right after the fetch returns; a generous deadline for slow CI
    deadline = time.monotonic() + 10
    found = live.get("FI")
    while found is None and time.monotonic() < deadline:
        threading.Event().wait(0.01)
        found = live.get("FI")
    assert found is not None
    assert found.intensity == 41.5
