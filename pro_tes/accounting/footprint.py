"""Estimates of the energy and the emissions of finished tasks.

From the records of the resources that tasks used (cf.
:py:mod:`pro_tes.accounting.record`): the CPU cores and the RAM that a task
requested, times its run time. TES instances don't report what tasks
consumed, so these are **allocation-based estimates**: the requested cores
count as fully used, and the requested RAM as drawing power all the time.

The method:

- **Energy** (kWh), as in Green Algorithms (Lannelongue, Grealey and Inouye
  2021, https://doi.org/10.1002/advs.202100707): the run time times the
  power of the cores (`cpu_cores x core_watts`) and of the memory
  (`ram_gb x memory_watts_per_gb`), times the power usage effectiveness
  of the data centre (`pue`).
- **Emissions** (g CO2e), as in the carbon footprint model of CSC
  (Tiainen, Lehtonen, Kylander and Helin, "How to Calculate the Carbon
  Footprint of a Digital Preservation Service", iPRES 2025,
  https://doi.org/10.5281/zenodo.19562029; `CFP = Q + E x PUE x C`): the
  energy times the carbon intensity of the electricity
  (`carbon_intensity`, g CO2e per kWh; operational emissions), plus the
  share of the embodied emissions of the hardware (manufacturing,
  logistics, disposal) that the task's core-hours take
  (`embodied_per_core_hour`, g CO2e per core-hour; embodied emissions).

The parameters are those of the TES instance that ran the task: its labels
`footprint.<parameter>` in `custom.tes.backends` (cf. :py:data:`LABELS`),
which routing plugins can read too, or else the defaults of
`custom.accounting.footprint`. Without a carbon intensity, the energy is
estimated, the emissions are not.
"""

from collections.abc import Mapping
import math
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

METHOD = (
    "allocation-based estimate: requested CPU cores and RAM times run time;"
    " energy as in Green Algorithms (doi:10.1002/advs.202100707), emissions"
    " as in the carbon footprint model of CSC (doi:10.5281/zenodo.19562029)"
)
"""Description of the method, stored with each estimate."""

LABEL_PREFIX = "footprint."
"""Prefix of the labels of TES instances that set their parameters."""

# Seconds per hour, and watt-seconds (joules) per kilowatt-hour
SECONDS_PER_HOUR = 3600.0
JOULES_PER_KWH = 3.6e6

# Non-negative, finite numbers; PUEs are at least 1
NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Pue = Annotated[float, Field(ge=1, allow_inf_nan=False)]


class FootprintParameters(BaseModel):
    """Parameters of the estimates of a TES instance.

    The defaults are the generic ones of Green Algorithms (data version
    3.1): the mean thermal design power per core of its list of CPUs
    (200.7 W for 26.9 cores), its power of memory, and its default PUE for
    unknown data centres (from the Uptime Institute's survey of 2024);
    there is no default carbon intensity, nor embodied emissions.

    Args:
        pue: Power usage effectiveness of the data centre (at least 1).
        core_watts: Power draw of a CPU core, in W.
        memory_watts_per_gb: Power draw of memory, in W per GB.
        carbon_intensity: Emissions of the electricity, in g CO2e per kWh;
            no emissions are estimated without it.
        embodied_per_core_hour: Embodied emissions of the hardware per
            core-hour, in g CO2e (e.g., those of a server over its
            lifespan, divided by its cores and the hours of its lifespan).

    Attributes:
        pue: Power usage effectiveness of the data centre.
        core_watts: Power draw of a CPU core, in W.
        memory_watts_per_gb: Power draw of memory, in W per GB.
        carbon_intensity: Emissions of the electricity, in g CO2e per kWh,
            if known.
        embodied_per_core_hour: Embodied emissions per core-hour, in g CO2e.
    """

    model_config = ConfigDict(extra="forbid")

    pue: Pue = 1.56
    core_watts: NonNegative = 7.46
    memory_watts_per_gb: NonNegative = 0.3725
    carbon_intensity: NonNegative | None = None
    embodied_per_core_hour: NonNegative = 0.0


