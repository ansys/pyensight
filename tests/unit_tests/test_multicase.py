# Copyright (C) 2022 - 2026 ANSYS, Inc. and/or its affiliates.
# SPDX-License-Identifier: MIT
#
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Unit tests for the Qt-free multicase utility.

These tests need no EnSight session, datasets, or files. EnSight cases, parts,
variables, commands, field values, and CaseMapDiff evaluation are replaced by
in-memory fakes, so results are exact and checks cover logic, not mapping
accuracy. Live EnSight/SoS validation is a separate, manually run test.
"""

from types import SimpleNamespace

from ansys.pyensight.core.utils.multicase import Multicase
import numpy as np
import pytest


def _make_case(number, name, active=True, time_values=((0, 0.0), (3, 1.5))):
    return SimpleNamespace(
        CASENUMBER=number,
        DESCRIPTION=name,
        ACTIVE=active,
        TIMEVALUES=time_values,
    )


def _make_part(number, case_number, name):
    return SimpleNamespace(PARTNUMBER=number, CASENUMBER=case_number, DESCRIPTION=name)


def _make_variable(name, vartype, existing_cases):
    return SimpleNamespace(DESCRIPTION=name, VARTYPE=vartype, EXIST_CASE=existing_cases)


def _interface(cases, parts, variables):
    core = SimpleNamespace(CASES=cases, PARTS=parts, VARIABLES=variables)
    return SimpleNamespace(objs=SimpleNamespace(core=core))


def test_discovery_and_common_entities():
    cases = [
        _make_case(0, "Baseline"),
        _make_case(1, "Target"),
        _make_case(2, "Empty", active=False),
    ]
    parts = [
        _make_part(10, 0, "wall"),
        _make_part(11, 0, "duplicate"),
        _make_part(12, 0, "duplicate"),
        _make_part(20, 1, "wall"),
        _make_part(21, 1, "duplicate"),
    ]
    variables = [
        _make_variable("Pressure", 0, {0: True, 1: True}),
        _make_variable("Target only", 0, {0: True, 1: False}),
        _make_variable("Velocity", 1, {0: True, 1: True}),
    ]
    utility = Multicase(_interface(cases, parts, variables))

    assert utility.get_cases() == [
        {
            "case_number": 0,
            "case_id": "case_1",
            "name": "Baseline",
            "part_count": 3,
            "time_steps": [
                {"step_id": 0, "physical_time": 0.0},
                {"step_id": 3, "physical_time": 1.5},
            ],
        },
        {
            "case_number": 1,
            "case_id": "case_2",
            "name": "Target",
            "part_count": 2,
            "time_steps": [
                {"step_id": 0, "physical_time": 0.0},
                {"step_id": 3, "physical_time": 1.5},
            ],
        },
    ]
    assert utility.get_common_parts([0, 1]) == {
        "parts": ["wall"],
        "ambiguous": ["duplicate"],
    }
    assert utility.get_common_scalar_variables([0, 1]) == ["Pressure"]


def test_case_step_cache_validates_ids():
    utility = Multicase(
        _interface(
            [_make_case(0, "Baseline"), _make_case(1, "Target")],
            [_make_part(1, 0, "wall"), _make_part(2, 1, "wall")],
            [],
        )
    )

    assert utility.get_case_step(0) == 0
    assert utility.set_case_step(0, 3) == 3
    assert utility.get_case_step(0) == 3
    with pytest.raises(ValueError, match="not available"):
        utility.set_case_step(0, 2)
    assert utility.get_case_time_steps(0) == [
        {"step_id": 0, "physical_time": 0.0},
        {"step_id": 3, "physical_time": 1.5},
    ]
    assert (
        utility.get_difference_variable_name("Pressure", 0, 1, {0: 3, 1: 0}, "Run A")
        == "MapDiff_Run_A_Pressure_C1S3_C2S0"
    )
    long_name = utility.get_difference_variable_name(
        "temperature_elemental", 0, 1, {0: 3, 1: 0}, "RemoteStats"
    )
    other_prefix = utility.get_difference_variable_name(
        "temperature_elemental", 0, 1, {0: 3, 1: 0}, "RemoteStatz"
    )
    assert len(long_name) <= Multicase.MAX_VARIABLE_NAME_LENGTH
    assert long_name.startswith("MapDiff_RemoteStats_") and long_name.endswith("_C1S3_C2S0")
    assert long_name != other_prefix
    assert long_name == utility.get_difference_variable_name(
        "temperature_elemental", 0, 1, {0: 3, 1: 0}, "RemoteStats"
    )


def test_filter_parts_by_tolerance():
    utility = Multicase(_interface([], [], []))
    records = [
        {"variable": "Pressure", "part": "wall", "max_abs": 0.2},
        {"variable": "Pressure", "part": "inlet", "max_abs": 0.05},
        {"variable": "Temperature", "part": "other", "max_abs": 1.0},
    ]

    assert utility.filter_parts_by_tolerance(records, "Pressure", "max_abs", 0.1) == ["wall"]
    assert utility.filter_parts_by_tolerance(records, "Pressure", "max_abs", 0.0) == [
        "inlet",
        "wall",
    ]
    with pytest.raises(ValueError, match="Metric"):
        utility.filter_parts_by_tolerance(records, "Pressure", "unknown", 0.1)
    with pytest.raises(ValueError, match="non-negative"):
        utility.filter_parts_by_tolerance(records, "Pressure", "max_abs", -1.0)


def test_calculate_ranges_restores_case_time_and_part_selection():
    cases = [_make_case(0, "Baseline"), _make_case(1, "Target")]

    class Variable:
        DESCRIPTION = "Pressure"
        VARTYPE = 0
        EXIST_CASE = {0: True, 1: True}

    variable = Variable()

    class Part:
        def __init__(self, number, case_number, values, selected=False):
            self.PARTNUMBER = number
            self.CASENUMBER = case_number
            self.DESCRIPTION = "wall"
            self.SELECTED = selected
            self._values = values

        def get_values(self, variables, use_nan=0):
            assert use_nan == 1
            return {variables[0]: self._values}

    parts = [
        Part(10, 0, np.array([1.0, np.nan])),
        Part(20, 1, np.array([2.0, 4.0]), selected=True),
    ]
    core = SimpleNamespace(
        CASES=cases,
        PARTS=parts,
        VARIABLES=[variable],
        CURRENTCASE=[cases[0]],
        TIMESTEP=3.0,
        SOLUTIONTIME=1.5,
        ENS_PART=object(),
    )
    interface = SimpleNamespace(objs=SimpleNamespace(core=core))

    def select_case(name):
        core.CURRENTCASE[:] = [case for case in cases if case.DESCRIPTION == name]
        return 0

    def current_step(step):
        core.TIMESTEP = float(step)
        return 0

    def update_to_current():
        selected = core.CURRENTCASE[0]
        core.SOLUTIONTIME = dict(selected.TIMEVALUES)[int(core.TIMESTEP)]
        return 0

    def select_parts(numbers):
        selected_numbers = {int(number) for number in numbers}
        for part in parts:
            part.SELECTED = part.PARTNUMBER in selected_numbers
        return 0

    def clear_parts(record=0):
        for part in parts:
            part.SELECTED = False

    core.selection = lambda _kind: SimpleNamespace(removechild=clear_parts)
    interface.case = SimpleNamespace(
        select=select_case,
        update_with_timechange=lambda _command: 0,
        timeline_controller=lambda _controller: 0,
    )
    interface.solution_time = SimpleNamespace(
        show_as=lambda _kind: 0,
        update_type=lambda _kind: 0,
        current_step=current_step,
        update_to_current=update_to_current,
    )
    interface.variables = SimpleNamespace(activate=lambda _name: 0)
    interface.part = SimpleNamespace(select_begin=select_parts)

    results = Multicase(interface).calculate_field_ranges(
        [0, 1], "Pressure", ["wall"], {0: 0, 1: 3}
    )

    assert [(row["minimum"], row["maximum"]) for row in results] == [(1.0, 1.0), (2.0, 4.0)]
    assert [row["step_id"] for row in results] == [0, 3]
    assert core.CURRENTCASE == [cases[0]]
    assert core.TIMESTEP == 3.0
    assert core.SOLUTIONTIME == 1.5
    assert [part.SELECTED for part in parts] == [False, True]


def test_calculate_mapped_differences_returns_frontend_fields():
    cases = [_make_case(0, "Baseline"), _make_case(1, "Target")]

    class Variable:
        def __init__(self, name):
            self.DESCRIPTION = name
            self.VARTYPE = 0
            self.EXIST_CASE = {0: True, 1: True}

    class Part:
        def __init__(self, number, case_number, name="wall"):
            self.PARTNUMBER = number
            self.CASENUMBER = case_number
            self.DESCRIPTION = name
            self.SELECTED = False

        def get_values(self, variables, use_nan=0):
            assert use_nan == 1
            return {variables[0]: np.array([-2.0, 1.0, np.nan])}

    source = Variable("Pressure")
    parts = [Part(10, 0), Part(11, 0, "inlet"), Part(20, 1), Part(21, 1, "inlet")]
    core = SimpleNamespace(
        CASES=cases,
        PARTS=parts,
        VARIABLES=[source],
        CURRENTCASE=[cases[0]],
        TIMESTEP=0.0,
        SOLUTIONTIME=0.0,
        ENS_PART=object(),
    )
    interface = SimpleNamespace(objs=SimpleNamespace(core=core))

    def select_case(name):
        core.CURRENTCASE[:] = [case for case in cases if case.DESCRIPTION == name]
        return 0

    def current_step(step):
        core.TIMESTEP = float(step)
        return 0

    def update_to_current():
        core.SOLUTIONTIME = dict(core.CURRENTCASE[0].TIMEVALUES)[int(core.TIMESTEP)]
        return 0

    def select_parts(numbers):
        selected = {int(number) for number in numbers}
        for part in parts:
            part.SELECTED = part.PARTNUMBER in selected
        return 0

    calculator_calls = []

    def casemapdiff(
        source_parts,
        case_number_to_map_from,
        variable,
        parts_to_map_from,
        search_option,
        output_varname,
    ):
        calculator_calls.append(output_varname)
        assert [part.CASENUMBER for part in source_parts] == [1]
        assert (case_number_to_map_from, variable) == (1, "Pressure")
        assert (parts_to_map_from, search_option) == (0, 0)
        created = Variable(output_varname)
        core.VARIABLES.append(created)
        return created

    core.selection = lambda _kind: SimpleNamespace(removechild=lambda record=0: select_parts([]))
    interface.case = SimpleNamespace(
        select=select_case,
        update_with_timechange=lambda _command: 0,
        timeline_controller=lambda _controller: 0,
    )
    interface.solution_time = SimpleNamespace(
        show_as=lambda _kind: 0,
        update_type=lambda _kind: 0,
        current_step=current_step,
        update_to_current=update_to_current,
    )
    interface.variables = SimpleNamespace(activate=lambda _name: 0)
    interface.part = SimpleNamespace(select_begin=select_parts)
    interface.utils = SimpleNamespace(
        variables=SimpleNamespace(calculator=SimpleNamespace(casemapdiff=casemapdiff))
    )

    result = Multicase(interface).calculate_mapped_differences(
        0, [1], "Pressure", ["wall"], {0: 0, 1: 3}, output_prefix="Run", overwrite=True
    )

    assert result["skipped"] == []
    row = result["results"][0]
    assert row["baseline_case_id"] == "case_1"
    assert row["baseline_case_name"] == "Baseline"
    assert row["target_case_id"] == "case_2"
    assert row["target_case_name"] == "Target"
    assert row["difference_variable"] == "MapDiff_Run_Pressure_C1S0_C2S3"
    assert row["baseline_step_id"] == 0 and row["target_step_id"] == 3
    assert row["baseline_physical_time"] == 0.0
    assert row["target_physical_time"] == 1.5
    assert (row["minimum"], row["maximum"]) == (-2.0, 1.0)
    assert row["reused"] is False
    assert core.CURRENTCASE == [cases[0]]

    reusable = Multicase(interface)
    first = reusable.calculate_mapped_differences(
        0, [1], "Pressure", ["wall"], {0: 0, 1: 3}, output_prefix="Run", reuse_existing=True
    )
    assert first["skipped"] == []
    assert first["results"][0]["reused"] is False
    created_name = first["results"][0]["difference_variable"]
    assert "Reuse" in created_name
    calls_after_create = len(calculator_calls)

    second = reusable.calculate_mapped_differences(
        0, [1], "Pressure", ["wall"], {0: 0, 1: 3}, output_prefix="Run", reuse_existing=True
    )
    assert second["results"][0]["difference_variable"] == created_name
    assert second["results"][0]["reused"] is True
    assert len(calculator_calls) == calls_after_create

    different_parts = reusable.calculate_mapped_differences(
        0, [1], "Pressure", ["inlet"], {0: 0, 1: 3}, output_prefix="Run", reuse_existing=True
    )
    assert different_parts["results"][0]["difference_variable"] != created_name
    assert different_parts["results"][0]["reused"] is False
    assert len(calculator_calls) == calls_after_create + 1


def test_finite_array_helpers_and_output_names():
    utility = Multicase(_interface([], [], []))
    masked = np.ma.array([1.0, np.nan, 4.0], mask=[False, False, True])

    assert utility._finite_values(masked).tolist() == [1.0]
    assert utility._name_token("Run α / pressure") == "Run_pressure"


def test_pyensight_utility_namespaces(mocked_session):
    assert isinstance(mocked_session.ensight.utils.readers.multicase, Multicase)
    # The loader currently discovers the module as a top-level utility too,
    # creating a second class object via spec_from_file_location.
    assert mocked_session.ensight.utils.multicase.__class__.__name__ == "Multicase"
