"""The owned simulator contract: round trips, wire names, null preservation."""

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from biosim_server.simulators.models import (
    Dependency,
    IdentifierRef,
    OntologyTerm,
    OntologyTermList,
    SimulatorFunding,
    SimulatorList,
    SimulatorSpec,
    SimulatorUrl,
    SimulatorVersionList,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _round_trips_to_identical_wire_names(model_class: type[BaseModel], payload: Any) -> None:
    """Validate, serialize back by alias, and require the fixture byte-for-byte (nulls included)."""
    model = model_class.model_validate(payload)
    assert model.model_dump(by_alias=True, exclude_unset=True) == payload


def test_every_list_fixture_entry_round_trips_to_identical_wire_names() -> None:
    for entry in _load("simulators_latest.json"):
        _round_trips_to_identical_wire_names(SimulatorSpec, entry)


def test_detail_fixture_round_trips_to_identical_wire_names() -> None:
    _round_trips_to_identical_wire_names(SimulatorSpec, _load("simulator_detail.json"))


def test_ontology_fixtures_round_trip_to_identical_wire_names() -> None:
    for namespace, terms in _load("ontology_terms.json").items():
        assert len(terms) == 5
        for term in terms:
            _round_trips_to_identical_wire_names(OntologyTerm, term)
        envelope = OntologyTermList(namespace=namespace, terms=[OntologyTerm.model_validate(t) for t in terms])
        assert envelope.model_dump(by_alias=True, exclude_unset=True) == {"namespace": namespace, "terms": terms}


def test_list_envelope_round_trips() -> None:
    raw = _load("simulators_latest.json")
    envelope = SimulatorList(simulators=[SimulatorSpec.model_validate(entry) for entry in raw])
    assert envelope.model_dump(by_alias=True, exclude_unset=True) == {"simulators": raw}


def test_version_envelope_uses_the_camel_case_wire_name() -> None:
    envelope = SimulatorVersionList(simulator_id="copasi", versions=[])
    assert envelope.model_dump(by_alias=True) == {"simulatorId": "copasi", "versions": []}


def test_unknown_upstream_fields_are_dropped() -> None:
    spec = SimulatorSpec.model_validate({"id": "copasi", "name": "COPASI", "version": "1", "tasks": [], "owner": "x"})
    dumped = spec.model_dump(by_alias=True)
    assert "tasks" not in dumped and "owner" not in dumped


def test_algorithm_parameters_null_is_served_as_null_never_an_empty_list() -> None:
    """``parameters == null`` drives the "Parameters curated" star; a default [] would raise ratings."""
    algorithms = _load("simulators_latest.json")[0]["algorithms"]
    null_entry = next(algorithm for algorithm in algorithms if algorithm["parameters"] is None)
    spec = SimulatorSpec.model_validate({**_load("simulators_latest.json")[0], "algorithms": [null_entry]})
    algorithm = spec.algorithms[0] if spec.algorithms else None
    assert algorithm is not None and algorithm.parameters is None
    assert spec.model_dump(by_alias=True)["algorithms"][0]["parameters"] is None


def test_algorithm_parameters_empty_list_is_served_as_an_empty_list() -> None:
    algorithms = _load("simulators_latest.json")[0]["algorithms"]
    empty_entry = next(algorithm for algorithm in algorithms if algorithm["parameters"] == [])
    spec = SimulatorSpec.model_validate({**_load("simulators_latest.json")[0], "algorithms": [empty_entry]})
    assert spec.algorithms is not None and spec.algorithms[0].parameters == []
    assert spec.model_dump(by_alias=True)["algorithms"][0]["parameters"] == []


def test_absent_image_serializes_as_null_never_an_empty_object() -> None:
    """The status check is a JS truthiness test on ``image``; ``{}`` would count as present."""
    entry = _load("simulators_latest.json")[1]
    assert "image" not in entry
    spec = SimulatorSpec.model_validate(entry)
    assert spec.image is None
    assert spec.model_dump(by_alias=True)["image"] is None


def test_wire_names_are_the_camel_case_names_the_frontend_reads() -> None:
    detail = SimulatorSpec.model_validate(_load("simulator_detail.json"))
    dumped = detail.model_dump(by_alias=True)
    algorithm = dumped["algorithms"][0]
    assert set(dumped) >= {
        "supportedOperatingSystemTypes",
        "supportedProgrammingLanguages",
        "interfaceTypes",
        "pythonApi",
        "biosimulators",
    }
    assert set(algorithm) >= {
        "kisaoId",
        "modelingFrameworks",
        "modelFormats",
        "simulationFormats",
        "archiveFormats",
        "simulationTypes",
        "modelChangePatterns",
        "outputDimensions",
        "outputVariablePatterns",
        "availableSoftwareInterfaceTypes",
    }
    parameter = algorithm["parameters"][0]
    assert set(parameter) >= {"kisaoId", "recommendedRange", "availableSoftwareInterfaceTypes"}
    validation_tests = dumped["biosimulators"]["validationTests"]
    assert set(validation_tests) >= {"testSuiteVersion", "ghIssue", "ghActionRun"}
    result = validation_tests["results"][0]
    assert set(result) >= {"case", "resultType", "duration", "exception", "warnings", "skipReason", "log"}


URL_MODELS: list[type[BaseModel]] = [IdentifierRef, SimulatorFunding, SimulatorUrl, Dependency]


@pytest.mark.parametrize("model_class", URL_MODELS)
@pytest.mark.parametrize(
    "bad",
    [
        "javascript:alert(1)",
        "JaVaScRiPt:alert(1)",
        " javascript:alert(1)",
        "\t\njavascript:alert(1)",
        "\x01javascript:alert(1)",
        "java\nscript:alert(1)",
        "javascript://copasi.org/%0Aalert(1)",
        "data:text/html,<script>alert(1)</script>",
        "ftp://copasi.org",
        "www.copasi.org",
        "//copasi.org",
        "",
        "https://",
        "https:///path",
        "https://:443",
        "https://[bad",
    ],
)
def test_a_registry_url_that_is_not_http_with_a_host_is_dropped_with_a_warning(
    model_class: type[BaseModel], bad: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        dumped = model_class.model_validate({"url": bad}).model_dump()
    assert dumped["url"] is None
    [record] = caplog.records
    # Every one of these fields is called `url`, so the warning names the model too.
    assert record.levelno == logging.WARNING
    assert record.getMessage().endswith(f"from {model_class.__name__}.url")
    assert getattr(record, "upstream_outcome", None) == "url_dropped"


@pytest.mark.parametrize("model_class", URL_MODELS)
@pytest.mark.parametrize(
    "good", ["https://copasi.org", "http://copasi.org/a?b=c#d", "HTTPS://copasi.org", "https://[::1]:8080/", None]
)
def test_an_http_registry_url_is_served_unchanged(
    model_class: type[BaseModel], good: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        dumped = model_class.model_validate({"url": good}).model_dump()
    assert dumped["url"] == good
    assert caplog.records == []


def test_one_bad_url_costs_the_link_not_the_simulator() -> None:
    entry = {**_load("simulator_detail.json"), "urls": [{"url": "https://[bad"}, {"url": "https://copasi.org"}]}
    spec = SimulatorSpec.model_validate(entry)
    assert spec.urls is not None
    assert [link.url for link in spec.urls] == [None, "https://copasi.org"]


@pytest.mark.parametrize(
    "module",
    ["biosim_server.simulators.models", "biosim_server.simulators.cache", "biosim_server.simulators.service"],
)
def test_each_simulators_module_imports_first_in_a_fresh_process(module: str) -> None:
    """A script or notebook may import any of these before anything else.

    The package `__init__` used to re-export the router, which pulled in
    `dependencies` half-initialised and made these first imports fail.
    """
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
