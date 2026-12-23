"""Estimates of the energy and the emissions of finished tasks.

From the records of the resources that tasks used (cf.
:py:mod:`pro_tes.accounting.record`): the CPU cores and the RAM that a task
requested, times its run time. TES instances don't report what tasks
consumed, so these are **allocation-based estimates**: the requested cores
count as fully used, and the requested RAM as drawing power all the time.

The model (`CFP = E x PUE x C`) is that of Green Algorithms
(https://www.green-algorithms.org/; Lannelongue, Grealey and Inouye 2021,
https://doi.org/10.1002/advs.202100707), applied to allocations, and each
estimate is labelled as such (`estimate: allocation-based`):

- **Energy** (kWh): the run time times the power of the cores
  (`cpu_cores x power_per_core`) and of the memory
  (`ram_gb x power_per_gb`), times the power usage effectiveness of the
  data centre (`pue`).
- **Emissions** (g CO2e): the energy times the carbon intensity of the
  electricity grid (g CO2e per kWh). Embodied emissions of the hardware are
  not estimated.

The values of a TES instance are its labels in `custom.tes.backends` (cf.
:py:data:`LABELS`), the same that the carbon routing plugins of FOCA
read (`tes.routing.carbon` of foca-plugins), with the same order of the
carbon intensity: a live value of its grid zone (`carbon.zone`), if
`custom.accounting.footprint.live` is set and the value is recent (from
Wattnet, through the plugins' module of live values, so that both read the
same source), or else its label `carbon.intensity`, or else the zone's
static value in `custom.accounting.footprint.intensities`; its PUE
(`energy.pue`) and power draw (`energy.power_per_core`,
`energy.power_per_gb`), or else the defaults of
`custom.accounting.footprint`. Without a carbon intensity, the energy is
estimated, the emissions are not. Each estimate records the carbon
intensity with its source and the time that it refers to.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
import math
import re
import threading
from typing import Annotated, Any

# The live values of the carbon routing plugins of foca-plugins (installed
# with the train, cf. `pyproject.toml`): their documented interface for
# other components (e.g., footprints of a gateway), so that routing and
# footprints read the same source with the same settings
from foca_plugins.generic.routing.carbon.live import LiveConfig, LiveIntensities
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

METHOD = (
    "allocation-based estimate: requested CPU cores and RAM times run time,"
    " full use assumed; energy and operational emissions (E x PUE x C) as in"
    " Green Algorithms (doi:10.1002/advs.202100707); no embodied emissions"
)
"""Description of the method, stored with each estimate."""

LABEL_ZONE = "carbon.zone"
"""Label with the grid zone of a TES instance, a key of `intensities`."""

LABEL_INTENSITY = "carbon.intensity"
"""Label with the carbon intensity of a TES instance's grid, in g CO2e/kWh."""

LABEL_PUE = "energy.pue"
"""Label with the power usage effectiveness of a TES instance's data centre."""

LABEL_POWER_PER_CORE = "energy.power_per_core"
"""Label with the power draw per CPU core of a TES instance, in W."""

LABEL_POWER_PER_GB = "energy.power_per_gb"
"""Label with the power draw per GB of memory of a TES instance, in W/GB."""

LABELS = (
    LABEL_ZONE,
    LABEL_INTENSITY,
    LABEL_PUE,
    LABEL_POWER_PER_CORE,
    LABEL_POWER_PER_GB,
)
"""Labels of TES instances that the estimates read."""

# Ranges of the values, as in the carbon routing plugins of FOCA
MAX_INTENSITY = 5000.0
MAX_PUE = 10.0
MAX_POWER_PER_CORE = 1000.0
MAX_POWER_PER_GB = 100.0

ZONE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,31}$")
"""Pattern of the grid zones of `intensities` (after upper-casing), e.g.,
`FI` or `SE-SE3`."""

# Watt-seconds (joules) per kilowatt-hour
JOULES_PER_KWH = 3.6e6

SOURCE_LABEL = "label"
"""Source of carbon intensities from the label `carbon.intensity`, as the
carbon routing plugins name it."""