LABELS = tuple(f"{LABEL_PREFIX}{name}" for name in FootprintParameters.model_fields)
"""Labels of TES instances that set their parameters (`footprint.pue` etc.)."""


class Footprint(BaseModel):
    """Estimates of energy and emissions (`custom.accounting.footprint`).

    Args:
        enabled: Whether the records of finished tasks get estimates (with
            `custom.accounting.enabled`).
        defaults: Parameters of the TES instances without labels
            `footprint.<parameter>` of their own, per parameter.

    Attributes:
        enabled: Whether the records of finished tasks get estimates.
        defaults: Default parameters.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    defaults: FootprintParameters = FootprintParameters()


def label_parameters(labels: Mapping[str, str]) -> dict[str, float]:
    """Get the parameters that the labels of a TES instance set.

    Args:
        labels: Labels of the TES instance (`labels` of its entry).

    Returns:
        The parameters, by name, as numbers; labels without the prefix
        `footprint.` are ignored.

    Raises:
        ValueError: A label with the prefix names no parameter, or its value
            is no valid number for it.
    """
    values: dict[str, Any] = {}
    for key, value in labels.items():
        if not key.startswith(LABEL_PREFIX):
            continue
        if key not in LABELS:
            raise ValueError(
                f"Unknown label {key!r}: labels {LABEL_PREFIX}* are"
                f" {', '.join(LABELS)}"
            )
        values[key.removeprefix(LABEL_PREFIX)] = value
    try:
        parsed = FootprintParameters.model_validate(values)
    except ValidationError as exc:
        problems = "; ".join(
            f"{LABEL_PREFIX}{error['loc'][0]}: {error['msg']}" for error in exc.errors()
        )
        raise ValueError(f"Invalid labels: {problems}") from None
    return {name: getattr(parsed, name) for name in values}


def backend_parameters(
    labels: Mapping[str, str], defaults: FootprintParameters
) -> FootprintParameters:
    """Get the parameters of a TES instance: its labels, else the defaults.

    Args:
        labels: Labels of the TES instance.
        defaults: Default parameters (`custom.accounting.footprint.defaults`).

    Returns:
        The parameters.

    Raises:
        ValueError: The labels are invalid (cf. :py:func:`label_parameters`).
    """
    return defaults.model_copy(update=label_parameters(labels))


def estimate(
    cpu_core_seconds: float, ram_gb_seconds: float, parameters: FootprintParameters
) -> dict[str, Any]:
    """Estimate the energy and the emissions of a task.

    Args:
        cpu_core_seconds: Requested CPU cores times run time.
        ram_gb_seconds: Requested RAM (GB) times run time.
        parameters: Parameters of the TES instance that ran the task.

    Returns:
        The estimate: the method (`method`), the parameters (`parameters`),
        the energy (`energy_kwh`), and the operational, embodied and total
        emissions (`operational_g_co2e`, `embodied_g_co2e`, `g_co2e`); the
        operational and total emissions are `None` without a carbon
        intensity. Values that would not be finite are `None` too.
    """
    energy = (
        (
            cpu_core_seconds * parameters.core_watts
            + ram_gb_seconds * parameters.memory_watts_per_gb
        )
        * parameters.pue
        / JOULES_PER_KWH
    )
    embodied = cpu_core_seconds / SECONDS_PER_HOUR * parameters.embodied_per_core_hour
    intensity = parameters.carbon_intensity
    operational = None if intensity is None else energy * intensity
    total = None if operational is None else operational + embodied

    def finite(value: float | None) -> float | None:
        """Get a value if it is finite.

        Args:
            value: The value, if any.

        Returns:
            The value; `None` if it is `None` or not finite.
        """
        return value if value is not None and math.isfinite(value) else None

    return {
        "method": METHOD,
        "parameters": parameters.model_dump(),
        "energy_kwh": finite(energy),
        "operational_g_co2e": finite(operational),
        "embodied_g_co2e": finite(embodied),
        "g_co2e": finite(total),
    }
