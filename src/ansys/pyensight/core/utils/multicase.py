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

"""Qt-free operations for comparing multiple EnSight cases.

The utility accepts either the in-process EnSight module or PyEnSight's remote
``Session.ensight`` interface. It performs comparisons and returns ordinary
Python dictionaries/lists so desktop and web frontends can render the same data.
"""

# /*
# Web / frontend integration contract
# -----------------------------------
# Keep this module independent of Qt, HTTP frameworks, and browser components.
# The frontend owns its layout and controls; the workflow and result meanings
# below are shared. The same sequence applies when the web page arranges these
# controls differently from the desktop dialog.
#
# 1. Case chooser and timestep controls:
#    get_cases() fills each case selector/list row from case_number, case_id,
#    name, part_count, and time_steps. case_number is EnSight's zero-based ID;
#    case_id is the one-based display label. Each time_steps entry provides
#    step_id and physical_time. Use case_number (not the display name) for calls.
#    Build a case_steps mapping {case_number: selected_step_id} from the user's
#    per-case time selections; IDs are EnSight TIMEVALUES IDs, not row ordinals.
#
# 2. Baseline / target, part, and scalar controls:
#    The frontend owns the baseline choice and checked target cases.
#    get_common_parts(case_numbers) fills the part chooser from "parts" and can
#    display/warn about duplicate descriptions listed in "ambiguous".
#    get_common_scalar_variables(case_numbers) fills scalar-variable choosers.
#    set_case_step()/get_case_step() are optional utility-side timestep cache
#    helpers. Web handlers should pass case_steps explicitly to every analysis
#    call so requests do not rely on hidden UI or per-process selection state.
#
# 3. Range result fields:
#    calculate_field_ranges(...) returns one row per case. Populate UI columns
#    from case_id, case_name, step_id, physical_time, variable, minimum, and
#    maximum. The nested "parts" list contains per-part minimum, maximum, and
#    sample_count (plus part number/name) when the frontend needs detail.
#
# 4. Mapped-difference result fields:
#    calculate_mapped_differences(...) returns {"results": [...], "skipped": [...]}
#    with one successful result per target case. Map baseline_case_id,
#    baseline_case_id/name, target_case_id/name, baseline_step_id/time,
#    target_step_id/time, variable, difference_variable, minimum, and maximum
#    to the results table.
#    "parts" contains per-part extrema; each skipped entry provides target case,
#    output field name, and reason. One baseline plus N targets yields up to N
#    CaseMapDiff fields. The returned difference_variable is the field name to
#    request for coloring that target in a web visualization. Set
#    reuse_existing=True to make repeated requests idempotent: matching fields
#    are identified by variable, cases, steps, selected parts, and output prefix;
#    each result row reports whether its field was reused.
#    Mapping options: CaseMapDiff(plist, baseline, variable, 0, 0) uses global
#    search over all baseline parts and "search only", not "nearest value".
#    Target locations outside the baseline geometry become undefined instead of
#    taking the closest baseline value, so non-overlapping regions cannot report
#    plausible but false differences; undefined values are excluded from
#    min/max/statistics. Search only is also faster (no closest-point search).
#
# 5. Statistics and tolerance selection:
#    calculate_variable_statistics(...) returns {"results": [...], "skipped": [...]}
#    with one row per successful variable/target/part combination. Result keys
#    are variable, baseline_case_name, target_case_id/name, part,
#    difference_variable, minimum, maximum, mean, variance, stddev, max_abs,
#    sample_count, baseline_step_id/physical_time, and target_step_id/
#    physical_time. Use filter_parts_by_tolerance() with those results, a
#    variable, metric (max_abs/stddev/variance), and threshold; its returned
#    part-name list populates or filters the part chooser.
#
# 6. Validation and side effects:
#    Invalid selections raise ValueError; EnSight calculation failures raise
#    exceptions for ranges and are reported per target/pair in "skipped" for
#    mapped differences/statistics. Analysis attempts to restore the prior active
#    case and numeric timestep, and restores part selection on a best-effort
#    basis. It does not restore the master timeline controller or update mode.
#    Generated calculator fields
#    persist in the EnSight session. This utility creates no dialogs, viewports,
#    browser controls, or HTTP responses; the caller owns those concerns and
#    should translate exceptions into frontend error messages.
# */
import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np


