"""Pure planning and validation of persistent, plate-scoped cultivation identities."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime
from itertools import pairwise

from plate_reader.domain.common import DomainIssue, DomainValidationError, IssueCode, WellPosition
from plate_reader.domain.growth.cultivation import normalize_cultivation_strain
from plate_reader.domain.growth.cultivation_conditions import (
    condition_json_object,
    cultivation_condition_key,
    extends_secondary_treatments,
    normalize_cultivation_condition_fields,
    validate_concentration_decimal_places,
    validate_concentration_matching,
    validate_concentration_precision,
)

SCHEME = "plate_condition_v1"
PLATE_CONDITION_PATTERN = "{team}-EXP-{strain}-{system}{plate}{condition}R{replicate}"
_TEAM = re.compile(r"[A-Za-z0-9]+\Z")
_SYSTEM = re.compile(r"[A-Za-z](?:[A-Za-z0-9]*[A-Za-z])?\Z")
_NUMBER = re.compile(r"[0-9]+\Z")


@dataclass(frozen=True)
class RegistrySettings:
    team_code: str = ""
    system_code: str = ""
    concentration_significant_figures: int | None = None
    condition_fields: tuple[str, ...] = ()
    concentration_decimal_places: int | None = 2
    concentration_exact: bool = False
    reassign_changed_conditions: bool = False


@dataclass(frozen=True)
class RegistryPlatePlan:
    plate_id: str
    plate_number: str
    registry: dict[str, object]
    assignments: tuple[dict[str, object], ...]
    warnings: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()
    reassignments: tuple[tuple[str, str, str], ...] = ()


def plan_plate_condition_cultivations(
    rows: Sequence[Mapping[str, object]],
    plate_ids: tuple[str, ...],
    *,
    settings: RegistrySettings,
) -> tuple[RegistryPlatePlan, ...]:
    """Plan the entire library before returning selected plates; never mutate input.

    A saved plate number belongs to one plate forever, including soft-deleted
    plates. Saved well identities own their condition and replicate slots even if
    a well subsequently becomes inactive. A preview cannot act as a correction.
    """

    requested_decimal, requested_significant = _requested_precision(settings)
    if not isinstance(settings.reassign_changed_conditions, bool):
        raise _error("Reassign changed conditions must be a boolean")
    requested_fields = _fields(settings.condition_fields)
    if (
        not plate_ids
        or len(set(plate_ids)) != len(plate_ids)
        or any(not _text(p) for p in plate_ids)
    ):
        raise _error("Select distinct nonempty growth plate IDs")
    selected = set(plate_ids)
    by_plate: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    positions: set[tuple[str, str]] = set()
    identities: set[str] = set()
    for row in rows:
        plate_id = _text(row.get("plate_id"))
        well_id = _text(row.get("well_id"))
        if not plate_id or not well_id:
            raise _error("Growth well projection requires plate_id and stable well_id")
        position = _position(row.get("position"))
        if (plate_id, position) in positions or well_id in identities:
            raise _error("Duplicate physical growth well or internal identity", plate_id=plate_id)
        positions.add((plate_id, position))
        identities.add(well_id)
        by_plate[plate_id].append(row)
    if not selected <= by_plate.keys():
        raise _error("Selected Growth plate is missing from the library projection")
    if any(any(_text(row.get("deleted_at")) for row in by_plate[p]) for p in selected):
        raise _error("Deleted Growth plates cannot receive new cultivation identities")

    plate_reservations: dict[int, str] = {}
    saved_numbers: dict[str, int] = {}
    saved_ids: dict[str, set[str]] = defaultdict(set)
    historical_ids: dict[str, set[str]] = defaultdict(set)
    active_other_ids: dict[str, set[str]] = defaultdict(set)
    repair_reasons: dict[str, list[str]] = defaultdict(list)
    rows_by_well = {_text(row.get("well_id")): row for row in rows}
    added_treatment_plates: set[str] = set()
    group_reservations: dict[str, dict[int, str]] = defaultdict(dict)
    replicate_reservations: dict[tuple[str, int], dict[int, str]] = defaultdict(dict)
    for plate_id, plate_rows in by_plate.items():
        registry = _registry(plate_rows[0])
        registry_scheme = registry.get("scheme")
        if registry_scheme == SCHEME:
            reserved_number = _plate_number(registry.get("CultivationPlateNumber"))
            saved_numbers[plate_id] = reserved_number
        for row in plate_rows:
            custom = condition_json_object(row.get("custom_json"))
            well_id = _text(row.get("well_id"))
            old_id = _text(custom.get("Cultivation"))
            history = custom.get("PreviousCultivationIDs", [])
            if not isinstance(history, list) or any(not isinstance(item, str) for item in history):
                raise _error("PreviousCultivationIDs must be a list of IDs", well=well_id)
            for historical_id in history:
                if historical_id.strip():
                    historical_ids[historical_id.strip()].add(well_id)
            if custom.get("CultivationNumberingScheme") != SCHEME:
                if old_id:
                    active_other_ids[old_id].add(well_id)
                continue
            repairs = (
                repair_reasons[plate_id]
                if plate_id in selected and settings.reassign_changed_conditions
                else None
            )
            identity, added_treatments = _saved_identity(
                row, row, validate_current=plate_id in selected, repairs=repairs
            )
            if added_treatments:
                added_treatment_plates.add(plate_id)
            reserved_number = _plate_number(identity["CultivationPlateNumber"])
            if plate_id in saved_numbers and saved_numbers[plate_id] != reserved_number:
                raise _error("Saved plate and well cultivation numbers disagree", plate_id=plate_id)
            saved_numbers[plate_id] = reserved_number
            group = _group_number(identity["CultivationConditionNumber"])
            key = _text(identity["CultivationConditionKey"])
            previous = group_reservations[plate_id].get(group)
            if previous is not None and previous != key:
                _review_or_raise(
                    _identity_error(
                        row,
                        row,
                        "CultivationConditionKey",
                        key,
                        previous,
                        reason="Saved condition number belongs to different conditions",
                    ),
                    repairs,
                )
            group_reservations[plate_id][group] = key
            replicate = identity["CultivationReplicate"]
            assert isinstance(replicate, int)
            owner = replicate_reservations[(plate_id, group)].get(replicate)
            if owner is not None and owner != well_id:
                _review_or_raise(
                    _error(
                        f"Duplicate saved technical replicate R{replicate} for condition "
                        f"{_number(group)}: {_well_description(rows_by_well[owner])} and "
                        f"{_well_description(row)}. {_repair_action()}",
                        plate_id=plate_id,
                        well=well_id,
                    ),
                    repairs,
                )
            replicate_reservations[(plate_id, group)][replicate] = well_id
            saved_ids[old_id].add(well_id)
    # An ambiguous ID must be retired for every owner. Keeping it on one well
    # would collide with the other well's history on the next preview/export.
    for cultivation, owners in saved_ids.items():
        other_owners = owners | active_other_ids.get(cultivation, set())
        if len(other_owners) < 2:
            continue
        owner_plates = {_text(rows_by_well[owner].get("plate_id")) for owner in other_owners}
        error = _error(
            f"Duplicate saved cultivation ID {cultivation!r}: "
            + "; ".join(_well_description(rows_by_well[owner]) for owner in sorted(other_owners))
            + ". Select all affected experiments. "
            + _repair_action(),
            cultivation=cultivation,
        )
        if not settings.reassign_changed_conditions or not owner_plates <= selected:
            raise error
        for owner_plate in owner_plates:
            repair_reasons[owner_plate].append(str(error))
    for plate_id, saved_number in saved_numbers.items():
        previous_owner = plate_reservations.get(saved_number)
        if previous_owner is not None and previous_owner != plate_id:
            raise _error("Cultivation plate number is reserved by two plates", number=saved_number)
        plate_reservations[saved_number] = plate_id
    next_plate = 1
    for plate_id in sorted(by_plate, key=lambda p: _chronology(by_plate[p][0], p)):
        if plate_id not in saved_numbers:
            while next_plate in plate_reservations:
                next_plate += 1
            saved_numbers[plate_id] = next_plate
            plate_reservations[next_plate] = plate_id
            next_plate += 1

    plans: dict[str, RegistryPlatePlan] = {}
    for plate_id in plate_ids:
        plate_rows = sorted(by_plate[plate_id], key=lambda r: _well_order(r.get("position")))
        old_registry = _registry(plate_rows[0])
        existing = old_registry.get("scheme") == SCHEME
        number = _number(saved_numbers[plate_id])
        saved_decimal, saved_significant = (
            _stored_precision(old_registry) if existing else (None, None)
        )
        precision_upgrade = (
            existing
            and "CultivationConcentrationDecimalPlaces" not in old_registry
            and requested_significant is None
        )
        saved_fields = (
            _fields(old_registry.get("CultivationConditionFields"))
            if existing
            else requested_fields
        )
        rules_changed = existing and (
            (saved_decimal, saved_significant) != (requested_decimal, requested_significant)
            or saved_fields != requested_fields
        )
        if (
            rules_changed
            and not settings.reassign_changed_conditions
            and not (precision_upgrade and saved_fields == requested_fields)
        ):
            raise _error(
                f"{_well_description(plate_rows[0])}: saved cultivation matching rules "
                f"use {_rule_description(saved_decimal, saved_significant, saved_fields)}; "
                "requested "
                f"{_rule_description(requested_decimal, requested_significant, requested_fields)}. "
                f"{_repair_action()} Stored concentrations will not be changed.",
                plate_id=plate_id,
            )
        decimal, significant = requested_decimal, requested_significant
        fields = requested_fields
        precision_metadata = _precision_metadata(decimal, significant)
        scope = _text(old_registry.get("CultivationReplicateScope"))
        eligible = any(
            not _blank(row.get("is_blank")) and _text(row.get("strain")) for row in plate_rows
        )
        team = _resolved_code(settings.team_code, old_registry, plate_rows, "Team_Code", _TEAM)
        system = _resolved_code(
            settings.system_code, old_registry, plate_rows, "CultivationSystemCode", _SYSTEM
        )
        if eligible and (not team or not system):
            raise _error("Eligible cultivations require team and system codes", plate_id=plate_id)
        has_saved_well = any(
            condition_json_object(row.get("custom_json")).get("CultivationNumberingScheme")
            == SCHEME
            for row in plate_rows
        )
        if (
            existing
            and has_saved_well
            and (
                team != _text(old_registry.get("Team_Code"))
                or system != _text(old_registry.get("CultivationSystemCode"))
            )
        ):
            raise _error("Saved cultivation team/system cannot be changed", plate_id=plate_id)

        groups = group_reservations[plate_id].copy()
        retired_groups = _retired_groups(old_registry.get("RetiredCultivationConditionNumbers"))
        if retired_groups & groups.keys():
            raise _error(
                "Retired cultivation condition number is still assigned", plate_id=plate_id
            )
        reassigning = bool(repair_reasons[plate_id])
        treatment_upgrade = plate_id in added_treatment_plates
        upgrading = precision_upgrade or rules_changed or treatment_upgrade
        if upgrading or reassigning:
            target_rule = (
                "saved identity repair"
                if reassigning
                else "additional treatment"
                if treatment_upgrade
                else "significant-figure"
                if significant is not None
                else "exact"
                if decimal is None
                else "decimal-place"
            )
            # Permit an explicit reviewed metadata migration only when each saved
            # group maps bijectively to one group under the requested rule.
            old_to_new: dict[int, str] = {}
            new_to_old: dict[str, int] = {}
            for row in plate_rows:
                custom = condition_json_object(row.get("custom_json"))
                if custom.get("CultivationNumberingScheme") != SCHEME:
                    continue
                group = _group_number(custom["CultivationConditionNumber"])
                new_key = cultivation_condition_key(
                    row,
                    row,
                    _text(old_registry.get("CultivationReplicateScope")),
                    fields,
                    normalize_units=True,
                    concentration_decimal_places=decimal,
                    concentration_significant_figures=significant,
                )
                if (group in old_to_new and old_to_new[group] != new_key) or (
                    new_key in new_to_old and new_to_old[new_key] != group
                ):
                    if not settings.reassign_changed_conditions:
                        raise _error(
                            f"{target_rule.capitalize()} matching changes saved condition groups; "
                            "select "
                            "'Reassign changed or inconsistent cultivation IDs', then preview "
                            "and save the reviewed IDs",
                            plate_id=plate_id,
                        )
                    reassigning = True
                old_to_new[group] = new_key
                new_to_old[new_key] = group
            if reassigning:
                # Keep an old group number with its first encountered new key.
                # Retire all other old numbers, so changed IDs cannot later be
                # assigned to an unrelated well.
                old_numbers = set(groups) | retired_groups
                groups = {}
                key_to_reserved: dict[str, int] = {}
                for row in plate_rows:
                    custom = condition_json_object(row.get("custom_json"))
                    if custom.get("CultivationNumberingScheme") != SCHEME:
                        continue
                    key = cultivation_condition_key(
                        row,
                        row,
                        _text(old_registry.get("CultivationReplicateScope")),
                        fields,
                        normalize_units=True,
                        concentration_decimal_places=decimal,
                        concentration_significant_figures=significant,
                    )
                    if key in key_to_reserved:
                        continue
                    old_group = _group_number(custom["CultivationConditionNumber"])
                    if old_group not in groups and old_group not in retired_groups:
                        group = old_group
                    else:
                        group = next(
                            (i for i in range(1, 97) if i not in old_numbers and i not in groups),
                            0,
                        )
                    if not group:
                        raise _error("A plate cannot have more than 96 cultivation conditions")
                    key_to_reserved[key] = group
                    groups[group] = key
                retired_groups = old_numbers - set(groups)
                for group in old_numbers:
                    replicate_reservations[(plate_id, group)] = {}
            else:
                groups.update(old_to_new)
        key_to_group = {key: group for group, key in groups.items()}
        if len(key_to_group) != len(groups):
            raise _error(
                "One condition is assigned multiple saved group numbers", plate_id=plate_id
            )
        assignments: list[dict[str, object]] = []
        reassignments: list[tuple[str, str, str]] = []
        warnings: list[str] = list(dict.fromkeys(repair_reasons[plate_id]))
        missing_strain_positions: list[str] = []
        notices: list[str] = []
        if treatment_upgrade and not reassigning:
            notices.append(
                "Saving will include the additional treatments in the condition "
                "fingerprints. Existing cultivation IDs are preserved."
            )
        elif (precision_upgrade or rules_changed) and not reassigning:
            notices.append(
                f"Saved condition fingerprints will be updated to {target_rule} "
                "matching; experiment, condition, replicate, and external IDs remain unchanged."
            )
        if rules_changed:
            notices.append(
                "Saving changes the matching rule from "
                f"{_rule_description(saved_decimal, saved_significant, saved_fields)} to "
                f"{_rule_description(decimal, significant, fields)}. "
                "Stored concentrations and raw measurements remain unchanged."
            )
        if reassigning:
            notices.append(
                f"{target_rule.capitalize()} matching changes condition groups. "
                "Review every changed "
                "cultivation ID before saving; previous IDs will be retained in history."
            )
        strain_aliases: dict[str, str] = {}
        for row in plate_rows:
            custom = condition_json_object(row.get("custom_json"))
            pos = _position(row.get("position"))
            well_id = _text(row.get("well_id"))
            assignment: dict[str, object] = {
                "Well": pos,
                "InternalCultivationID": well_id,
                "Local_Cultivation_ID": f"EXP{number}-{pos[0]}{int(pos[1:]):02d}",
                "CultivationPlateNumber": number,
            }
            previous_ids = custom.get("PreviousCultivationIDs")
            if isinstance(previous_ids, list) and previous_ids:
                assignment["PreviousCultivationIDs"] = list(previous_ids)
            was_saved = custom.get("CultivationNumberingScheme") == SCHEME
            saved = was_saved and not reassigning
            is_blank = _blank(row.get("is_blank"))
            strain = _text(row.get("strain"))
            if is_blank or not strain:
                if was_saved:
                    raise _error("Saved cultivation became blank or lost its strain", well=well_id)
                if not is_blank:
                    missing_strain_positions.append(pos)
                old_id = _text(custom.get("Cultivation"))
                if old_id:
                    history = custom.get("PreviousCultivationIDs", [])
                    if not isinstance(history, list) or any(
                        not isinstance(value, str) for value in history
                    ):
                        raise _error("PreviousCultivationIDs must be a list of IDs")
                    assignment["Cultivation"] = ""
                    assignment["PreviousCultivationIDs"] = list(dict.fromkeys([*history, old_id]))
                assignments.append(assignment)
                continue
            original_strain = strain
            strain = _strain_component(strain, location=f"experiment {number}, well {pos}")
            if strain != original_strain:
                strain_aliases[original_strain] = strain
            key = cultivation_condition_key(
                row,
                row,
                scope,
                fields,
                normalize_units=True,
                concentration_significant_figures=significant,
                concentration_decimal_places=decimal,
            )
            if saved:
                if not upgrading and key != custom["CultivationConditionKey"]:
                    raise _error("Saved cultivation conditions changed", well=well_id)
                group = _group_number(custom["CultivationConditionNumber"])
                rep = _positive_int(custom.get("CultivationReplicate"), "technical replicate")
            else:
                group = key_to_group.get(key, 0)
                if not group:
                    reserved_old = (
                        set(group_reservations[plate_id]) if reassigning else set()
                    ) | retired_groups
                    group = next(
                        (i for i in range(1, 97) if i not in groups and i not in reserved_old), 0
                    )
                    if not group:
                        raise _error(
                            "A plate cannot have more than 96 cultivation conditions",
                            plate_id=plate_id,
                        )
                    groups[group] = key
                    key_to_group[key] = group
                occupied = replicate_reservations[(plate_id, group)]
                rep = 1
                while True:
                    candidate_id = _external(team, strain, system, f"{number}{_number(group)}", rep)
                    owners = saved_ids.get(candidate_id, set()) | active_other_ids.get(
                        candidate_id, set()
                    )
                    if (
                        rep not in occupied
                        and (not reassigning or not owners - {well_id})
                        and not historical_ids.get(candidate_id, set()) - {well_id}
                    ):
                        break
                    rep += 1
                occupied[rep] = well_id
            condition = _number(group)
            run = f"{number}{condition}"
            cultivation = _external(team, strain, system, run, rep)
            conflicting = (
                saved_ids.get(cultivation, set()) | active_other_ids.get(cultivation, set())
            ) - {well_id}
            if conflicting:
                raise _error(
                    "Cultivation ID collides with another saved ID", cultivation=cultivation
                )
            if historical_ids.get(cultivation, set()) - {well_id}:
                raise _error(
                    "Cultivation ID collides with another well's previous ID",
                    cultivation=cultivation,
                )
            saved_ids[cultivation].add(well_id)
            assignment.update(
                {
                    "Cultivation": cultivation,
                    "CultivationNumberingScheme": SCHEME,
                    "CultivationPlateNumber": number,
                    "CultivationConditionNumber": condition,
                    "CultivationRun": run,
                    "CultivationExperimentCode": number,
                    "CultivationIDPattern": PLATE_CONDITION_PATTERN,
                    "CultivationReplicateMode": "plate_condition",
                    "CultivationReplicate": rep,
                    "TechnicalReplicate": rep,
                    "BiologicalReplicateGroup": run,
                    "Team_Code": team,
                    "CultivationSystemCode": system,
                    "CultivationConditionKey": key,
                    "CultivationConditionFields": list(fields),
                    "CultivationReplicateScope": scope,
                    "LocalReplicate": custom.get("LocalReplicate", row.get("replicate")),
                }
            )
            assignment.update(precision_metadata)
            if (
                not saved
                and _text(custom.get("Cultivation"))
                and custom["Cultivation"] != cultivation
            ):
                if was_saved:
                    reassignments.append((pos, str(custom["Cultivation"]), cultivation))
                history = custom.get("PreviousCultivationIDs", [])
                if not isinstance(history, list) or any(
                    not isinstance(value, str) for value in history
                ):
                    raise _error("PreviousCultivationIDs must be a list of IDs")
                assignment["PreviousCultivationIDs"] = list(
                    dict.fromkeys([*history, custom["Cultivation"]])
                )
            assignments.append(assignment)
        for original, code in strain_aliases.items():
            notices.append(
                f"Strain {original!r} uses {code!r} in cultivation IDs; "
                "original strain metadata is unchanged"
            )
        if missing_strain_positions:
            warnings.append(
                f"Missing strain in wells {', '.join(missing_strain_positions)}; "
                "add strain names in Layout, then preview and save IDs again. "
                "These wells retain internal IDs and data, but have no external cultivation ID."
            )
        _set_ranges(assignments)
        registry = dict(old_registry)
        registry.update(
            {
                "scheme": SCHEME,
                "CultivationNumberingScheme": SCHEME,
                "CultivationPlateNumber": number,
                "CultivationIDPattern": PLATE_CONDITION_PATTERN,
                "CultivationExperimentCode": number,
                "CultivationConditionFields": list(fields),
                "CultivationReplicateScope": scope,
                "CultivationExperiment": "; ".join(
                    dict.fromkeys(
                        str(a["CultivationExperiment"])
                        for a in assignments
                        if "CultivationExperiment" in a
                    )
                ),
            }
        )
        registry.update(precision_metadata)
        if retired_groups:
            registry["RetiredCultivationConditionNumbers"] = [
                _number(group) for group in sorted(retired_groups)
            ]
        if "CultivationConcentrationDecimalPlaces" in precision_metadata:
            registry.pop("CultivationConcentrationSignificantFigures", None)
        else:
            registry.pop("CultivationConcentrationDecimalPlaces", None)
        if team:
            registry["Team_Code"] = team
        if system:
            registry["CultivationSystemCode"] = system
        plans[plate_id] = RegistryPlatePlan(
            plate_id,
            number,
            registry,
            tuple(assignments),
            tuple(warnings),
            tuple(notices),
            tuple(reassignments),
        )
    return tuple(plans[plate_id] for plate_id in plate_ids)


def saved_plate_condition_identity(
    well: Mapping[str, object], metadata: Mapping[str, object]
) -> dict[str, object]:
    """Validate the saved ID and fingerprint against the current physical well."""

    identity, added_treatments = read_saved_cultivation_for_export(well, metadata)
    if added_treatments:
        raise _error("Additional treatments are absent from the saved cultivation condition")
    return identity


def read_saved_cultivation_for_export(
    well: Mapping[str, object], metadata: Mapping[str, object]
) -> tuple[dict[str, object], bool]:
    """Return the saved identity and whether it omits current secondary treatment details.

    Added details can be reported alongside a historical ID. Changes to any
    previously recorded condition still invalidate that ID.
    """
    return _saved_identity(well, metadata, validate_current=True)


def _saved_identity(
    well: Mapping[str, object],
    metadata: Mapping[str, object],
    *,
    validate_current: bool,
    repairs: list[str] | None = None,
) -> tuple[dict[str, object], bool]:
    """Reservation reads validate components even when an inactive well was edited."""

    custom = condition_json_object(well.get("custom_json"))
    if custom.get("CultivationNumberingScheme") != SCHEME:
        raise _error("Well has no saved plate-condition cultivation identity")
    registry = _registry(metadata)
    number = _number(_plate_number(custom.get("CultivationPlateNumber")))
    condition = _number(_group_number(custom.get("CultivationConditionNumber")))
    rep = _positive_int(custom.get("CultivationReplicate"), "technical replicate")
    team = _validated_component(custom.get("Team_Code"), _TEAM, "team")
    system = _validated_component(custom.get("CultivationSystemCode"), _SYSTEM, "system")
    if validate_current and _blank(well.get("is_blank")):
        raise _error("Saved cultivation is now marked blank")
    run = f"{number}{condition}"
    saved_cultivation = custom.get("Cultivation")
    if saved_cultivation is not None and not isinstance(saved_cultivation, str):
        raise _identity_error(
            well,
            metadata,
            "Cultivation",
            saved_cultivation,
            "a text ID or an empty value",
            repairable=False,
        )
    expected = re.fullmatch(
        rf"{re.escape(team)}-EXP-(.+)-"
        rf"{re.escape(system + run)}R{rep}",
        saved_cultivation if isinstance(saved_cultivation, str) else "",
    )
    if expected is None and not validate_current:
        raise _identity_error(
            well,
            metadata,
            "Cultivation",
            saved_cultivation,
            f"{team}-EXP-<strain>-{system}{run}R{rep}",
        )
    strain = _strain_component(
        well.get("strain") if validate_current else expected[1] if expected else "",
        location=f"experiment {number}, well {_text(well.get('position'))}",
    )
    required: dict[str, object] = {
        "InternalCultivationID": _text(well.get("well_id")),
        "CultivationNumberingScheme": SCHEME,
        "CultivationPlateNumber": number,
        "CultivationConditionNumber": condition,
        "CultivationRun": run,
        "CultivationExperimentCode": number,
        "CultivationIDPattern": PLATE_CONDITION_PATTERN,
        "CultivationReplicateMode": "plate_condition",
        "CultivationReplicate": rep,
        "TechnicalReplicate": rep,
        "BiologicalReplicateGroup": run,
        "Team_Code": team,
        "CultivationSystemCode": system,
        "Cultivation": _external(team, strain, system, run, rep),
    }
    if not required["InternalCultivationID"]:
        raise _error("Saved cultivation requires stable well_id")
    for field, value in required.items():
        if custom.get(field) != value:
            _review_or_raise(
                _identity_error(well, metadata, field, custom.get(field), value), repairs
            )
    position = _position(well.get("position"))
    # Accept the former generated label when reading existing assignments.
    if custom.get("Local_Cultivation_ID") not in (
        f"EXP{number}-{position[0]}{int(position[1:]):02d}",
        f"P{number}-{position[0]}{int(position[1:]):02d}",
    ):
        _review_or_raise(
            _identity_error(
                well,
                metadata,
                "Local_Cultivation_ID",
                custom.get("Local_Cultivation_ID"),
                f"EXP{number}-{position[0]}{int(position[1:]):02d}",
                reason="Saved local cultivation position is inconsistent",
            ),
            repairs,
        )
    fields = _fields(custom.get("CultivationConditionFields"))
    decimal, significant = _stored_precision(custom)
    scope = _text(custom.get("CultivationReplicateScope"))
    key = custom.get("CultivationConditionKey")
    if not isinstance(key, str) or not key:
        raise _identity_error(
            well,
            metadata,
            "CultivationConditionKey",
            key,
            "a saved condition fingerprint",
            reason="Saved cultivation condition fingerprint is missing",
            repairable=False,
        )
    added_treatments = False
    if validate_current:
        current_key = cultivation_condition_key(
            well,
            metadata,
            scope,
            fields,
            normalize_units=True,
            concentration_significant_figures=significant,
            concentration_decimal_places=decimal,
        )
        if current_key != key:
            # A legacy fingerprint may describe just the primary agent. Permit
            # a newly recognized slot alongside that identity only
            # if all previously recorded conditions still match.
            added_treatments = extends_secondary_treatments(
                well, key, current_key, significant_figures=significant, decimal_places=decimal
            )
            if not added_treatments:
                _review_or_raise(
                    _identity_error(
                        well,
                        metadata,
                        "CultivationConditionKey",
                        key,
                        current_key,
                        reason="Saved cultivation condition fingerprint changed",
                    ),
                    repairs,
                )
    if validate_current and registry.get("scheme") == SCHEME:
        shared = {
            "CultivationPlateNumber": number,
            "CultivationIDPattern": PLATE_CONDITION_PATTERN,
            "CultivationExperimentCode": number,
            "CultivationConditionFields": list(fields),
            "CultivationReplicateScope": scope,
            "Team_Code": team,
            "CultivationSystemCode": system,
        }
        for field, value in shared.items():
            if registry.get(field) != value:
                raise _identity_error(
                    well,
                    metadata,
                    field,
                    custom.get(field),
                    registry.get(field),
                    reason="Saved plate and well cultivation rules disagree",
                    repairable=False,
                )
        if _stored_precision(registry) != (decimal, significant):
            raise _identity_error(
                well,
                metadata,
                "concentration matching (decimal places, significant figures)",
                (decimal, significant),
                _stored_precision(registry),
                reason="Saved plate and well cultivation rules disagree",
                repairable=False,
            )
    return {
        **required,
        "Local_Cultivation_ID": custom.get("Local_Cultivation_ID", ""),
        "CultivationConditionKey": key,
        "CultivationConditionFields": list(fields),
        **_precision_metadata(decimal, significant),
        "CultivationReplicateScope": scope,
        "CultivationExperiment": custom.get("CultivationExperiment", ""),
    }, added_treatments


def _well_description(
    well: Mapping[str, object], metadata: Mapping[str, object] | None = None
) -> str:
    source = metadata if metadata is not None else well
    name = _text(source.get("experiment_name")) or _text(source.get("plate_id"))
    date_text = _text(source.get("experiment_date"))
    return (
        f"Experiment {name!r} ({date_text or 'date unavailable'}), "
        f"well {_text(well.get('position'))}"
    )


def _repair_action() -> str:
    return (
        "In Growth Data Export, enable 'Reassign changed or inconsistent cultivation IDs', "
        "preview the replacements, then save cultivation IDs. Preview alone changes nothing."
    )


def _identity_error(
    well: Mapping[str, object],
    metadata: Mapping[str, object],
    field: str,
    saved: object,
    expected: object,
    *,
    reason: str = "Saved cultivation identity has inconsistent component",
    repairable: bool = True,
) -> DomainValidationError:
    action = (
        _repair_action()
        if repairable
        else (
            "Automatic reassignment cannot safely infer this stored component or rule. "
            "Check this experiment's cultivation metadata against its last valid export; "
            "restore the matching saved rules before previewing again."
        )
    )
    return _error(
        f"{_well_description(well, metadata)}: {reason}. "
        f"Field {field}: saved {saved!r}; expected {expected!r}. {action}",
        plate_id=metadata.get("plate_id", ""),
        well=well.get("position", ""),
        field=field,
        saved=saved,
        expected=expected,
    )


def _review_or_raise(error: DomainValidationError, repairs: list[str] | None) -> None:
    if repairs is None:
        raise error
    repairs.append(str(error))


def _assigned_strain(assignment: Mapping[str, object]) -> str:
    """Read between known components; strain names may themselves contain hyphens."""

    prefix = f"{assignment['Team_Code']}-EXP-"
    suffix = (
        f"-{assignment['CultivationSystemCode']}{assignment['CultivationRun']}"
        f"R{assignment['CultivationReplicate']}"
    )
    return str(assignment["Cultivation"])[len(prefix) : -len(suffix)]


def _strain_component(value: object, *, location: str) -> str:
    """Use underscores for spaces/hyphens and d for delta; retain original metadata."""

    return normalize_cultivation_strain(value, location=location)


def _set_ranges(assignments: list[dict[str, object]]) -> None:
    runs: dict[str, set[str]] = defaultdict(set)
    for assignment in assignments:
        if assignment.get("Cultivation"):
            strain = _assigned_strain(assignment)
            runs[strain].add(str(assignment["CultivationRun"]))
    for assignment in assignments:
        if not assignment.get("Cultivation"):
            continue
        strain = _assigned_strain(assignment)
        ordered = sorted(runs[strain], key=lambda number: (int(number), number))
        contiguous = len(ordered) > 1 and all(
            int(after[-2:]) == int(before[-2:]) + 1 for before, after in pairwise(ordered)
        )
        expression = f"{ordered[0]}-{ordered[-1]}" if contiguous else ",".join(ordered)
        assignment["CultivationExperiment"] = (
            f"{assignment['Team_Code']}-EXP-{strain}-{assignment['CultivationSystemCode']}"
            f"[{expression}]"
        )


def _registry(row: Mapping[str, object]) -> dict[str, object]:
    plate = condition_json_object(row.get("plate_custom_json"))
    return condition_json_object(plate.get("cultivation_registry"))


def _fields(value: object) -> tuple[str, ...]:
    if isinstance(value, tuple | list):
        return normalize_cultivation_condition_fields(tuple(value))
    raise _error("CultivationConditionFields must be a list of names")


def _precision(value: object) -> int | None:
    validate_concentration_precision(value)  # type: ignore[arg-type]
    return value  # type: ignore[return-value]


def _requested_precision(settings: RegistrySettings) -> tuple[int | None, int | None]:
    if not isinstance(settings.concentration_exact, bool):
        raise _error("Concentration exact mode must be a boolean")
    if settings.concentration_exact:
        if settings.concentration_significant_figures is not None:
            raise _error("Exact concentration matching cannot also specify significant figures")
        return None, None
    # The third positional argument is the historical significant-figure API.
    # Its explicit use takes precedence over the new default of two decimal places.
    if settings.concentration_significant_figures is not None:
        return None, _precision(settings.concentration_significant_figures)
    validate_concentration_decimal_places(settings.concentration_decimal_places)
    return settings.concentration_decimal_places, None


def _stored_precision(source: Mapping[str, object]) -> tuple[int | None, int | None]:
    if "CultivationConcentrationDecimalPlaces" in source:
        decimal = source["CultivationConcentrationDecimalPlaces"]
        validate_concentration_decimal_places(decimal)  # type: ignore[arg-type]
        return decimal, None  # type: ignore[return-value]
    return None, _precision(source.get("CultivationConcentrationSignificantFigures"))


def _precision_metadata(decimal: int | None, significant: int | None) -> dict[str, object]:
    validate_concentration_matching(significant, decimal)
    return (
        {"CultivationConcentrationDecimalPlaces": decimal}
        if significant is None
        else {"CultivationConcentrationSignificantFigures": significant}
    )


def _rule_description(decimal: int | None, significant: int | None, fields: tuple[str, ...]) -> str:
    precision = (
        f"{significant} significant figures"
        if significant is not None
        else f"{decimal} decimal places"
        if decimal is not None
        else "exact concentrations"
    )
    return f"{precision}; additional condition fields: {', '.join(fields) or 'none'}"


def _resolved_code(
    requested: str,
    registry: Mapping[str, object],
    rows: Sequence[Mapping[str, object]],
    field: str,
    pattern: re.Pattern[str],
) -> str:
    values = {
        value
        for row in rows
        if (value := _text(condition_json_object(row.get("custom_json")).get(field)))
    }
    shared = _text(registry.get(field))
    value = _text(requested) or shared or (next(iter(values)) if len(values) == 1 else "")
    return _validated_component(value, pattern, field) if value else ""


def _validated_component(value: object, pattern: re.Pattern[str], field: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise _error("Invalid or missing cultivation ID component", field=field)
    return value


def _external(team: str, strain: str, system: str, run: str, replicate: int) -> str:
    return f"{team}-EXP-{strain}-{system}{run}R{replicate}"


def _number(value: int) -> str:
    return str(value).zfill(2)


def _plate_number(value: object) -> int:
    if not isinstance(value, str) or _NUMBER.fullmatch(value) is None or len(value) < 2:
        raise _error("Saved cultivation plate number must be decimal with at least two digits")
    number = int(value)
    if number < 1 or value != _number(number):
        raise _error("Saved cultivation plate number is not canonical or positive")
    return number


def _group_number(value: object) -> int:
    number = _plate_number(value)
    if number > 96:
        raise _error("Saved cultivation condition must be between 01 and 96")
    return number


def _retired_groups(value: object) -> set[int]:
    if value is None:
        return set()
    if not isinstance(value, list):
        raise _error("Retired cultivation condition numbers must be a list")
    numbers = {_group_number(item) for item in value}
    if len(numbers) != len(value):
        raise _error("Retired cultivation condition numbers contain duplicates")
    return numbers


def _positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _error("Saved cultivation number must be a positive integer", field=field)
    return value


def _position(value: object) -> str:
    if not isinstance(value, str):
        raise _error("Growth well has invalid position")
    return WellPosition.parse(value).label


def _well_order(value: object) -> tuple[int, int]:
    position = _position(value)
    return (ord(position[0]) - ord("A"), int(position[1:]))


def _blank(value: object) -> bool:
    return value in (True, 1, "1")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else "" if value is None else str(value).strip()


def _chronology(row: Mapping[str, object], plate_id: str) -> tuple[str, str, str]:
    raw = _text(row.get("experiment_date"))
    try:
        dated = date.fromisoformat(raw[:10]).isoformat()
    except ValueError:
        dated = "9999-12-31"
    created = _text(row.get("created_at"))
    with suppress(ValueError):
        created = datetime.fromisoformat(created.replace("Z", "+00:00")).isoformat()
    return dated, created, plate_id


def _error(message: str, **context: object) -> DomainValidationError:
    return DomainValidationError(DomainIssue.error(IssueCode.INVALID_VALUE, message, **context))
