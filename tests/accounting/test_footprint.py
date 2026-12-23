"""Tests of the estimates of the energy and the emissions of tasks (#593).

Allocation-based estimates (requested cores and memory times run time) with
the model of Green Algorithms (`E x PUE x C`); the values of each TES
instance come from the labels that the carbon routing plugins of FOCA read
too (`carbon.zone`, `carbon.intensity`, `energy.pue`,
`energy.power_per_core`, `energy.power_per_gb`).
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import mongomock
from pydantic import ValidationError
from pymongo import MongoClient
import pytest
import tes

from pro_tes.accounting import (
    Footprint,
    FootprintParameters,
    InvalidLabel,
    backend_parameters,
    check_labels,
    record_usage,
    usage_record,
)
from pro_tes.accounting.footprint import METHOD, estimate
from pro_tes.config_models import CustomConfig

START = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)
DOCUMENT: dict[str, Any] = {
    "user_id": "alice@example.org",
    "task": {"id": "TASK01", "resources": {"cpu_cores": 2, "ram_gb": 4.0}},
}
# 2 cores x 12 W + 4 GB x 0.3725 W/GB = 25.49 W, for 1 hour, PUE 1.56
ENERGY_KWH = 25.49 * 1.56 / 1000
DEFAULTS = FootprintParameters(pue=1.56, power_per_core=12.0, power_per_gb=0.3725)


def with_intensity(intensity: float) -> FootprintParameters:
    """Get the default values with a carbon intensity.

    Args:
        intensity: Carbon intensity, in gCO2e/kWh.

    Returns:
        The values.
    """
    return DEFAULTS.model_copy(update={"carbon_intensity": intensity})


def test_config_defaults() -> None:
    """Off by default, with Green Algorithms' values and no intensities.

    The same defaults as the carbon routing plugins of FOCA.
    """
    config = Footprint()
    assert config.enabled is False
    assert config.intensities == {}
    assert config.pue == 1.56
    assert config.power_per_core == 12.0
    assert config.power_per_gb == 0.3725
    with pytest.raises(ValidationError, match="extra"):
        Footprint(defaults={})  # type: ignore[call-arg]


def test_config_zones_normalized() -> None:
    """Zones are stripped and upper-cased."""
    config = Footprint(intensities={" fi ": 75.71, "se-se3": 22.6})
    assert config.intensities == {"FI": 75.71, "SE-SE3": 22.6}


@pytest.mark.parametrize(
    "intensities",
    [
        {"FI": 1.0, "fi": 2.0},
        {"F I": 1.0},
        {"": 1.0},
        {"FI": -1.0},
        {"FI": 5000.1},
        ["FI"],
    ],
    ids=["twice", "space", "empty", "negative", "too high", "no mapping"],
)
def test_config_intensities_invalid(intensities: Any) -> None:
    """Invalid zones and intensities are refused."""
    with pytest.raises(ValidationError):
        Footprint(intensities=intensities)


@pytest.mark.parametrize(
    "settings",
    [{"pue": 0.9}, {"pue": 10.1}, {"power_per_core": 0}, {"power_per_gb": -1}],
)
def test_config_values_invalid(settings: dict[str, float]) -> None:
    """Values out of the ranges of the carbon routing plugins are refused."""
    with pytest.raises(ValidationError):
        Footprint(**settings)  # type: ignore[arg-type]


def test_parameters_defaults() -> None:
    """Without labels: the defaults, no zone and no carbon intensity."""
    parameters = backend_parameters({}, Footprint())
    assert parameters == DEFAULTS


def test_parameters_from_labels() -> None:
    """Labels take precedence over the defaults."""
    labels = {
        "carbon.intensity": "40",
        "energy.pue": "1.2",
        "energy.power_per_core": "8",
        "energy.power_per_gb": "0.5",
        "tes.version": "1.1",
    }
    parameters = backend_parameters(labels, Footprint())
    assert parameters == FootprintParameters(
        zone=None,
        carbon_intensity=40.0,
        carbon_intensity_source="label",
        pue=1.2,
        power_per_core=8.0,
        power_per_gb=0.5,
    )


def test_parameters_zone() -> None:
    """The intensity of the zone, compared without regard to case."""
    config = Footprint(intensities={"FI": 75.71})
    parameters = backend_parameters({"carbon.zone": " fi"}, config)
    assert parameters.zone == "FI"
    assert parameters.carbon_intensity == 75.71
    assert parameters.carbon_intensity_source == "settings"
    assert parameters.carbon_intensity_time is None


def test_parameters_zone_unknown() -> None:
    """A zone without an intensity leaves the carbon intensity unknown."""
    parameters = backend_parameters({"carbon.zone": "XX"}, Footprint())
    assert parameters.zone == "XX"
    assert parameters.carbon_intensity is None


def test_parameters_intensity_over_zone() -> None:
    """`carbon.intensity` takes precedence over the zone."""
    config = Footprint(intensities={"FI": 75.71})
    labels = {"carbon.zone": "FI", "carbon.intensity": "0"}
    assert backend_parameters(labels, config).carbon_intensity == 0.0


@pytest.mark.parametrize(
    ("labels", "message"),
    [
        ({"carbon.intensity": "low"}, "'carbon.intensity' is not a number"),
        ({"carbon.intensity": "nan"}, "'carbon.intensity' is out of range"),
        ({"carbon.intensity": "5001"}, "'carbon.intensity' is out of range"),
        ({"energy.pue": "0.99"}, "'energy.pue' is out of range"),
        ({"energy.power_per_core": "0"}, "'energy.power_per_core' is out of range"),
        ({"energy.power_per_gb": "101"}, "'energy.power_per_gb' is out of range"),
        ({"carbon.zone": "eu north"}, None),
        ({"carbon.zone": 1}, None),
        ({"energy.pue": None}, None),
    ],
    ids=[
        "no number",
        "nan",
        "intensity",
        "pue",
        "power per core",
        "power per gb",
        "zone not listed",
        "zone no string",
        "unset",
    ],
)
def test_check_labels(labels: dict[str, Any], message: str | None) -> None:
    """Invalid labels are refused, as by the carbon routing plugins."""
    if message is None:
        check_labels(labels)
        return
    with pytest.raises(InvalidLabel, match=message):
        check_labels(labels)


def test_config_labels_checked() -> None:
    """Invalid labels of configured TES instances stop the start.

    Only with estimates on: carbon routing plugins check them on their own.
    """
    entry = {"type": "ga4gh-tes", "url": "https://tes.example.org", "auth": "none"}
    tes_config = {"backends": [{**entry, "labels": {"energy.pue": "0.5"}}]}
    CustomConfig.model_validate({"tes": tes_config})
    accounting = {"enabled": True, "footprint": {"enabled": True}}
    with pytest.raises(ValidationError, match=r"tes\.example\.org.*energy\.pue"):
        CustomConfig.model_validate({"tes": tes_config, "accounting": accounting})
    tes_config["backends"][0]["labels"] = {"energy.pue": "1.2"}
    CustomConfig.model_validate({"tes": tes_config, "accounting": accounting})


def test_estimate() -> None:
    """Energy and emissions, with the method and the values used."""
    parameters = with_intensity(100.0)
    result = estimate(7200.0, 14400.0, parameters)
    assert result["estimate"] == "allocation-based"
    assert result["method"] == METHOD
    assert "allocation-based" in result["method"]
    assert "Green Algorithms (doi:10.1002/advs.202100707)" in result["method"]
    # the only model that it names
    assert result["method"].count("doi:") == 1
    assert result["parameters"] == parameters.model_dump()
    assert result["energy_kwh"] == pytest.approx(ENERGY_KWH)
    assert result["g_co2e"] == pytest.approx(ENERGY_KWH * 100)


def test_estimate_without_intensity() -> None:
    """Without a carbon intensity, only the energy is estimated."""
    result = estimate(7200.0, 14400.0, DEFAULTS)
    assert result["energy_kwh"] == pytest.approx(ENERGY_KWH)
    assert result["g_co2e"] is None


def test_estimate_not_finite() -> None:
    """Values that would not be finite are left out (`None`)."""
    parameters = with_intensity(5000.0)
    result = estimate(1.7e308, 0.0, parameters)
    assert result["energy_kwh"] is None
    assert result["g_co2e"] is None


def test_record_with_footprint() -> None:
    """Records hold the estimate, and its energy and emissions for totals."""
    parameters = with_intensity(100.0)
    record = usage_record(
        document=DOCUMENT,
        logs=[tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))],
        backend="https://tes.example.org",
        state="COMPLETE",
        now=NOW,
        footprint=parameters,
    )
    assert record["footprint"] == estimate(7200.0, 14400.0, parameters)
    assert record["energy_kwh"] == pytest.approx(ENERGY_KWH)
    assert record["g_co2e"] == pytest.approx(ENERGY_KWH * 100)


@pytest.mark.parametrize(
    ("resources", "logs"),
    [
        ({"cpu_cores": 2, "ram_gb": 4.0}, []),
        ({"ram_gb": 4.0}, [tes.TaskLog(start_time=START, end_time=START)]),
        ({"cpu_cores": -1}, [tes.TaskLog(start_time=START, end_time=START)]),
        (
            {"cpu_cores": 1, "ram_gb": "4"},
            [tes.TaskLog(start_time=START, end_time=START)],
        ),
    ],
    ids=["untimed", "no cores", "invalid cores", "invalid ram"],
)
def test_record_without_footprint(resources: dict[str, Any], logs: list[Any]) -> None:
    """Tasks of unknown run time, cores or RAM get no estimate, rather than 0."""
    record = usage_record(
        document={**DOCUMENT, "task": {"id": "TASK01", "resources": resources}},
        logs=logs,
        backend="https://tes.example.org",
        state="COMPLETE",
        now=NOW,
        footprint=with_intensity(100.0),
    )
    assert record["footprint"] is None
    assert record["energy_kwh"] is None
    assert record["g_co2e"] is None


def test_record_without_ram() -> None:
    """Tasks that request no RAM get an estimate of their cores only."""
    record = usage_record(
        document={**DOCUMENT, "task": {"id": "TASK01", "resources": {"cpu_cores": 1}}},
        logs=[tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))],
        backend="https://tes.example.org",
        state="COMPLETE",
        now=NOW,
        footprint=DEFAULTS,
    )
    assert record["energy_kwh"] == pytest.approx(12 * 1.56 / 1000)


def test_record_usage_with_footprint() -> None:
    """The stored record holds the estimate."""
    client: MongoClient[dict[str, Any]] = mongomock.MongoClient()
    db = client["taskStore"]
    db["tasks"].insert_one({"worker_id": "worker-1", **DOCUMENT})
    record_usage(
        tasks=db["tasks"],
        usage=db["usage"],
        worker_id="worker-1",
        response=tes.Task(
            state="COMPLETE",
            logs=[tes.TaskLog(start_time=START, end_time=START + timedelta(hours=1))],
        ),
        backend="https://tes.example.org",
        footprint=DEFAULTS,
    )
    stored = db["usage"].find_one({"_id": "TASK01"})
    assert stored is not None
    assert stored["footprint"]["estimate"] == "allocation-based"
    assert stored["energy_kwh"] == pytest.approx(ENERGY_KWH)
    assert stored["g_co2e"] is None
