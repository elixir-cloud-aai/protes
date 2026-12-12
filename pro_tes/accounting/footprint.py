"""Estimates of the energy and the emissions of finished tasks.

From the records of the resources that tasks used (cf.
:py:mod:`pro_tes.accounting.record`): the CPU cores and the RAM that a task
requested, times its run time. TES instances don't report what tasks
consumed, so these are **allocation-based estimates**: the requested cores
count as fully used, and the requested RAM as drawing power all the time.

The method (`CFP = E x PUE x C`):

- **Energy** (kWh), as in Green Algorithms (Lannelongue, Grealey and Inouye
  2021, https://doi.org/10.1002/advs.202100707): the run time times the
  power of the cores (`cpu_cores x power_per_core`) and of the memory
  (`ram_gb x power_per_gb`), times the power usage effectiveness of the
  data centre (`pue`).
- **Emissions** (g CO2e), as in Green Algorithms and the carbon footprint
  model of CSC (Tiainen, Lehtonen, Kylander and Helin, "How to Calculate
  the Carbon Footprint of a Digital Preservation Service", iPRES 2025,
  https://doi.org/10.5281/zenodo.19562029): the energy times the carbon
  intensity of the electricity grid (g CO2e per kWh). Embodied emissions of
  the hardware are not estimated.

The values of a TES instance are its labels in `custom.tes.backends` (cf.
:py:data:`LABELS`), the same that the carbon routing plugins of FOCA
read (`tes.routing.carbon` of foca-plugins), so that routing and
footprints agree: the carbon intensity (`carbon.intensity`), or else its
grid zone (`carbon.zone`), a key of `custom.accounting.footprint.intensities`;
its PUE (`energy.pue`) and power draw (`energy.power_per_core`,
`energy.power_per_gb`), or else the defaults of
`custom.accounting.footprint`. Without a carbon intensity, the energy is
estimated, the emissions are not.
"""

from collections.abc import Mapping
import math
import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

METHOD = (
    "allocation-based estimate: requested CPU cores and RAM times run time,"
    " full use assumed; energy and operational emissions (E x PUE x C) as in"
    " Green Algorithms (doi:10.1002/advs.202100707) and the carbon footprint"
    " model of CSC (doi:10.5281/zenodo.19562029); no embodied emissions"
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
"""Pattern of grid zones (after upper-casing), e.g., `FI` or `SE-SE3`."""

# Watt-seconds (joules) per kilowatt-hour
JOULES_PER_KWH = 3.6e6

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

    Attributes:
        enabled: Whether the records of finished tasks get estimates.
        intensities: Carbon intensity of each grid zone, in g CO2e/kWh.
        pue: Default power usage effectiveness.
        power_per_core: Default power draw per CPU core, in W.
        power_per_gb: Default power draw per GB of memory, in W/GB.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    intensities: dict[Zone, Annotated[float, Field(ge=0, le=MAX_INTENSITY)]] = {}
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
        pue: Power usage effectiveness of the data centre.
        power_per_core: Power draw per CPU core, in W.
        power_per_gb: Power draw per GB of memory, in W/GB.

    Attributes:
        zone: Grid zone, if set.
        carbon_intensity: Carbon intensity of the grid, if known.
        pue: Power usage effectiveness of the data centre.
        power_per_core: Power draw per CPU core, in W.
        power_per_gb: Power draw per GB of memory, in W/GB.
    """

    model_config = ConfigDict(extra="forbid")

    zone: str | None = None
    carbon_intensity: float | None = None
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
    """Read the grid zone label.

    Args:
        labels: Labels of a TES instance.

    Returns:
        The zone, stripped and upper-cased; `None` if the label is not set.

    Raises:
        InvalidLabel: The zone is no valid zone (cf. :py:data:`ZONE_PATTERN`).
    """
    text = labels.get(LABEL_ZONE)
    if text is None:
        return None
    zone = text.strip().upper() if isinstance(text, str) else ""
    if not ZONE_PATTERN.match(zone):
        raise InvalidLabel(f"label {LABEL_ZONE!r} is no valid zone")
    return zone


def backend_parameters(
    labels: Mapping[str, str], config: Footprint
) -> FootprintParameters:
    """Get the values of a TES instance: its labels, else the defaults.

    Args:
        labels: Labels of the TES instance (`labels` of its entry).
        config: Settings of the estimates (`custom.accounting.footprint`).

    Returns:
        The values; the carbon intensity is that of the label
        `carbon.intensity`, or else of the zone of `carbon.zone` in
        `intensities`, or else unknown (`None`).

    Raises:
        InvalidLabel: A label has an invalid value.
    """
    zone = _zone(labels)
    intensity = _label(labels, LABEL_INTENSITY, 0, MAX_INTENSITY, strict=False)
    if intensity is None and zone is not None:
        intensity = config.intensities.get(zone)
    pue = _label(labels, LABEL_PUE, 1, MAX_PUE, strict=False)
    per_core = _label(labels, LABEL_POWER_PER_CORE, 0, MAX_POWER_PER_CORE, strict=True)
    per_gb = _label(labels, LABEL_POWER_PER_GB, 0, MAX_POWER_PER_GB, strict=False)
    return FootprintParameters(
        zone=zone,
        carbon_intensity=intensity,
        pue=config.pue if pue is None else pue,
        power_per_core=config.power_per_core if per_core is None else per_core,
        power_per_gb=config.power_per_gb if per_gb is None else per_gb,
    )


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
