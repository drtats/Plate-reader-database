"""Persistent plate-condition identities are stable across library edits."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace

import pytest

from plate_reader.domain.common import DomainValidationError
from plate_reader.domain.growth.cultivation_conditions import (
    normalize_cultivation_condition_fields,
)
from plate_reader.domain.growth.cultivation_registry import (
    PLATE_CONDITION_PATTERN,
    SCHEME,
    RegistryPlatePlan,
    RegistrySettings,
    plan_plate_condition_cultivations,
    saved_plate_condition_identity,
)


def _row(plate: str, position: str, **changes: object) -> dict[str, object]:
    row: dict[str, object] = {
        "plate_id": plate,
        "well_id": f"uuid:{plate}:{position}",
        "position": position,
        "created_at": f"2026-01-{int(plate[1:]):02d}T01:00:00",
        "experiment_date": f"2026-01-{int(plate[1:]):02d}",
        "deleted_at": None,
        "is_blank": 0,
        "strain": "MG1655",
        "medium": "M9",
        "replicate": 7,
        "treatment": "Drug",
        "concentration": "0.10",
        "concentration_unit": "µM",
        "inoculum_size": "0.1",
        "inoculum_unit": "OD600",
        "temperature": 37,
        "temperature_unit": "C",
        "custom_json": "{}",
        "condition_custom_json": "{}",
        "plate_custom_json": '{"cultivation_registry":{"description":"Keep me"}}',
        "experiment_custom_json": "{}",
    }
    row.update(changes)
    return row


SETTINGS = RegistrySettings("ST", "MP96A")


@pytest.mark.parametrize(
    "target",
    [RegistrySettings("ST", "MP96A", n) for n in (2, 3, 4)]
    + [RegistrySettings("ST", "MP96A", concentration_exact=True)],
)
def test_reviewed_matching_rule_change_splits_low_doses_and_is_stable(
    target: RegistrySettings,
) -> None:
    rows = [
        _row("p1", "A9", concentration="0.00390625"),
        _row("p1", "A10", concentration="0.001953125"),
    ]
    old = _plan(rows, "p1")
    _persist(rows, old)
    before = deepcopy(rows)
    with pytest.raises(DomainValidationError) as error:
        plan_plate_condition_cultivations(rows, ("p1",), settings=target)
    assert "2 decimal places" in str(error.value)
    assert "Reassign changed or inconsistent cultivation IDs" in str(error.value)
    (reviewed,) = plan_plate_condition_cultivations(
        rows, ("p1",), settings=replace(target, reassign_changed_conditions=True)
    )
    assert rows == before
    assert reviewed.plate_number == old[0].plate_number
    assert len({a["CultivationConditionNumber"] for a in reviewed.assignments}) == 2
    assert reviewed.assignments[1]["PreviousCultivationIDs"] == [
        old[0].assignments[1]["Cultivation"]
    ]
    _persist(rows, (reviewed,))
    assert plan_plate_condition_cultivations(rows, ("p1",), settings=target)[0].assignments == (
        reviewed.assignments
    )
    for row in rows:
        saved_plate_condition_identity(row, row)
    assert [row["concentration"] for row in rows] == ["0.00390625", "0.001953125"]


def test_additional_matching_fields_change_requires_explicit_review() -> None:
    rows = [
        _row("p1", "A1", custom_json='{"oxygen":"aerobic"}'),
        _row("p1", "A2", custom_json='{"oxygen":"anaerobic"}'),
    ]
    _persist(rows, _plan(rows, "p1"))
    target = RegistrySettings("ST", "MP96A", condition_fields=("oxygen",))
    with pytest.raises(DomainValidationError, match="additional condition fields"):
        plan_plate_condition_cultivations(rows, ("p1",), settings=target)
    (reviewed,) = plan_plate_condition_cultivations(
        rows, ("p1",), settings=replace(target, reassign_changed_conditions=True)
    )
    assert len({a["CultivationConditionNumber"] for a in reviewed.assignments}) == 2
    _persist(rows, (reviewed,))
    for row in rows:
        saved_plate_condition_identity(row, row)


def _plan(rows: list[dict[str, object]], *plates: str) -> tuple[RegistryPlatePlan, ...]:
    return plan_plate_condition_cultivations(rows, plates, settings=SETTINGS)


def _persist(rows: list[dict[str, object]], plans: tuple[RegistryPlatePlan, ...]) -> None:
    for plan in plans:
        for row in rows:
            if row["plate_id"] != plan.plate_id:
                continue
            plate_custom = json.loads(str(row["plate_custom_json"]))
            plate_custom["cultivation_registry"] = plan.registry
            row["plate_custom_json"] = json.dumps(plate_custom)
            assignment = next(a for a in plan.assignments if a["Well"] == row["position"])
            custom = json.loads(str(row["custom_json"]))
            custom.update({key: value for key, value in assignment.items() if key != "Well"})
            if "CultivationConcentrationDecimalPlaces" in assignment:
                custom.pop("CultivationConcentrationSignificantFigures", None)
            elif "CultivationConcentrationSignificantFigures" in assignment:
                custom.pop("CultivationConcentrationDecimalPlaces", None)
            row["custom_json"] = json.dumps(custom)


def test_well_order_grouping_range_internal_only_and_multistrain() -> None:
    rows = [
        _row("p1", "B1", concentration="1", strain="MG1655"),
        _row("p1", "A3", concentration="2", strain="K12"),
        _row("p1", "A2", concentration="0.100", concentration_unit="uM"),
        _row("p1", "A1", concentration="0.104"),
        _row("p1", "H12", is_blank=1, strain=""),
        _row("p1", "H11", strain=""),
    ]
    before = deepcopy(rows)
    (plan,) = _plan(rows, "p1")
    assert rows == before
    assert [a["Well"] for a in plan.assignments] == ["A1", "A2", "A3", "B1", "H11", "H12"]
    a1, a2, a3, b1, missing, blank = plan.assignments
    assert a1["Cultivation"] == "ST-EXP-MG1655-MP96A0101R1"
    assert a2["Cultivation"] == "ST-EXP-MG1655-MP96A0101R2"
    assert a3["Cultivation"] == "ST-EXP-K12-MP96A0102R1"
    assert b1["Cultivation"] == "ST-EXP-MG1655-MP96A0103R1"
    assert a1["CultivationExperiment"] == "ST-EXP-MG1655-MP96A[0101,0103]"
    assert a3["CultivationExperiment"] == "ST-EXP-K12-MP96A[0102]"
    assert a1["CultivationReplicate"] == a1["TechnicalReplicate"] == 1
    assert a1["BiologicalReplicateGroup"] == "0101"
    assert a1["LocalReplicate"] == 7
    assert a1["CultivationNumberingScheme"] == SCHEME
    assert a1["CultivationIDPattern"] == PLATE_CONDITION_PATTERN
    assert missing["InternalCultivationID"] == "uuid:p1:H11"
    assert missing["Local_Cultivation_ID"] == "EXP01-H11"
    assert blank["CultivationPlateNumber"] == "01"
    assert "Cultivation" not in blank and "Cultivation" not in missing
    assert len(plan.warnings) == 1 and "Missing strain in wells H11" in plan.warnings[0]
    assert plan.registry["description"] == "Keep me"


def test_contiguous_range_and_chronology_reserve_deleted_and_over_99() -> None:
    rows = [_row(f"p{i}", "A1") for i in range(1, 101)]
    rows[0]["deleted_at"] = "2026-02-01"
    # Dates outside January are parsed as unknown and sorted by plate ID.
    for i, row in enumerate(rows, 1):
        row["experiment_date"] = f"2026-{(i - 1) // 28 + 1:02d}-{(i - 1) % 28 + 1:02d}"
        row["created_at"] = row["experiment_date"]
    (plan,) = _plan(rows, "p100")
    assert plan.plate_number == "100"
    assert plan.assignments[0]["CultivationRun"] == "10001"
    contiguous = [_row("p1", "A1", concentration=str(i)) for i in (1, 2, 3)]
    for i, row in enumerate(contiguous):
        row["position"] = f"A{i + 1}"
        row["well_id"] = f"uuid:{i}"
    (plan,) = _plan(contiguous, "p1")
    assert plan.assignments[0]["CultivationExperiment"] == "ST-EXP-MG1655-MP96A[0101-0103]"


def test_reexport_reuses_identity_and_new_wells_append_groups_and_replicates() -> None:
    rows = [_row("p1", "A1"), _row("p1", "A2", concentration="2")]
    (first,) = _plan(rows, "p1")
    _persist(rows, (first,))
    assert _plan(rows, "p1")[0].assignments == first.assignments
    rows.extend([_row("p1", "A3"), _row("p1", "A4", concentration="3")])
    (next_plan,) = _plan(rows, "p1")
    assert [a["CultivationConditionNumber"] for a in next_plan.assignments] == [
        "01",
        "02",
        "01",
        "03",
    ]
    assert [a["CultivationReplicate"] for a in next_plan.assignments] == [1, 1, 2, 1]
    _persist(rows, (next_plan,))
    original = deepcopy(rows)
    rows[0]["replicate"] = 93
    assert (
        saved_plate_condition_identity(rows[0], rows[0])["Cultivation"]
        == first.assignments[0]["Cultivation"]
    )
    assert _plan(rows, "p1")[0].assignments[0]["LocalReplicate"] == 7
    rows[:] = original


def test_new_registry_matches_two_decimal_places_without_changing_raw_doses() -> None:
    doses = ("384", "0.185", "0.1875", "0.19", "0.004")
    rows = [_row("p1", f"A{i}", concentration=dose) for i, dose in enumerate(doses, 1)]
    (plan,) = _plan(rows, "p1")
    assert [a["CultivationConditionNumber"] for a in plan.assignments] == [
        "01",
        "02",
        "02",
        "02",
        "03",
    ]
    assert plan.registry["CultivationConcentrationDecimalPlaces"] == 2
    assert "CultivationConcentrationSignificantFigures" not in plan.registry
    assert [row["concentration"] for row in rows] == list(doses)


def test_saved_significant_figure_ids_upgrade_only_when_groups_are_unchanged() -> None:
    legacy = RegistrySettings("ST", "MP96A", 2)
    rows = [_row("p1", "A1", concentration="384"), _row("p1", "A2", concentration="0.1875")]
    old = plan_plate_condition_cultivations(rows, ("p1",), settings=legacy)
    _persist(rows, old)
    assert (
        saved_plate_condition_identity(rows[0], rows[0])["Cultivation"]
        == old[0].assignments[0]["Cultivation"]
    )
    preview = _plan(rows, "p1")
    assert "updated to decimal-place" in preview[0].notices[0]
    assert [a["Cultivation"] for a in preview[0].assignments] == [
        a["Cultivation"] for a in old[0].assignments
    ]
    assert (
        preview[0].assignments[0]["CultivationConditionKey"]
        != old[0].assignments[0]["CultivationConditionKey"]
    )
    _persist(rows, preview)
    assert (
        saved_plate_condition_identity(rows[0], rows[0])["Cultivation"]
        == old[0].assignments[0]["Cultivation"]
    )
    assert _plan(rows, "p1")[0].assignments == preview[0].assignments


def test_saved_significant_figure_group_split_requires_reviewed_identity_generation() -> None:
    rows = [_row("p1", "A1", concentration="384"), _row("p1", "A2", concentration="383")]
    old = plan_plate_condition_cultivations(
        rows, ("p1",), settings=RegistrySettings("ST", "MP96A", 2)
    )
    _persist(rows, old)
    assert (
        old[0].assignments[0]["CultivationConditionNumber"]
        == old[0].assignments[1]["CultivationConditionNumber"]
    )
    with pytest.raises(DomainValidationError, match="changes saved condition groups"):
        _plan(rows, "p1")
    reassigned = plan_plate_condition_cultivations(
        rows,
        ("p1",),
        settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
    )[0]
    assert [a["CultivationConditionNumber"] for a in reassigned.assignments] == ["01", "02"]
    assert reassigned.assignments[1]["PreviousCultivationIDs"] == [
        old[0].assignments[1]["Cultivation"]
    ]
    assert len({a["Cultivation"] for a in reassigned.assignments}) == 2
    assert (
        plan_plate_condition_cultivations(
            rows, ("p1",), settings=RegistrySettings("ST", "MP96A", 2)
        )[0].assignments
        == old[0].assignments
    )


def test_reviewed_group_merge_never_reuses_another_wells_old_id() -> None:
    rows = [
        _row("p1", "A1", concentration="0.004"),
        _row("p1", "A2", concentration="0.003"),
        _row("p1", "A3", concentration="0.004"),
    ]
    old = plan_plate_condition_cultivations(
        rows, ("p1",), settings=RegistrySettings("ST", "MP96A", 2)
    )
    _persist(rows, old)
    planned = plan_plate_condition_cultivations(
        rows,
        ("p1",),
        settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
    )[0]
    assert len({a["CultivationConditionNumber"] for a in planned.assignments}) == 1
    assert len({a["Cultivation"] for a in planned.assignments}) == 3
    old_owner = {a["Cultivation"]: a["InternalCultivationID"] for a in old[0].assignments}
    assert all(
        a["Cultivation"] not in old_owner
        or old_owner[a["Cultivation"]] == a["InternalCultivationID"]
        for a in planned.assignments
    )
    assert planned.registry["RetiredCultivationConditionNumbers"] == ["02"]
    _persist(rows, (planned,))
    added = _row("p1", "A4", concentration="0.005", plate_custom_json=rows[0]["plate_custom_json"])
    rows.append(added)
    after = _plan(rows, "p1")[0]
    assert after.assignments[-1]["CultivationConditionNumber"] == "03"
    assert after.assignments[-1]["Cultivation"] not in old_owner


def test_new_well_skips_historical_replicate_gap_after_reviewed_split() -> None:
    rows = [
        _row("p1", "A1", concentration="384"),
        _row("p1", "A2", concentration="383"),
        _row("p1", "A3", concentration="384"),
    ]
    old = plan_plate_condition_cultivations(
        rows, ("p1",), settings=RegistrySettings("ST", "MP96A", 2)
    )
    _persist(rows, old)
    revised = plan_plate_condition_cultivations(
        rows,
        ("p1",),
        settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
    )[0]
    assert [a["CultivationReplicate"] for a in revised.assignments] == [1, 1, 3]
    _persist(rows, (revised,))
    rows.append(
        _row("p1", "A4", concentration="384", plate_custom_json=rows[0]["plate_custom_json"])
    )
    added = _plan(rows, "p1")[0].assignments[-1]
    assert added["CultivationConditionNumber"] == "01"
    assert added["CultivationReplicate"] == 4
    assert added["Cultivation"] != old[0].assignments[1]["Cultivation"]


def test_saved_changed_conditions_or_rules_are_rejected() -> None:
    rows = [_row("p1", "A1")]
    _persist(rows, _plan(rows, "p1"))
    rows[0]["concentration"] = "3"
    with pytest.raises(DomainValidationError, match="fingerprint"):
        _plan(rows, "p1")
    rows[0]["concentration"] = "0.10"
    with pytest.raises(DomainValidationError, match="rules"):
        plan_plate_condition_cultivations(
            rows, ("p1",), settings=RegistrySettings("ST", "MP96A", 3)
        )
    with pytest.raises(DomainValidationError, match="team/system"):
        plan_plate_condition_cultivations(rows, ("p1",), settings=RegistrySettings("NEW", "MP96A"))


@pytest.mark.parametrize(
    "field", ["Cultivation", "CultivationRun", "InternalCultivationID", "TechnicalReplicate"]
)
def test_saved_validator_rejects_inconsistent_parts(field: str) -> None:
    rows = [_row("p1", "A1")]
    _persist(rows, _plan(rows, "p1"))
    custom = json.loads(str(rows[0]["custom_json"]))
    custom[field] = "wrong"
    rows[0]["custom_json"] = json.dumps(custom)
    with pytest.raises(DomainValidationError, match="inconsistent"):
        saved_plate_condition_identity(rows[0], rows[0])


def test_reject_conflicting_saved_reservations_and_blank_transition() -> None:
    rows = [_row("p1", "A1"), _row("p2", "A1")]
    plans = _plan(rows, "p1", "p2")
    _persist(rows, plans)
    plate_custom = json.loads(str(rows[1]["plate_custom_json"]))
    plate_custom["cultivation_registry"]["CultivationPlateNumber"] = "01"
    rows[1]["plate_custom_json"] = json.dumps(plate_custom)
    with pytest.raises(DomainValidationError):
        _plan(rows, "p1")
    _persist(rows, (plans[1],))
    rows[0]["is_blank"] = 1
    with pytest.raises(DomainValidationError, match="blank"):
        _plan(rows, "p1")


def test_legacy_replacement_tracks_history_without_changing_input() -> None:
    rows = [_row("p1", "A1", custom_json='{"Cultivation":"OLD","LocalReplicate":"old"}')]
    (plan,) = _plan(rows, "p1")
    assert plan.assignments[0]["PreviousCultivationIDs"] == ["OLD"]
    assert plan.assignments[0]["LocalReplicate"] == "old"
    assert rows[0]["custom_json"] == '{"Cultivation":"OLD","LocalReplicate":"old"}'


def test_all_blank_without_codes_still_gets_internal_and_local_ids() -> None:
    rows = [_row("p1", "A1", strain="", is_blank=1)]
    (plan,) = plan_plate_condition_cultivations(rows, ("p1",), settings=RegistrySettings())
    assert plan.assignments == (
        {
            "Well": "A1",
            "InternalCultivationID": "uuid:p1:A1",
            "Local_Cultivation_ID": "EXP01-A01",
            "CultivationPlateNumber": "01",
        },
    )
    assert "Team_Code" not in plan.registry and "CultivationSystemCode" not in plan.registry


def test_subselection_keeps_plate_numbers_and_inactive_group_reservation() -> None:
    rows = [_row("p1", "A1"), _row("p2", "A1"), _row("p2", "A2", concentration="2")]
    _persist(rows, _plan(rows, "p2"))
    rows[1]["deleted_at"] = rows[2]["deleted_at"] = "2026-03-01"
    rows[1]["concentration"] = "999"  # inactive historical row still reserves 02
    rows.append(_row("p3", "A3", concentration="3"))
    (plan,) = _plan(rows, "p3")
    assert plan.plate_number == "03"
    assert _plan(rows, "p1")[0].plate_number == "01"
    with pytest.raises(DomainValidationError, match="Deleted"):
        _plan(rows, "p2")


def test_legacy_id_on_another_well_blocks_new_id_collision() -> None:
    rows = [
        _row("p1", "A1"),
        _row("p2", "A1", custom_json='{"Cultivation":"ST-EXP-MG1655-MP96A0101R1"}'),
    ]
    with pytest.raises(DomainValidationError, match="collides"):
        _plan(rows, "p1")


def test_missing_strain_clears_old_external_and_preserves_history() -> None:
    rows = [_row("p1", "A1", strain="", custom_json='{"Cultivation":"OLD"}')]
    (plan,) = _plan(rows, "p1")
    assert plan.assignments[0]["Cultivation"] == ""
    assert plan.assignments[0]["PreviousCultivationIDs"] == ["OLD"]


def test_ninety_six_unique_conditions_use_all_group_slots() -> None:
    rows = [
        _row("p1", f"{chr(ord('A') + row)}{column}", concentration=str(row * 12 + column))
        for row in range(8)
        for column in range(1, 13)
    ]
    (plan,) = _plan(rows, "p1")
    assert len(plan.assignments) == 96
    assert plan.assignments[0]["CultivationConditionNumber"] == "01"
    assert plan.assignments[-1]["CultivationConditionNumber"] == "96"


@pytest.mark.parametrize(
    "field",
    [
        "InternalCultivationID",
        "Local_Cultivation_ID",
        "CultivationNumberingScheme",
        "CultivationPlateNumber",
        "CultivationConditionNumber",
        "TechnicalReplicate",
        "BiologicalReplicateGroup",
        "CultivationConcentrationSignificantFigures",
        "CultivationExperiment",
        "PreviousCultivationIDs",
    ],
)
@pytest.mark.parametrize("transform", [str, str.swapcase])
def test_generated_field_cannot_be_a_condition_even_on_blank_plate(
    field: str, transform: Callable[[str], str]
) -> None:
    rows = [_row("p1", "A1", strain="", is_blank=1)]
    original = deepcopy(rows)
    settings = RegistrySettings(condition_fields=(f" {transform(field)} ",))
    with pytest.raises(DomainValidationError, match="reserved"):
        plan_plate_condition_cultivations(rows, ("p1",), settings=settings)
    assert rows == original


def test_public_condition_field_normalization_matches_saved_key_rules() -> None:
    assert normalize_cultivation_condition_fields((" oxygen ", "pH", "oxygen", "")) == (
        "oxygen",
        "pH",
    )
    with pytest.raises(DomainValidationError, match="reserved"):
        normalize_cultivation_condition_fields(("tEcHnIcAlRePlIcAtE",))


def test_former_plate_local_label_keeps_cultivation_and_experiment_numbers() -> None:
    rows = [_row("p1", "A1")]
    (original,) = _plan(rows, "p1")
    _persist(rows, (original,))
    custom = json.loads(str(rows[0]["custom_json"]))
    custom["Local_Cultivation_ID"] = "P01-A01"
    rows[0]["custom_json"] = json.dumps(custom)
    identity = saved_plate_condition_identity(rows[0], rows[0])
    assert identity["Cultivation"] == original.assignments[0]["Cultivation"]
    (updated,) = _plan(rows, "p1")
    assert updated.plate_number == original.plate_number
    assert updated.assignments == original.assignments
    assert updated.assignments[0]["Local_Cultivation_ID"] == "EXP01-A01"


@pytest.mark.parametrize(
    ("original", "code"),
    [
        ("acrB MG", "acrB_MG"),
        ("acrB  MG", "acrB_MG"),
        ("ΔacrB MG", "dacrB_MG"),
        ("δacrB MG", "dacrB_MG"),
        ("K-12 ΔacrB", "K_12_dacrB"),
        ("1-2", "1_2"),
        ("11_J3", "11_J3"),
    ],
)
def test_strain_code_normalization_survives_save_repreview_and_ranges(
    original: str, code: str
) -> None:
    rows = [_row("p1", "A1", strain=original), _row("p1", "A2", strain=original)]
    before = deepcopy(rows)
    (plan,) = _plan(rows, "p1")
    assert rows == before
    assert plan.assignments[0]["Cultivation"] == f"ST-EXP-{code}-MP96A0101R1"
    assert plan.assignments[1]["Cultivation"] == f"ST-EXP-{code}-MP96A0101R2"
    assert plan.assignments[0]["CultivationExperiment"] == f"ST-EXP-{code}-MP96A[0101]"
    if original != code:
        assert any(repr(original) in warning and repr(code) in warning for warning in plan.notices)
    _persist(rows, (plan,))
    assert _plan(rows, "p1")[0].assignments == plan.assignments
    assert (
        saved_plate_condition_identity(rows[0], rows[0])["Cultivation"]
        == (plan.assignments[0]["Cultivation"])
    )
    assert rows[0]["strain"] == original
    # Strain-code normalization must not hide a change to scientific metadata.
    rows[0]["strain"] = original + " changed"
    with pytest.raises(DomainValidationError):
        _plan(rows, "p1")


def test_invalid_strain_error_identifies_experiment_well_and_label() -> None:
    with pytest.raises(DomainValidationError, match=r"experiment 01, well A1") as error:
        _plan([_row("p1", "A1", strain="acrB\x00MG")], "p1")
    assert "acrB" in str(error.value) and "nonprinting" in str(error.value)


def test_checkerboard_aliases_and_zero_are_in_condition_identity() -> None:
    rows = [
        _row("p1", "A1", custom_json='{"Drug 2":"B","Drug 2 concentration":0,"unit_2":"µM"}'),
        _row("p1", "A2", condition_custom_json='{"treatment_2":"B","conc_2":0,"unit_2":"uM"}'),
        _row("p1", "B1", custom_json='{"Treatment 2":"B","Concentration 2":1,"unit_2":"uM"}'),
        _row("p1", "B2", custom_json='{"Treatment 2":"B","Concentration 2":2,"unit_2":"uM"}'),
    ]
    (plan,) = _plan(rows, "p1")
    assert [a["CultivationConditionNumber"] for a in plan.assignments] == ["01", "01", "02", "03"]
    assert [a["CultivationReplicate"] for a in plan.assignments] == [1, 2, 1, 1]
    for assignment in plan.assignments:
        assert len(json.loads(str(assignment["CultivationConditionKey"]))["treatments"]) == 2


def test_previously_unrecognized_drug_requires_review_to_change_saved_groups() -> None:
    rows = [_row("p1", "A1"), _row("p1", "A2")]
    (old,) = _plan(rows, "p1")
    _persist(rows, (old,))
    for row in rows:
        custom = json.loads(str(row["custom_json"]))
        row["custom_json"] = json.dumps({**custom, "2nd drug": "B", "Concentration 2": 0})
    with pytest.raises(DomainValidationError, match="absent from the saved"):
        saved_plate_condition_identity(rows[0], rows[0])
    (unchanged_ids,) = _plan(rows, "p1")
    assert [a["Cultivation"] for a in unchanged_ids.assignments] == [
        a["Cultivation"] for a in old.assignments
    ]
    changed = json.loads(str(rows[1]["custom_json"]))
    rows[1]["custom_json"] = json.dumps({**changed, "Concentration 2": 2})
    with pytest.raises(DomainValidationError, match="changes saved condition groups"):
        _plan(rows, "p1")
    settings = RegistrySettings("ST", "MP96A", reassign_changed_conditions=True)
    (reviewed,) = plan_plate_condition_cultivations(rows, ("p1",), settings=settings)
    assert reviewed.assignments[1]["PreviousCultivationIDs"] == [old.assignments[1]["Cultivation"]]
    _persist(rows, (reviewed,))
    assert (
        saved_plate_condition_identity(rows[1], rows[1])["Cultivation"]
        == reviewed.assignments[1]["Cultivation"]
    )
    rows[1]["medium"] = "changed medium"
    with pytest.raises(DomainValidationError, match="fingerprint"):
        _plan(rows, "p1")
    before = deepcopy(rows)
    (corrected,) = plan_plate_condition_cultivations(rows, ("p1",), settings=settings)
    assert rows == before
    assert (
        corrected.assignments[1]["CultivationConditionKey"]
        != (reviewed.assignments[1]["CultivationConditionKey"])
    )
    _persist(rows, (corrected,))
    saved_plate_condition_identity(rows[1], rows[1])


@pytest.mark.parametrize("dose_header", ["Concentration 2", "conc_2"])
def test_partial_legacy_second_drug_fingerprint_can_gain_a_previously_missing_dose(
    dose_header: str,
) -> None:
    row = _row("p1", "A1", custom_json='{"treatment_2":"drug B","unit_2":"uM"}')
    (old,) = _plan([row], "p1")
    _persist([row], (old,))
    custom = json.loads(str(row["custom_json"]))
    row["custom_json"] = json.dumps({**custom, dose_header: 0})
    (updated,) = _plan([row], "p1")
    assert updated.assignments[0]["Cultivation"] == old.assignments[0]["Cultivation"]
    _persist([row], (updated,))
    saved_plate_condition_identity(row, row)
    stored = json.loads(str(row["custom_json"]))
    for changed in ({dose_header: 10}, {"treatment_2": "changed agent"}):
        row["custom_json"] = json.dumps({**stored, **changed})
        with pytest.raises(DomainValidationError, match="fingerprint changed"):
            _plan([row], "p1")


@pytest.mark.parametrize(
    "field",
    [
        "InternalCultivationID",
        "TechnicalReplicate",
        "CultivationRun",
        "Cultivation",
        "Local_Cultivation_ID",
    ],
)
def test_inconsistent_saved_component_requires_explicit_reviewed_repair(field: str) -> None:
    rows = [_row("p1", "A10"), _row("p1", "A11")]
    (original,) = _plan(rows, "p1")
    _persist(rows, (original,))
    custom = json.loads(str(rows[0]["custom_json"]))
    custom[field] = "incorrect saved component"
    rows[0]["custom_json"] = json.dumps(custom)
    before = deepcopy(rows)
    with pytest.raises(DomainValidationError) as caught:
        _plan(rows, "p1")
    message = str(caught.value)
    assert "01" in message and "A10" in message and field in message
    assert "incorrect saved component" in message
    assert "expected" in message.lower()
    assert "reassign" in message.lower()
    (repaired,) = plan_plate_condition_cultivations(
        rows, ("p1",), settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True)
    )
    assert rows == before
    assert repaired.plate_number == original.plate_number
    assert repaired.assignments[1]["Cultivation"] == original.assignments[1]["Cultivation"]
    assert repaired.assignments[0]["InternalCultivationID"] == rows[0]["well_id"]
    if field == "Cultivation":
        assert repaired.assignments[0]["PreviousCultivationIDs"] == ["incorrect saved component"]
    _persist(rows, (repaired,))
    for row in rows:
        saved_plate_condition_identity(row, row)
    assert _plan(rows, "p1")[0].assignments == repaired.assignments


@pytest.mark.parametrize("value", [123, {"bad": "value"}, ["invalid", "identity"]])
def test_reviewed_repair_rejects_nontext_cultivation_without_invalid_history(value: object) -> None:
    rows = [_row("p1", "A10")]
    _persist(rows, _plan(rows, "p1"))
    custom = json.loads(str(rows[0]["custom_json"]))
    rows[0]["custom_json"] = json.dumps({**custom, "Cultivation": value})
    before = deepcopy(rows)
    with pytest.raises(DomainValidationError) as caught:
        plan_plate_condition_cultivations(
            rows,
            ("p1",),
            settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
        )
    message = str(caught.value)
    assert "Cultivation" in message and "A10" in message
    assert repr(value) in message
    assert "expected" in message.lower() and "text" in message.lower()
    assert rows == before


def test_reviewed_repair_retires_duplicate_column_ten_and_eleven_ids_for_both_owners() -> None:
    rows = [_row("p1", f"A{column}") for column in (9, 10, 11, 12)]
    (original,) = _plan(rows, "p1")
    _persist(rows, (original,))
    duplicate = str(original.assignments[1]["Cultivation"])
    # A copied identity includes incorrect redundant internal/local components too.
    rows[2]["custom_json"] = rows[1]["custom_json"]
    before = deepcopy(rows)
    with pytest.raises(DomainValidationError):
        _plan(rows, "p1")
    (repaired,) = plan_plate_condition_cultivations(
        rows, ("p1",), settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True)
    )
    assert rows == before
    assert len({item["Cultivation"] for item in repaired.assignments}) == 4
    assert duplicate not in {item["Cultivation"] for item in repaired.assignments}
    for index in (1, 2):
        assert duplicate in repaired.assignments[index]["PreviousCultivationIDs"]
        assert repaired.assignments[index]["InternalCultivationID"] == rows[index]["well_id"]
    for index in (0, 3):
        assert (
            repaired.assignments[index]["Cultivation"] == original.assignments[index]["Cultivation"]
        )
    _persist(rows, (repaired,))
    assert _plan(rows, "p1")[0].assignments == repaired.assignments
    for row in rows:
        saved_plate_condition_identity(row, row)


@pytest.mark.parametrize("field", ["CultivationPlateNumber", "CultivationConditionNumber"])
def test_reviewed_repair_does_not_guess_malformed_primary_numbers(field: str) -> None:
    rows = [_row("p1", "A10")]
    _persist(rows, _plan(rows, "p1"))
    custom = json.loads(str(rows[0]["custom_json"]))
    custom[field] = "unknown"
    rows[0]["custom_json"] = json.dumps(custom)
    before = deepcopy(rows)
    with pytest.raises(DomainValidationError):
        plan_plate_condition_cultivations(
            rows,
            ("p1",),
            settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
        )
    assert rows == before


def test_reviewed_repair_does_not_ignore_unselected_plate_corruption() -> None:
    rows = [_row("p1", "A1"), _row("p2", "A10")]
    _persist(rows, _plan(rows, "p1", "p2"))
    custom = json.loads(str(rows[1]["custom_json"]))
    rows[1]["custom_json"] = json.dumps({**custom, "TechnicalReplicate": "wrong"})
    with pytest.raises(DomainValidationError):
        plan_plate_condition_cultivations(
            rows,
            ("p1",),
            settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("CultivationPlateNumber", "02"),
        ("Team_Code", "NEW"),
        ("CultivationConditionFields", ["oxygen"]),
        ("CultivationConcentrationDecimalPlaces", 3),
    ],
)
def test_reviewed_repair_preserves_shared_plate_number_and_matching_rules(
    field: str, value: object
) -> None:
    rows = [_row("p1", "A10")]
    _persist(rows, _plan(rows, "p1"))
    custom = json.loads(str(rows[0]["custom_json"]))
    rows[0]["custom_json"] = json.dumps({**custom, field: value})
    before = deepcopy(rows)
    with pytest.raises(DomainValidationError):
        plan_plate_condition_cultivations(
            rows,
            ("p1",),
            settings=RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
        )
    assert rows == before


def test_duplicate_ids_across_plates_require_every_owner_selected_for_repair() -> None:
    rows = [_row("p1", "A10"), _row("p2", "A11")]
    _persist(rows, _plan(rows, "p1", "p2"))
    duplicate = json.loads(str(rows[0]["custom_json"]))["Cultivation"]
    custom = json.loads(str(rows[1]["custom_json"]))
    rows[1]["custom_json"] = json.dumps({**custom, "Cultivation": duplicate})
    settings = RegistrySettings("ST", "MP96A", reassign_changed_conditions=True)
    with pytest.raises(DomainValidationError):
        plan_plate_condition_cultivations(rows, ("p2",), settings=settings)
    repaired = plan_plate_condition_cultivations(rows, ("p1", "p2"), settings=settings)
    assert [plan.plate_number for plan in repaired] == ["01", "02"]
    assert duplicate not in {plan.assignments[0]["Cultivation"] for plan in repaired}
    assert all(duplicate in plan.assignments[0]["PreviousCultivationIDs"] for plan in repaired)
    _persist(rows, repaired)
    assert [plan.assignments for plan in _plan(rows, "p1", "p2")] == [
        plan.assignments for plan in repaired
    ]