SOURCE_SETTINGS = "settings"
"""Source of carbon intensities from `intensities` (static values, e.g.,
yearly averages), as the carbon routing plugins name it."""


Zone = Annotated[str, StringConstraints(pattern=ZONE_PATTERN.pattern)]


class InvalidLabel(ValueError):
    """A label of a TES instance has an invalid value."""


class Footprint(BaseModel):
    """Estimates of energy and emissions (`custom.accounting.footprint`).

    The defaults of PUE and power are those of Green Algorithms, as in the
    carbon routing plugins of FOCA: PUE 1.56 (the global average of the
    Uptime Institute's survey of 2024), 12 W per core (an unknown CPU) and
    0.3725 W per GB of memory. There are no default carbon intensities.

    Args:
        enabled: Whether the records of finished tasks get estimates (with
            `custom.accounting.enabled`).
        intensities: Carbon intensity of the electricity of each grid zone
            (e.g., a country code such as `FI`), in g CO2e/kWh, e.g., yearly
            averages; TES instances name their zone in the label
            `carbon.zone`. Zones are compared without regard to case.
        pue: Power usage effectiveness of TES instances without the label
            `energy.pue`.
        power_per_core: Power draw per CPU core, in W, of TES instances
            without the label `energy.power_per_core`.
        power_per_gb: Power draw per GB of memory, in W/GB, of TES instances
            without the label `energy.power_per_gb`.
        intensities_time: Time that the values of `intensities` refer to
            (e.g., the start of the year of yearly averages), recorded with
            the estimates that use them; unknown if `None`.
        live: Live carbon intensities of grid zones (the settings `live` of
            the carbon routing plugins: provider, zones, refresh interval,
            maximum age, provider settings; credentials only from
            environment variables or files); off if `None`.

    Attributes:
        enabled: Whether the records of finished tasks get estimates.
        intensities: Carbon intensity of each grid zone, in g CO2e/kWh.
        pue: Default power usage effectiveness.
        power_per_core: Default power draw per CPU core, in W.
        power_per_gb: Default power draw per GB of memory, in W/GB.
        intensities_time: Time that the values of `intensities` refer to.
        live: Live carbon intensities of grid zones, if any.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    intensities: dict[Zone, Annotated[float, Field(ge=0, le=MAX_INTENSITY)]] = {}
    intensities_time: AwareDatetime | None = None
    live: LiveConfig | None = None
    pue: float = Field(default=1.56, ge=1, le=MAX_PUE)
    power_per_core: float = Field(default=12.0, gt=0, le=MAX_POWER_PER_CORE)
    power_per_gb: float = Field(default=0.3725, ge=0, le=MAX_POWER_PER_GB)

    @field_validator("intensities", mode="before")
    @classmethod
    def normalize_zones(cls, value: object) -> object:
        """Upper-case and strip the zones; refuse zones listed twice.

        Args:
            value: Intensities, before validation.

        Returns:
            The intensities, with normalized zones (values of other types
            are left to the validation of the field).

        Raises:
            ValueError: Two zones are the same apart from case or spaces.
        """
        if not isinstance(value, Mapping):
            return value
        normalized: dict[object, object] = {}
        for zone, intensity in value.items():
            key = zone.strip().upper() if isinstance(zone, str) else zone
            if key in normalized:
                raise ValueError(f"Zone {zone!r} is listed twice")
            normalized[key] = intensity
        return normalized


class FootprintParameters(BaseModel):
    """Values of a TES instance that the estimates of its tasks use.

    Args:
        zone: Grid zone (label `carbon.zone`), upper-cased, if set.
        carbon_intensity: Carbon intensity of the grid, in g CO2e/kWh, if
            known.
        carbon_intensity_source: Source of the carbon intensity: the live
            provider (e.g., `wattnet`), the label `carbon.intensity`
            (`label`) or `intensities` (`settings`); `None` if unknown.
        carbon_intensity_time: Time that the carbon intensity refers to
            (RFC 3339, UTC), if known: of a live value, the start of its
            interval (not when it was fetched); of `intensities`, their
            `intensities_time`.
        pue: Power usage effectiveness of the data centre.
        power_per_core: Power draw per CPU core, in W.
        power_per_gb: Power draw per GB of memory, in W/GB.

    Attributes:
        zone: Grid zone, if set.
        carbon_intensity: Carbon intensity of the grid, if known.
        carbon_intensity_source: Source of the carbon intensity, if known.
        carbon_intensity_time: Time that the carbon intensity refers to.
        pue: Power usage effectiveness of the data centre.
        power_per_core: Power draw per CPU core, in W.
        power_per_gb: Power draw per GB of memory, in W/GB.
    """

    model_config = ConfigDict(extra="forbid")

    zone: str | None = None
    carbon_intensity: float | None = None
    carbon_intensity_source: str | None = None
    carbon_intensity_time: str | None = None
    pue: float
    power_per_core: float
    power_per_gb: float


def _label(
    labels: Mapping[str, str], name: str, low: float, high: float, *, strict: bool
) -> float | None:
    """Read a numeric label.

    Args:
        labels: Labels of a TES instance.
        name: Name of the label.
        low: Lowest valid value.
        high: Highest valid value.
        strict: Whether `low` itself is invalid.

    Returns:
        The value; `None` if the label is not set.

    Raises:
        InvalidLabel: The value is no finite number in range.
    """
    text = labels.get(name)
    if text is None:
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise InvalidLabel(f"label {name!r} is not a number") from None
    if (
        not math.isfinite(value)
        or value > high
        or value < low
        or (strict and value == low)
    ):
        raise InvalidLabel(f"label {name!r} is out of range")
    return value


def _zone(labels: Mapping[str, str]) -> str | None:
    """Read the grid zone label, as the carbon routing plugins do.

    Args:
        labels: Labels of a TES instance.

    Returns:
        The zone, stripped and upper-cased; `None` if the label is not set
        or no string. Zones that `intensities` doesn't list have no known
        carbon intensity; they are not invalid.
    """
    text = labels.get(LABEL_ZONE)
    return text.strip().upper() if isinstance(text, str) else None


def _time(time: datetime | None) -> str | None:
    """Format the time of a carbon intensity.

    Args:
        time: The time, with a time zone, if known.

    Returns:
        The time in UTC (RFC 3339, `Z`; with fractions of seconds if it has
        any), or `None`.
    """
    if time is None:
        return None
    return time.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _intensity(
    labels: Mapping[str, str],
    zone: str | None,
    config: Footprint,
    live: LiveIntensities | None,
) -> tuple[float | None, str | None, str | None]:
    """Get the carbon intensity of a TES instance, as the routing plugins do.

    Args:
        labels: Labels of the TES instance.
        zone: Its grid zone, normalized, if set.
        config: Settings of the estimates.
        live: Live carbon intensities of the process, if any.

    Returns:
        The carbon intensity, its source and its time (cf.
        :py:class:`FootprintParameters`): a live value of the zone of at
        most `live.max_age`, or else the label `carbon.intensity`, or else
        the zone's value in `intensities`; all `None` without any.

    Raises:
        InvalidLabel: The label `carbon.intensity` has an invalid value
            (also with a live value, as for configured TES instances).
    """
    label = _label(labels, LABEL_INTENSITY, 0, MAX_INTENSITY, strict=False)
    reading = None if live is None or zone is None else live.get(zone)
    if reading is not None:
        return reading.intensity, reading.source, _time(reading.time)
    if label is not None:
        return label, SOURCE_LABEL, None
    static = None if zone is None else config.intensities.get(zone)
    if static is not None:
        return static, SOURCE_SETTINGS, _time(config.intensities_time)
    return None, None, None


def backend_parameters(
    labels: Mapping[str, str],
    config: Footprint,
    live: LiveIntensities | None = None,
) -> FootprintParameters:
    """Get the values of a TES instance: its labels, else the defaults.

    Args:
        labels: Labels of the TES instance (`labels` of its entry).
        config: Settings of the estimates (`custom.accounting.footprint`).
        live: Live carbon intensities of the process (cf.
            :py:func:`live_intensities`), if any; read from memory only.

    Returns:
        The values; the carbon intensity is a recent live value of the zone
        of `carbon.zone`, or else that of the label `carbon.intensity`, or
        else of the zone in `intensities`, or else unknown (`None`), with
        its source and time.

    Raises:
        InvalidLabel: A label has an invalid value.
    """
    zone = _zone(labels)
    intensity, source, time = _intensity(labels, zone, config, live)
    pue = _label(labels, LABEL_PUE, 1, MAX_PUE, strict=False)
    per_core = _label(labels, LABEL_POWER_PER_CORE, 0, MAX_POWER_PER_CORE, strict=True)
    per_gb = _label(labels, LABEL_POWER_PER_GB, 0, MAX_POWER_PER_GB, strict=False)
    return FootprintParameters(
        zone=zone,
        carbon_intensity=intensity,
        carbon_intensity_source=source,
        carbon_intensity_time=time,
        pue=config.pue if pue is None else pue,
        power_per_core=config.power_per_core if per_core is None else per_core,
        power_per_gb=config.power_per_gb if per_gb is None else per_gb,
    )


_LIVE: tuple[str, LiveIntensities] | None = None
"""Live carbon intensities of this process, with their settings (as JSON)."""

_LIVE_LOCK = threading.Lock()


def live_intensities(config: Footprint) -> LiveIntensities | None:
    """Get the live carbon intensities of this process, started.

    One cache per process (a daemon thread refreshes it; after a fork, the
    next call starts it in the child), created on first use from the
    settings, and created anew if they change (the old one is closed). Its
    values are read from memory: estimates never wait on the network.

    Args:
        config: Settings of the estimates (`custom.accounting.footprint`).

    Returns:
        The cache; `None` if live values are off (`live` not set), after
        stopping the cache of earlier settings, if any.
    """
    global _LIVE  # noqa: PLW0603 (one cache per process)
    if config.live is None:
        close_live_intensities()
        return None
    key = config.live.model_dump_json()
    with _LIVE_LOCK:
        if _LIVE is None or _LIVE[0] != key:
            if _LIVE is not None:
                _LIVE[1].close()
            _LIVE = (key, LiveIntensities.from_config(config.live))
        live = _LIVE[1]
    live.start()  # nothing if it runs
    return live


def close_live_intensities() -> None:
    """Stop the live carbon intensities of this process, if any."""
    global _LIVE  # noqa: PLW0603 (one cache per process)
    with _LIVE_LOCK:
        if _LIVE is not None:
            _LIVE[1].close()
        _LIVE = None


def check_labels(labels: Mapping[str, str]) -> None:
    """Check the labels of a TES instance that the estimates read.

    Args:
        labels: Labels of the TES instance.

    Raises:
        InvalidLabel: A label has an invalid value.
    """
    backend_parameters(labels, Footprint())


def _finite(value: float | None) -> float | None:
    """Get a value if it is finite.

    Args:
        value: The value, if any.

    Returns:
        The value; `None` if it is `None` or not finite.
    """
    return value if value is not None and math.isfinite(value) else None


def estimate(
    cpu_core_seconds: float, ram_gb_seconds: float, parameters: FootprintParameters
) -> dict[str, Any]:
    """Estimate the energy and the emissions of a task.

    Args:
        cpu_core_seconds: Requested CPU cores times run time.
        ram_gb_seconds: Requested RAM (GB) times run time.
        parameters: Values of the TES instance that ran the task.

    Returns:
        The estimate: its kind (`estimate`, always `allocation-based`), the
        method (`method`), the values used (`parameters`), the energy
        (`energy_kwh`) and the emissions (`g_co2e`); the emissions are
        `None` without a carbon intensity, and values that would not be
        finite are `None` too.
    """
    energy = (
        (
            cpu_core_seconds * parameters.power_per_core
            + ram_gb_seconds * parameters.power_per_gb
        )
        * parameters.pue
        / JOULES_PER_KWH
    )
    intensity = parameters.carbon_intensity
    emissions = None if intensity is None else energy * intensity
    return {
        "estimate": "allocation-based",
        "method": METHOD,
        "parameters": parameters.model_dump(),
        "energy_kwh": _finite(energy),
        "g_co2e": _finite(emissions),
    }