class Multicase:
    """Discover and analyze cases in an EnSight session.

    Calculations restore the original part selection and make a best-effort
    attempt to restore the active case and numeric timestep. They do not restore
    the master timeline controller or update mode. Created CaseMapDiff variables are persistent EnSight
    objects and are deliberately not removed by this utility.
    """

    STATISTICS_METRICS = ("max_abs", "stddev", "variance")
    # EnSight truncates longer variable names (MXVARIABLEDESC - 1), so lookups would fail.
    MAX_VARIABLE_NAME_LENGTH = 49

    def __init__(self, interface: Any):
        self._ensight = interface
        self._case_steps: Dict[int, int] = {}

    @staticmethod
    def _case_number(case: Any) -> int:
        return int(case.CASENUMBER)

    @staticmethod
    def _case_time_steps(case: Any) -> List[Dict[str, Any]]:
        try:
            return [
                {"step_id": int(step), "physical_time": float(value)}
                for step, value in case.TIMEVALUES
            ]
        except (AttributeError, IndexError, TypeError, ValueError):
            return []

    def get_cases(self) -> List[Dict[str, Any]]:
        """Return active, non-empty cases and their time-step metadata."""
        core = self._ensight.objs.core
        part_counts: Dict[int, int] = {}
        for part in core.PARTS:
            number = int(part.CASENUMBER)
            part_counts[number] = part_counts.get(number, 0) + 1
        cases = []
        for case in core.CASES:
            number = self._case_number(case)
            if not getattr(case, "ACTIVE", False) or not part_counts.get(number):
                continue
            steps = self._case_time_steps(case)
            if steps and number not in self._case_steps:
                self._case_steps[number] = steps[0]["step_id"]
            cases.append(
                {
                    "case_number": number,
                    "case_id": f"case_{number + 1}",
                    "name": str(case.DESCRIPTION),
                    "part_count": part_counts[number],
                    "time_steps": steps,
                }
            )
        return cases

    def get_common_parts(self, case_numbers: Sequence[int]) -> Dict[str, List[str]]:
        """Return uniquely named parts common to all cases and excluded ambiguities."""
        self._validate_case_numbers(case_numbers)
        numbers = [int(number) for number in case_numbers]
        maps: List[Dict[str, int]] = []
        for number in numbers:
            counts: Dict[str, int] = {}
            for part in self._ensight.objs.core.PARTS:
                if int(part.CASENUMBER) == number:
                    name = str(part.DESCRIPTION)
                    counts[name] = counts.get(name, 0) + 1
            maps.append(counts)
        common_names = set(maps[0])
        for part_map in maps[1:]:
            common_names.intersection_update(part_map)
        ambiguous = sorted(
            (name for name in common_names if any(part_map[name] != 1 for part_map in maps)),
            key=str.casefold,
        )
        unique = sorted(common_names.difference(ambiguous), key=str.casefold)
        return {"parts": unique, "ambiguous": ambiguous}

    def get_common_scalar_variables(self, case_numbers: Sequence[int]) -> List[str]:
        """Return scalar variables available in every selected case."""
        self._validate_case_numbers(case_numbers)
        numbers = [int(number) for number in case_numbers]
        names = []
        for variable in self._ensight.objs.core.VARIABLES:
            try:
                if int(variable.VARTYPE) == 0 and all(
                    bool(variable.EXIST_CASE[number]) for number in numbers
                ):
                    names.append(str(variable.DESCRIPTION))
            except (AttributeError, IndexError, TypeError, ValueError):
                continue
        return sorted(set(names), key=str.casefold)

    def get_case_time_steps(self, case_number: int) -> List[Dict[str, Any]]:
        """Return a case's available step IDs and physical times."""
        return self._case_time_steps(self._find_case(case_number))

    def set_case_step(self, case_number: int, step_id: int) -> int:
        """Remember and return a valid EnSight TIMEVALUES step ID."""
        case = self._find_case(case_number)
        available = {step["step_id"] for step in self._case_time_steps(case)}
        if int(step_id) not in available:
            raise ValueError(f"Step ID {step_id} is not available for case {case.DESCRIPTION!r}.")
        self._case_steps[int(case_number)] = int(step_id)
        return int(step_id)

    def select_case_step(self, case_number: int, step_id: int) -> None:
        """Select a case and one of its TIMEVALUES IDs in the EnSight session."""
        case = self._find_case(case_number)
        selected = self.set_case_step(case_number, step_id)
        self._select_case_step(case, selected)

    def get_difference_variable_name(
        self,
        variable_name: str,
        baseline_case_number: int,
        target_case_number: int,
        case_steps: Optional[Dict[int, int]] = None,
        output_prefix: str = "",
    ) -> str:
        """Return the deterministic EnSight name used for one CaseMapDiff field."""
        return self._difference_variable_name(
            variable_name,
            int(baseline_case_number),
            int(target_case_number),
            case_steps,
            output_prefix,
        )

    def create_case_map_difference(
        self,
        variable_name: str,
        baseline_case_number: int,
        part_names: Sequence[str],
        target_case_number: int,
        output_name: str,
    ) -> Any:
        """Create one CaseMapDiff field for named parts in the selected target case."""
        case = self._find_case(target_case_number)
        parts = self._parts_for_case(target_case_number, part_names)
        self._select_case_step(case, self.get_case_step(target_case_number))
        self._ensight.variables.activate(variable_name)
        self._ensight.solution_time.update_to_current()
        return self._create_case_map_difference(
            variable_name, int(baseline_case_number), parts, output_name
        )

    def create_case_map_difference_on_parts(
        self,
        variable_name: str,
        baseline_case_number: int,
        parts: Sequence[Any],
        output_name: str,
    ) -> Any:
        """Create a CaseMapDiff field on caller-supplied EnSight part objects.

        This lower-level entry point supports display-copy parts created for
        viewport layouts. The caller is responsible for selecting the correct
        target case and timestep before calling it.
        """
        if not parts:
            raise ValueError("Select at least one target part for CaseMapDiff.")
        return self._create_case_map_difference(
            variable_name, int(baseline_case_number), parts, output_name
        )

    def get_case_step(self, case_number: int) -> int:
        """Return the remembered step ID, defaulting to the case's first step."""
        case = self._find_case(case_number)
        steps = self._case_time_steps(case)
        if not steps:
            raise ValueError(f"No TIMEVALUES are available for case {case.DESCRIPTION!r}.")
        current = self._case_steps.get(int(case_number), steps[0]["step_id"])
        if current not in {step["step_id"] for step in steps}:
            current = steps[0]["step_id"]
            self._case_steps[int(case_number)] = current
        return current

    def calculate_field_ranges(
        self,
        case_numbers: Sequence[int],
        variable_name: str,
        part_names: Sequence[str],
        case_steps: Optional[Dict[int, int]] = None,
    ) -> List[Dict[str, Any]]:
        """Calculate finite min/max values for a scalar on selected parts per case."""
        cases = self._validate_analysis_inputs(case_numbers, variable_name, part_names, case_steps)
        selected_before = self._selected_part_numbers()
        time_state = self._snapshot_time_state()
        results = []
        try:
            for case in cases:
                number = self._case_number(case)
                step_id = self._requested_step(number, case_steps)
                self._select_case_step(case, step_id)
                self._ensight.variables.activate(variable_name)
                self._ensight.solution_time.update_to_current()
                parts = self._parts_for_case(number, part_names)
                variable = self._find_variable(variable_name)
                per_part = self._part_extrema(variable, parts)
                results.append(
                    {
                        "case_number": number,
                        "case_id": f"case_{number + 1}",
                        "case_name": str(case.DESCRIPTION),
                        "step_id": step_id,
                        "physical_time": self._physical_time(case, step_id),
                        "variable": variable_name,
                        "minimum": min(item["minimum"] for item in per_part),
                        "maximum": max(item["maximum"] for item in per_part),
                        "parts": per_part,
                    }
                )
        finally:
            self._restore_time_state(time_state)
            self._restore_part_selection(selected_before)
        return results

    def calculate_mapped_differences(
        self,
        baseline_case_number: int,
        target_case_numbers: Sequence[int],
        variable_name: str,
        part_names: Sequence[str],
        case_steps: Optional[Dict[int, int]] = None,
        output_prefix: str = "",
        overwrite: bool = False,
        reuse_existing: bool = False,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Create one native CaseMapDiff variable for each target case.

        Existing generated variable names are rejected unless ``overwrite=True``.
        When ``reuse_existing=True``, fields are named from the full comparison
        signature, including the selected parts, and an existing matching field
        is evaluated and returned instead of being recalculated. This makes the
        operation suitable for repeated desktop and web requests in one session.
        Per-target failures are reported under ``skipped``. A field created before
        a subsequent evaluation failure remains in the EnSight session.
        """
        all_numbers = [int(baseline_case_number), *(int(n) for n in target_case_numbers)]
        if len(all_numbers) < 2 or len(set(all_numbers)) != len(all_numbers):
            raise ValueError("Provide one baseline and at least one distinct target case.")
        cases = self._validate_analysis_inputs(all_numbers, variable_name, part_names, case_steps)
        case_by_number = {self._case_number(case): case for case in cases}
        baseline = int(baseline_case_number)
        targets = [int(number) for number in target_case_numbers]
        prefixes = {
            number: (
                self._reusable_difference_prefix(
                    variable_name, baseline, number, part_names, case_steps, output_prefix
                )
                if reuse_existing
                else output_prefix
            )
            for number in targets
        }
        planned = {
            number: self._difference_variable_name(
                variable_name, baseline, number, case_steps, prefixes[number]
            )
            for number in targets
        }
        existing_variables = {
            str(variable.DESCRIPTION): variable for variable in self._ensight.objs.core.VARIABLES
        }
        existing = set(existing_variables)
        collisions = sorted(set(planned.values()).intersection(existing))
        if collisions and not overwrite and not reuse_existing:
            raise ValueError(
                "Generated variable name(s) already exist; set overwrite=True to replace: "
                + ", ".join(collisions)
            )

        selected_before = self._selected_part_numbers()
        time_state = self._snapshot_time_state()
        results = []
        skipped = []
        try:
            self._find_variable(variable_name)
            for number in targets:
                case = case_by_number[number]
                step_id = self._requested_step(number, case_steps)
                output_name = planned[number]
                try:
                    self._select_case_step(case, step_id)
                    self._ensight.variables.activate(variable_name)
                    self._ensight.solution_time.update_to_current()
                    parts = self._parts_for_case(number, part_names)
                    self._ensight.part.select_begin([int(part.PARTNUMBER) for part in parts])
                    reused = reuse_existing and output_name in existing_variables
                    if reused:
                        difference = existing_variables[output_name]
                    else:
                        difference = self._create_case_map_difference(
                            variable_name, baseline, parts, output_name
                        )
                    per_part = self._part_extrema(difference, parts)
                    results.append(
                        {
                            "baseline_case_number": baseline,
                            "baseline_case_id": f"case_{baseline + 1}",
                            "baseline_case_name": str(case_by_number[baseline].DESCRIPTION),
                            "target_case_number": number,
                            "target_case_id": f"case_{number + 1}",
                            "target_case_name": str(case.DESCRIPTION),
                            "baseline_step_id": self._requested_step(baseline, case_steps),
                            "target_step_id": step_id,
                            "baseline_physical_time": self._physical_time(
                                case_by_number[baseline], self._requested_step(baseline, case_steps)
                            ),
                            "target_physical_time": self._physical_time(case, step_id),
                            "variable": variable_name,
                            "difference_variable": str(difference.DESCRIPTION),
                            "reused": reused,
                            "minimum": min(item["minimum"] for item in per_part),
                            "maximum": max(item["maximum"] for item in per_part),
                            "parts": per_part,
                        }
                    )
                except Exception as exc:
                    skipped.append(
                        {
                            "target_case_number": number,
                            "target_case_id": f"case_{number + 1}",
                            "difference_variable": output_name,
                            "reason": str(exc),
                        }
                    )
        finally:
            self._restore_time_state(time_state)
            self._restore_part_selection(selected_before)
        return {"results": results, "skipped": skipped}

    def _reusable_difference_prefix(
        self,
        variable_name: str,
        baseline_case_number: int,
        target_case_number: int,
        part_names: Sequence[str],
        case_steps: Optional[Dict[int, int]],
        output_prefix: str,
    ) -> str:
        """Build a stable prefix that distinguishes the complete comparison input."""
        parts = sorted((str(name) for name in part_names), key=lambda name: (name.casefold(), name))
        prefix = self._name_token(output_prefix)
        signature = json.dumps(
            [
                variable_name,
                int(baseline_case_number),
                self._requested_step(int(baseline_case_number), case_steps),
                int(target_case_number),
                self._requested_step(int(target_case_number), case_steps),
                parts,
                prefix,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:10]
        return f"{prefix}_Reuse{digest}" if prefix else f"Reuse{digest}"

    def calculate_variable_statistics(
        self,
        baseline_case_number: int,
        target_case_numbers: Sequence[int],
        variable_names: Sequence[str],
        part_names: Sequence[str],
        case_steps: Optional[Dict[int, int]] = None,
        output_prefix: str = "",
        overwrite: bool = False,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Compute per-part mapped-difference statistics for variables and targets.

        Individual target/variable failures are reported under ``skipped`` while
        successful records are retained under ``results``. Full part arrays are
        transferred to Python, so memory and runtime scale with field size.
        """
        all_numbers = [int(baseline_case_number), *(int(n) for n in target_case_numbers)]
        if len(all_numbers) < 2 or len(set(all_numbers)) != len(all_numbers):
            raise ValueError("Provide one baseline and at least one distinct target case.")
        names = list(dict.fromkeys(str(name) for name in variable_names))
        if not names:
            raise ValueError("Select at least one scalar variable.")
        cases = self._validate_case_numbers(all_numbers)
        for name in names:
            if name not in self.get_common_scalar_variables(all_numbers):
                raise ValueError(
                    f"Scalar variable {name!r} is not available in every selected case."
                )
        if not part_names:
            raise ValueError("Select at least one matched part.")
        for number in all_numbers:
            self._require_case_step(number, case_steps)
            self._validate_parts_for_case(number, part_names)

        baseline = int(baseline_case_number)
        targets = [int(number) for number in target_case_numbers]
        planned = {
            (variable, target): self._difference_variable_name(
                variable, baseline, target, case_steps, output_prefix
            )
            for variable in names
            for target in targets
        }
        existing = {str(variable.DESCRIPTION) for variable in self._ensight.objs.core.VARIABLES}
        collisions = sorted(set(planned.values()).intersection(existing))
        if collisions and not overwrite:
            raise ValueError(
                "Generated variable name(s) already exist; set overwrite=True to replace: "
                + ", ".join(collisions)
            )

        case_by_number = {self._case_number(case): case for case in cases}
        selected_before = self._selected_part_numbers()
        time_state = self._snapshot_time_state()
        results: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        try:
            for target in targets:
                case = case_by_number[target]
                step_id = self._requested_step(target, case_steps)
                self._select_case_step(case, step_id)
                for variable_name in names:
                    try:
                        self._ensight.variables.activate(variable_name)
                        self._ensight.solution_time.update_to_current()
                        parts = self._parts_for_case(target, part_names)
                        self._ensight.part.select_begin([int(part.PARTNUMBER) for part in parts])
                        diff = self._create_case_map_difference(
                            variable_name, baseline, parts, planned[(variable_name, target)]
                        )
                        pair_results = []
                        for part in parts:
                            values = part.get_values([diff], use_nan=1)[diff]
                            samples = self._finite_values(values)
                            if samples.size == 0:
                                raise RuntimeError(
                                    f"No finite mapped differences for part {part.DESCRIPTION!r}."
                                )
                            minimum = float(samples.min())
                            maximum = float(samples.max())
                            variance = float(samples.var())
                            pair_results.append(
                                {
                                    "variable": variable_name,
                                    "target_case_number": target,
                                    "target_case_id": f"case_{target + 1}",
                                    "target_case_name": str(case.DESCRIPTION),
                                    "baseline_case_name": str(case_by_number[baseline].DESCRIPTION),
                                    "part": str(part.DESCRIPTION),
                                    "difference_variable": str(diff.DESCRIPTION),
                                    "minimum": minimum,
                                    "maximum": maximum,
                                    "mean": float(samples.mean()),
                                    "variance": variance,
                                    "stddev": float(np.sqrt(max(variance, 0.0))),
                                    "max_abs": max(abs(minimum), abs(maximum)),
                                    "sample_count": int(samples.size),
                                    "baseline_step_id": self._requested_step(baseline, case_steps),
                                    "target_step_id": step_id,
                                    "baseline_physical_time": self._physical_time(
                                        case_by_number[baseline],
                                        self._requested_step(baseline, case_steps),
                                    ),
                                    "target_physical_time": self._physical_time(case, step_id),
                                }
                            )
                        results.extend(pair_results)
                    except Exception as exc:
                        skipped.append(
                            {
                                "variable": variable_name,
                                "target_case_number": target,
                                "target_case_id": f"case_{target + 1}",
                                "difference_variable": planned[(variable_name, target)],
                                "reason": str(exc),
                            }
                        )
        finally:
            self._restore_time_state(time_state)
            self._restore_part_selection(selected_before)
        return {"results": results, "skipped": skipped}

    def filter_parts_by_tolerance(
        self,
        statistics: Iterable[Dict[str, Any]],
        variable_name: str,
        metric: str,
        tolerance: float,
    ) -> List[str]:
        """Return part names exceeding a selected statistic in any target case."""
        if metric not in self.STATISTICS_METRICS:
            raise ValueError(f"Metric must be one of {self.STATISTICS_METRICS!r}.")
        threshold = float(tolerance)
        if threshold < 0:
            raise ValueError("Tolerance must be non-negative.")
        selected = {
            str(record["part"])
            for record in statistics
            if record.get("variable") == variable_name and float(record[metric]) > threshold
        }
        return sorted(selected, key=str.casefold)

    def _validate_analysis_inputs(
        self,
        case_numbers: Sequence[int],
        variable_name: str,
        part_names: Sequence[str],
        case_steps: Optional[Dict[int, int]],
    ) -> List[Any]:
        cases = self._validate_case_numbers(case_numbers)
        if not variable_name:
            raise ValueError("Select a scalar variable.")
        if variable_name not in self.get_common_scalar_variables(case_numbers):
            raise ValueError(
                f"Scalar variable {variable_name!r} is not available in every selected case."
            )
        if not part_names:
            raise ValueError("Select at least one matched part.")
        for number in case_numbers:
            self._require_case_step(int(number), case_steps)
            self._validate_parts_for_case(int(number), part_names)
        return cases

    def _validate_case_numbers(self, case_numbers: Sequence[int]) -> List[Any]:
        numbers = [int(number) for number in case_numbers]
        if not numbers or len(numbers) != len(set(numbers)):
            raise ValueError("Select one or more distinct case numbers.")
        cases = {self._case_number(case): case for case in self._active_nonempty_cases()}
        missing = [number for number in numbers if number not in cases]
        if missing:
            raise ValueError(f"Unknown, inactive, or empty EnSight case number(s): {missing!r}.")
        return [cases[number] for number in numbers]

    def _active_nonempty_cases(self) -> List[Any]:
        part_case_numbers = {int(part.CASENUMBER) for part in self._ensight.objs.core.PARTS}
        return [
            case
            for case in self._ensight.objs.core.CASES
            if getattr(case, "ACTIVE", False) and self._case_number(case) in part_case_numbers
        ]

    def _find_case(self, case_number: int) -> Any:
        number = int(case_number)
        for case in self._active_nonempty_cases():
            if self._case_number(case) == number:
                return case
        raise ValueError(f"Unknown, inactive, or empty EnSight case number {number}.")

    def _find_variable(self, variable_name: str) -> Any:
        matches = [
            variable
            for variable in self._ensight.objs.core.VARIABLES
            if str(variable.DESCRIPTION) == variable_name
        ]
        if len(matches) != 1:
            raise ValueError(
                f"Expected one EnSight variable named {variable_name!r}; found {len(matches)}."
            )
        if int(matches[0].VARTYPE) != 0:
            raise ValueError(f"EnSight variable {variable_name!r} is not scalar.")
        return matches[0]

    def _parts_for_case(self, case_number: int, part_names: Sequence[str]) -> List[Any]:
        wanted = {str(name) for name in part_names}
        parts = [
            part
            for part in self._ensight.objs.core.PARTS
            if int(part.CASENUMBER) == int(case_number) and str(part.DESCRIPTION) in wanted
        ]
        counts: Dict[str, int] = {}
        for part in parts:
            name = str(part.DESCRIPTION)
            counts[name] = counts.get(name, 0) + 1
        duplicates = sorted(
            (name for name, count in counts.items() if count != 1), key=str.casefold
        )
        missing = sorted(wanted.difference(counts), key=str.casefold)
        if duplicates or missing:
            raise ValueError(
                f"Parts for case {int(case_number)} must match uniquely; missing={missing!r}, "
                f"ambiguous={duplicates!r}."
            )
        return parts

    def _validate_parts_for_case(self, case_number: int, part_names: Sequence[str]) -> None:
        self._parts_for_case(case_number, part_names)

    def _require_case_step(self, case_number: int, case_steps: Optional[Dict[int, int]]) -> int:
        case = self._find_case(case_number)
        steps = self._case_time_steps(case)
        if not steps:
            raise ValueError(f"No TIMEVALUES are available for case {case.DESCRIPTION!r}.")
        if case_steps is not None and int(case_number) in case_steps:
            return self.set_case_step(case_number, int(case_steps[int(case_number)]))
        # JSON request bodies (web frontend) deliver case_steps with string keys.
        string_keyed: Dict[Any, Any] = dict(case_steps or {})
        if str(int(case_number)) in string_keyed:
            return self.set_case_step(case_number, int(string_keyed[str(int(case_number))]))
        return self.get_case_step(case_number)

    def _requested_step(self, case_number: int, case_steps: Optional[Dict[int, int]]) -> int:
        return self._require_case_step(case_number, case_steps)

    def _physical_time(self, case: Any, step_id: int) -> float:
        for step in self._case_time_steps(case):
            if step["step_id"] == int(step_id):
                return step["physical_time"]
        raise ValueError(f"Step ID {step_id} is unavailable for case {case.DESCRIPTION!r}.")

    def _select_case_step(self, case: Any, step_id: int) -> None:
        ensight = self._ensight
        case_name = str(case.DESCRIPTION)
        expected_time = self._physical_time(case, step_id)
        quoted_case_name = f"'{case_name}'"
        operations = (
            ("select case", lambda: ensight.case.select(case_name)),
            (
                "enable update with time",
                lambda: ensight.case.update_with_timechange(f"{quoted_case_name} ON"),
            ),
            ("select master timeline", lambda: ensight.case.timeline_controller("'master'")),
            ("show timestep IDs", lambda: ensight.solution_time.show_as("step")),
            ("use discrete time", lambda: ensight.solution_time.update_type("discrete")),
            (f"select step {step_id}", lambda: ensight.solution_time.current_step(int(step_id))),
            ("update selected time", ensight.solution_time.update_to_current),
        )
        for label, operation in operations:
            status = operation()
            if status not in (None, 0):
                raise RuntimeError(f"Could not {label} for case {case_name!r} (status {status}).")
        core = ensight.objs.core
        current_step = int(round(float(core.TIMESTEP)))
        current_time = float(core.SOLUTIONTIME)
        if current_step != int(step_id) or not np.isclose(
            current_time, expected_time, rtol=1.0e-6, atol=1.0e-12
        ):
            raise RuntimeError(
                f"EnSight is at step {current_step} (t={current_time:.7g}); "
                f"expected step {step_id} "
                f"(t={expected_time:.7g}) for {case_name!r}."
            )

    def _create_case_map_difference(
        self, variable_name: str, baseline_case_number: int, parts: Sequence[Any], output_name: str
    ) -> Any:
        ensight = self._ensight
        ensight.part.select_begin([int(part.PARTNUMBER) for part in parts])
        # Last two args: 0 = global search of baseline parts, 0 = search only (no nearest fallback).
        expression = (
            f"{output_name} = CaseMapDiff(plist,{int(baseline_case_number) + 1},"
            f"{variable_name},0,0)"
        )
        status = ensight.variables.evaluate(expression)
        if status not in (None, 0):
            raise RuntimeError(f"EnSight calculator rejected {output_name!r} (status {status}).")
        return self._find_variable(output_name)

    def _part_extrema(self, variable: Any, parts: Sequence[Any]) -> List[Dict[str, Any]]:
        rows = []
        for part in parts:
            # use_nan=1: EnSight otherwise returns its Undefined sentinel, which looks finite.
            values = part.get_values([variable], use_nan=1)[variable]
            samples = self._finite_values(values)
            if samples.size == 0:
                raise RuntimeError(
                    f"No finite {variable.DESCRIPTION!r} values for part {part.DESCRIPTION!r}."
                )
            rows.append(
                {
                    "part_number": int(part.PARTNUMBER),
                    "part": str(part.DESCRIPTION),
                    "minimum": float(samples.min()),
                    "maximum": float(samples.max()),
                    "sample_count": int(samples.size),
                }
            )
        if not rows:
            raise ValueError("No parts were selected for calculation.")
        return rows

    @staticmethod
    def _finite_values(values: Any) -> np.ndarray:
        samples = np.ma.asarray(values, dtype=float).compressed()
        return samples[np.isfinite(samples)]

    @staticmethod
    def _name_token(value: str) -> str:
        token = "".join(
            character if character.isascii() and (character.isalnum() or character == "_") else "_"
            for character in str(value).strip()
        )
        while "__" in token:
            token = token.replace("__", "_")
        return token.strip("_")

    def _difference_variable_name(
        self,
        variable_name: str,
        baseline_number: int,
        target_number: int,
        case_steps: Optional[Dict[int, int]],
        output_prefix: str,
    ) -> str:
        prefix = self._name_token(output_prefix)
        variable = self._name_token(variable_name) or "Scalar"
        if prefix:
            variable = f"{prefix}_{variable}"
        baseline_step = self._requested_step(baseline_number, case_steps)
        target_step = self._requested_step(target_number, case_steps)
        suffix = (
            f"_C{int(baseline_number) + 1}S{baseline_step}_C{int(target_number) + 1}S{target_step}"
        )
        name = f"MapDiff_{variable}{suffix}"
        if len(name) <= self.MAX_VARIABLE_NAME_LENGTH:
            return name
        digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
        room = self.MAX_VARIABLE_NAME_LENGTH - len(f"MapDiff__{digest}{suffix}")
        return f"MapDiff_{variable[:max(room, 0)].rstrip('_')}_{digest}{suffix}"

    def _selected_part_numbers(self) -> List[int]:
        return [
            int(part.PARTNUMBER)
            for part in self._ensight.objs.core.PARTS
            if getattr(part, "SELECTED", False)
        ]

    def _snapshot_time_state(self) -> Tuple[Any, float]:
        core = self._ensight.objs.core
        try:
            current_case = core.CURRENTCASE[0]
        except (AttributeError, IndexError, TypeError):
            current_case = None
        return current_case, float(core.TIMESTEP)

    def _restore_time_state(self, state: Tuple[Any, float]) -> None:
        current_case, time_step = state
        try:
            self._ensight.solution_time.current_step(time_step)
            self._ensight.solution_time.update_to_current()
            if current_case is not None:
                self._ensight.case.select(str(current_case.DESCRIPTION))
        except Exception:
            # Preserve the calculation exception; session state restoration is best effort.
            pass

    def _restore_part_selection(self, selected_part_numbers: Sequence[int]) -> None:
        try:
            if selected_part_numbers:
                self._ensight.part.select_begin(list(selected_part_numbers))
            else:
                self._ensight.objs.core.selection(self._ensight.objs.ENS_PART).removechild(record=0)
        except Exception:
            # Preserve the calculation exception; selection restoration is best effort.
            pass
