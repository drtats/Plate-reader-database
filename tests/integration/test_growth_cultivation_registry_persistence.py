"""Real-database checks for metadata-only plate/condition ID persistence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from plate_reader.application.contracts import Actor, ImportGrowthRun, PlateId, Role, UserId
from plate_reader.application.services.authorization import AuthorizationError
from plate_reader.application.services.growth_cultivation_registry import (
    PreviewGrowthCultivationRegistryService,
    SaveGrowthCultivationRegistryService,
    StaleGrowthCultivationRegistryError,
)
from plate_reader.application.services.growth_import import ImportGrowthRunService
from plate_reader.domain.common import DomainValidationError
from plate_reader.domain.growth import GROWTH_NORMALIZATION_VERSION
from plate_reader.domain.growth.cultivation_registry import (
    RegistrySettings,
    saved_plate_condition_identity,
)
from plate_reader.infrastructure.database import (
    DatabaseBackend,
    DatabaseConfig,
    SqlPlateReaderRepository,
    connect_database,
)

ROOT = Path(__file__).resolve().parents[2]
GROWTH_CSV = (ROOT / "tests/fixtures/growth/with_time.csv").read_text(encoding="utf-8")
LABEL_CSV = (ROOT / "tests/fixtures/growth/labels.csv").read_text(encoding="utf-8")
EDITOR = Actor(UserId("editor-id"), "editor@example.invalid", Role.EDITOR)
VIEWER = Actor(UserId("editor-id"), "editor@example.invalid", Role.VIEWER)
SETTINGS = RegistrySettings(team_code="ST", system_code="MP96A")


@pytest.fixture(params=tuple(DatabaseBackend), ids=lambda backend: backend.value)
def repository(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[SqlPlateReaderRepository]:
    backend: DatabaseBackend = request.param
    connection = connect_database(
        DatabaseConfig(tmp_path / f"registry-{backend.value}.sqlite", backend, ROOT / "migrations")
    )
    try:
        yield SqlPlateReaderRepository(connection)
    finally:
        connection.close()


def _import_plate(repository: SqlPlateReaderRepository, name: str = "Plate 1") -> PlateId:
    csv_text = GROWTH_CSV if name == "Plate 1" else GROWTH_CSV + "\n"
    result = ImportGrowthRunService(repository).execute(
        ImportGrowthRun(
            actor=EDITOR,
            source_name=f"{name}.csv",
            source_sha256=hashlib.sha256(csv_text.encode()).hexdigest(),
            parser_version=GROWTH_NORMALIZATION_VERSION,
            experiment_name=name,
            plate_name=name,
            experiment_date=date(2026, 1, 2),
        ),
        csv_text,
        label_csv_text=LABEL_CSV,
    )
    with repository.transaction():
        repository.update_well_layout(
            result.plate_id,
            [
                {
                    "position": position,
                    "strain": "MG1655",
                    "medium": "M9",
                    "treatment": "drug",
                    "concentration": 1.0,
                    "concentration_unit": "uM",
                }
                for position in ("A1", "A2")
            ],
        )
    return result.plate_id


def _well_custom(repository: SqlPlateReaderRepository, plate_id: PlateId, position: str) -> dict:
    row = repository.connection.execute(
        "SELECT custom_json FROM wells WHERE plate_id = ? AND position = ?", (plate_id, position)
    ).fetchone()
    assert row is not None
    return json.loads(row[0])


def _counts(repository: SqlPlateReaderRepository) -> tuple[int, int]:
    return tuple(
        int(repository.connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        for table in ("growth_measurements", "analysis_revisions")
    )  # type: ignore[return-value]


def _registry_state(repository: SqlPlateReaderRepository, plate_id: PlateId) -> tuple:
    """Capture persisted registry state without loading measurements."""
    return (
        repository.growth_cultivation_metadata((plate_id,)),
        _well_custom(repository, plate_id, "A1"),
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0],
        _counts(repository),
    )


@pytest.mark.parametrize(
    "plate_ids, message",
    [
        ((), "Select between 1 and 500 Growth plates"),
        (("",), "Growth plate IDs must be non-empty strings"),
        (("missing", "missing"), "Growth plate IDs must be unique"),
        (("missing",) * 501, "Select between 1 and 500 Growth plates"),
    ],
)
def test_preview_rejects_invalid_selection_without_writes(
    repository: SqlPlateReaderRepository, plate_ids: tuple[str, ...], message: str
) -> None:
    plate_id = _import_plate(repository)
    before = _registry_state(repository, plate_id)
    with pytest.raises(DomainValidationError, match=message):
        PreviewGrowthCultivationRegistryService(repository).execute(EDITOR, plate_ids, SETTINGS)
    assert _registry_state(repository, plate_id) == before


def test_preview_rejects_invalid_settings_and_missing_plate_without_writes(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    before = _registry_state(repository, plate_id)
    with pytest.raises(DomainValidationError, match="Invalid cultivation registry settings"):
        PreviewGrowthCultivationRegistryService(repository).execute(
            EDITOR,
            (plate_id,),
            "invalid settings",  # type: ignore[arg-type]
        )
    with pytest.raises(LookupError, match="Active Growth plates not found: missing"):
        PreviewGrowthCultivationRegistryService(repository).execute(
            EDITOR, (plate_id, PlateId("missing")), SETTINGS
        )
    assert _registry_state(repository, plate_id) == before


def test_save_rejects_deleted_plate_after_preview_without_partial_writes(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    current = repository.growth_cultivation_metadata((plate_id,))[0]
    with repository.transaction():
        repository.update_plate_metadata(
            plate_id,
            str(current["updated_at"]),
            {"deleted_at": "2026-09-14T00:00:00Z", "deleted_by": str(EDITOR.user_id)},
        )
    before = (
        _well_custom(repository, plate_id, "A1"),
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0],
        _counts(repository),
    )
    with pytest.raises(LookupError, match="Active Growth plates not found"):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert (
        _well_custom(repository, plate_id, "A1"),
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0],
        _counts(repository),
    ) == before


def test_save_rejects_invalid_preview_without_writes(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    before = _registry_state(repository, plate_id)
    with pytest.raises(DomainValidationError, match="Save requires a cultivation registry preview"):
        SaveGrowthCultivationRegistryService(repository).execute(
            EDITOR,
            object(),  # type: ignore[arg-type]
        )
    assert _registry_state(repository, plate_id) == before


def test_duplicate_legacy_ids_elsewhere_in_library_block_save_without_writes(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    other_id = _import_plate(repository, "Plate 2")
    with repository.transaction():
        repository.update_well_layout(
            other_id,
            [
                {"position": position, "custom_json": {"Cultivation": "LEGACY-DUPLICATE"}}
                for position in ("B1", "B2")
            ],
        )
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    before = _registry_state(repository, plate_id)
    with pytest.raises(DomainValidationError, match="Duplicate saved cultivation ID in library"):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert _registry_state(repository, plate_id) == before


def test_conflicting_legacy_id_on_another_plate_blocks_preview_without_writes(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    other_id = _import_plate(repository, "Plate 2")
    initial = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    proposed_id = next(
        assignment["Cultivation"]
        for assignment in initial.plates[0].assignments
        if assignment["Well"] == "A1"
    )
    with repository.transaction():
        repository.update_well_layout(
            other_id,
            [{"position": "B1", "custom_json": {"Cultivation": proposed_id}}],
        )
    before = _registry_state(repository, plate_id)
    with pytest.raises(DomainValidationError, match="collides with another saved ID"):
        PreviewGrowthCultivationRegistryService(repository).execute(EDITOR, (plate_id,), SETTINGS)
    assert _registry_state(repository, plate_id) == before


def test_inactive_stored_user_cannot_preview_or_save(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    with repository.transaction():
        repository.upsert_user(
            {
                "user_id": EDITOR.user_id,
                "email": EDITOR.email,
                "display_name": "Inactive Editor",
                "role": "editor",
                "is_active": False,
            }
        )
    before = _registry_state(repository, plate_id)
    with pytest.raises(AuthorizationError, match="inactive"):
        PreviewGrowthCultivationRegistryService(repository).execute(EDITOR, (plate_id,), SETTINGS)
    with pytest.raises(AuthorizationError, match="inactive"):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert _registry_state(repository, plate_id) == before


def test_preview_is_metadata_only_and_save_preserves_raw_and_all_internal_ids(
    repository: SqlPlateReaderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    plate_id = _import_plate(repository)
    raw_counts = _counts(repository)

    def forbidden_load(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("raw plate snapshot was loaded")

    monkeypatch.setattr(repository, "load_plate", forbidden_load)
    monkeypatch.setattr(repository, "stream_growth_measurements", forbidden_load)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        VIEWER, (plate_id,), SETTINGS
    )
    assert preview.plates[0].plate_number == "01"
    assert not _well_custom(repository, plate_id, "A1").get("Cultivation")

    changed = SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert changed == (plate_id,)
    a1 = _well_custom(repository, plate_id, "A1")
    a2 = _well_custom(repository, plate_id, "A2")
    assert a1["Cultivation"].startswith("ST-EXP-MG1655-MP96A0101R")
    assert a2["Cultivation"].startswith("ST-EXP-MG1655-MP96A0101R")
    assert a1["Cultivation"] != a2["Cultivation"]
    assert a1["InternalCultivationID"] != a2["InternalCultivationID"]
    assert a1["Local_Cultivation_ID"] == "EXP01-A01"
    assert _well_custom(repository, plate_id, "B1")["InternalCultivationID"]
    assert _counts(repository) == raw_counts
    assert _well_custom(repository, plate_id, "B1").get("Cultivation") in (None, "")

    provenance_count = repository.connection.execute(
        "SELECT count(*) FROM provenance_events"
    ).fetchone()[0]
    new_preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    assert SaveGrowthCultivationRegistryService(repository).execute(EDITOR, new_preview) == ()
    assert (
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0]
        == provenance_count
    )


def test_save_rejects_stale_condition_and_viewer_without_writes(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    with pytest.raises(AuthorizationError):
        SaveGrowthCultivationRegistryService(repository).execute(VIEWER, preview)
    with repository.transaction():
        repository.update_well_layout(plate_id, [{"position": "A2", "medium": "LB"}])
    before = repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0]
    with pytest.raises(StaleGrowthCultivationRegistryError):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert _well_custom(repository, plate_id, "A1").get("Cultivation") is None
    assert (
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0]
        == before
    )


def test_stored_viewer_role_blocks_editor_actor(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    with repository.transaction():
        repository.upsert_user(
            {
                "user_id": EDITOR.user_id,
                "email": EDITOR.email,
                "display_name": "Stored Viewer",
                "role": "viewer",
                "is_active": True,
            }
        )
    with pytest.raises(AuthorizationError):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert _well_custom(repository, plate_id, "A1").get("Cultivation") is None


def test_mid_save_failure_rolls_back_plate_and_wells(
    repository: SqlPlateReaderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    plate_id = _import_plate(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    before = repository.growth_cultivation_metadata((plate_id,))[0]
    provenance_count = repository.connection.execute(
        "SELECT count(*) FROM provenance_events"
    ).fetchone()[0]

    def fail_after_plate(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("well update failed")

    monkeypatch.setattr(repository, "update_well_layout", fail_after_plate)
    with pytest.raises(RuntimeError, match="well update failed"):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    after = repository.growth_cultivation_metadata((plate_id,))[0]
    assert after["updated_at"] == before["updated_at"]
    assert after["plate_custom_json"] == before["plate_custom_json"]
    assert _well_custom(repository, plate_id, "A1").get("Cultivation") is None
    assert (
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0]
        == provenance_count
    )


def test_legacy_id_history_and_unrelated_metadata_survive_save(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    current = repository.growth_cultivation_metadata((plate_id,))[0]
    with repository.transaction():
        repository.update_plate_metadata(
            plate_id,
            str(current["updated_at"]),
            {
                "custom_json": {
                    "lid": "clear",
                    "cultivation_registry": {"Comment": "keep this description"},
                }
            },
        )
        repository.update_well_layout(
            plate_id,
            [
                {
                    "position": "A1",
                    "custom_json": {
                        "Cultivation": "LEGACY-A1",
                        "PreviousCultivationIDs": ["OLDER-A1"],
                        "well_note": "keep this note",
                    },
                }
            ],
        )
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    assert SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview) == (plate_id,)
    custom = _well_custom(repository, plate_id, "A1")
    assert custom["PreviousCultivationIDs"] == ["OLDER-A1", "LEGACY-A1"]
    assert custom["well_note"] == "keep this note"
    plate_custom = json.loads(
        repository.growth_cultivation_metadata((plate_id,))[0]["plate_custom_json"]
    )
    assert plate_custom["lid"] == "clear"
    assert plate_custom["cultivation_registry"]["Comment"] == "keep this description"
    event = repository.connection.execute(
        "SELECT details_json FROM provenance_events WHERE entity_id = ? "
        "AND event_type = 'cultivation_registry_saved'",
        (plate_id,),
    ).fetchone()
    assert event is not None
    assert "LEGACY-A1" in event[0]


def test_new_global_plate_reservation_invalidates_older_preview(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    assert preview.plates[0].plate_number == "01"
    second_id = _import_plate(repository, "Plate 2")
    second_metadata = repository.growth_cultivation_metadata((second_id,))[0]
    with repository.transaction():
        repository.update_plate_metadata(
            second_id,
            str(second_metadata["updated_at"]),
            {
                "custom_json": {
                    "cultivation_registry": {
                        "scheme": "plate_condition_v1",
                        "CultivationPlateNumber": "01",
                    }
                }
            },
        )
    with pytest.raises(StaleGrowthCultivationRegistryError):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert _well_custom(repository, plate_id, "A1").get("Cultivation") is None


def test_legacy_id_on_missing_strain_moves_to_history(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    before_row = next(
        row
        for row in repository.growth_cultivation_wells()
        if row["plate_id"] == plate_id and row["position"] == "B1"
    )
    with repository.transaction():
        repository.update_well_layout(
            plate_id,
            [
                {
                    "position": "B1",
                    "custom_json": {"Cultivation": "LEGACY-B1", "note": "keep"},
                }
            ],
        )
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    custom = _well_custom(repository, plate_id, "B1")
    assert custom["Cultivation"] == ""
    assert custom["PreviousCultivationIDs"] == ["LEGACY-B1"]
    assert custom["InternalCultivationID"] == before_row["well_id"]
    assert custom["note"] == "keep"


def test_normalized_strain_ids_save_and_export_original_metadata(
    repository: SqlPlateReaderRepository,
) -> None:
    import csv
    import io

    from plate_reader.application.services.growth_tabular_export import (
        ExportGrowthTabularData,
        ExportGrowthTabularDataService,
    )

    plate_id = _import_plate(repository)
    original = "ΔacrB MG 1-2"
    with repository.transaction():
        repository.update_well_layout(
            plate_id,
            [{"position": position, "strain": original} for position in ("A1", "A2")],
        )
    before = repository.load_plate(plate_id)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    preview_again = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    assert SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview_again) == ()
    saved = repository.load_plate(plate_id)
    assert saved.wells[0]["strain"] == before.wells[0]["strain"]
    bundle = ExportGrowthTabularDataService(repository).execute(
        ExportGrowthTabularData(EDITOR, (plate_id,))
    )
    metadata = list(csv.DictReader(io.StringIO(bundle.metadata.content.decode())))
    data = list(csv.DictReader(io.StringIO(bundle.measurements.content.decode())))
    for position, replicate in (("A1", 1), ("A2", 2)):
        row = next(row for row in metadata if row["Well"] == position)
        assert row["Strain"] == original
        assert row["Cultivation ID"] == f"ST-EXP-dacrB_MG_1_2-MP96A0101R{replicate}"
        assert row["CultivationExperiment"] == "ST-EXP-dacrB_MG_1_2-MP96A[0101]"
        observations = [item for item in data if item["Cultivation ID"] == row["Cultivation ID"]]
        assert observations
        assert all(item["Strain"] == original for item in observations)
        assert all(item["Cultivation ID"] == row["Cultivation ID"] for item in observations)
    assert repr(repository.load_plate(plate_id)) == repr(saved)


def test_saved_export_requires_commit_and_detects_new_unassigned_wells(
    repository: SqlPlateReaderRepository,
) -> None:
    import csv
    import io

    from plate_reader.application.services.growth_tabular_export import (
        ExportGrowthTabularData,
        ExportGrowthTabularDataService,
    )

    plate_id = _import_plate(repository, "Cultivation experiment")
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    command = ExportGrowthTabularData(EDITOR, (plate_id,), require_saved_cultivation_ids=True)
    exporter = ExportGrowthTabularDataService(repository)
    before = repr(repository.load_plate(plate_id))
    with pytest.raises(ValueError, match="Cultivation experiment"):
        exporter.execute(command)
    assert repr(repository.load_plate(plate_id)) == before
    SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    saved = repr(repository.load_plate(plate_id))
    bundle = exporter.execute(command)
    rows = list(csv.DictReader(io.StringIO(bundle.measurements.content.decode())))
    metadata = list(csv.DictReader(io.StringIO(bundle.metadata.content.decode())))
    for well in ("A1", "A2"):
        registered = next(row for row in metadata if row["Well"] == well)
        assert registered["Cultivation ID"]
        assert all(
            row["Cultivation ID"] == registered["Cultivation ID"]
            for row in rows
            if row["Cultivation ID"] == registered["Cultivation ID"]
        )
    assert repr(repository.load_plate(plate_id)) == saved
    # A formerly unspecified well becomes an eligible culture: save its assignment before export.
    with repository.transaction():
        repository.update_well_layout(
            plate_id, [{"position": "B1", "strain": "MG1655", "is_blank": 0}]
        )
    with pytest.raises(ValueError, match="not been saved"):
        exporter.execute(command)


def test_checkerboard_exports_current_doses_with_historical_ids_alone_and_mixed(
    repository: SqlPlateReaderRepository,
) -> None:
    import csv
    import io

    from plate_reader.application.services.growth_tabular_export import (
        ExportGrowthTabularData,
        ExportGrowthTabularDataService,
    )

    checkerboard = _import_plate(repository)
    single = _import_plate(repository, "Single drug")
    plates = (checkerboard, single)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(EDITOR, plates, SETTINGS)
    SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    expected = {}
    with repository.transaction():
        for position, dose in (("A1", 0), ("A2", 4)):
            custom = _well_custom(repository, checkerboard, position)
            expected[custom["Cultivation"]] = (str(dose), str(custom["CultivationReplicate"]))
            repository.update_well_layout(
                checkerboard,
                [
                    {
                        "position": position,
                        "custom_json": {
                            **custom,
                            "2nd drug": "B",
                            "Concentration 2": dose,
                            "unit_2": "uM",
                        },
                    }
                ],
            )
        # A pre-existing custom column must survive even when its name matches our note.
        single_well = _well_custom(repository, single, "A1")
        repository.update_well_layout(
            single,
            [
                {
                    "position": "A1",
                    "custom_json": {**single_well, "Cultivation grouping note": "manual"},
                }
            ],
        )
    before = [_registry_state(repository, plate) for plate in plates]
    exporter = ExportGrowthTabularDataService(repository)
    for selection, compact in (((checkerboard,), True), (plates, True), (plates, False)):
        bundle = exporter.execute(
            ExportGrowthTabularData(
                VIEWER,
                selection,
                compact_metadata=compact,
                require_saved_cultivation_ids=True,
            )
        )
        assert sum("2 wells have saved IDs" in warning for warning in bundle.warnings) == 1
        for artifact in (bundle.metadata, bundle.measurements):
            rows = list(csv.DictReader(io.StringIO(artifact.content.decode())))
            note = "Cultivation grouping note"
            if single in selection:
                assert {
                    row[note] for row in rows if row["Cultivation ID"] == single_well["Cultivation"]
                } == {"manual"}
                note += " (registry)"
            assert {r["Cultivation ID"] for r in rows} >= expected.keys()
            for row in rows:
                if row["Cultivation ID"] in expected:
                    dose, replicate = expected[row["Cultivation ID"]]
                    assert (row["Treatment 2"], row["Concentration 2"]) == ("B", dose)
                    assert row["Concentration unit 2"]
                    assert row[note]
                    if artifact is bundle.metadata:
                        assert row["Replicate"] == replicate
                else:
                    assert row[note] == row["Treatment 2"] == ""
    assert before == [_registry_state(repository, plate) for plate in plates]

    with repository.transaction():
        repository.update_well_layout(checkerboard, [{"position": "A1", "medium": "new medium"}])
    with pytest.raises(DomainValidationError, match="fingerprint changed"):
        exporter.execute(
            ExportGrowthTabularData(VIEWER, plates, require_saved_cultivation_ids=True)
        )


def test_explicit_decimal_upgrade_preserves_saved_ids_and_raw_data(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    with repository.transaction():
        repository.update_well_layout(
            plate_id,
            [{"position": pos, "concentration": 384.0} for pos in ("A1", "A2")],
        )
    previewer = PreviewGrowthCultivationRegistryService(repository)
    saver = SaveGrowthCultivationRegistryService(repository)
    legacy = RegistrySettings("ST", "MP96A", 2)
    saver.execute(EDITOR, previewer.execute(EDITOR, (plate_id,), legacy))
    old_ids = [_well_custom(repository, plate_id, pos)["Cultivation"] for pos in ("A1", "A2")]
    old_key = _well_custom(repository, plate_id, "A1")["CultivationConditionKey"]
    before_counts = _counts(repository)
    before_wells = repository.load_plate(plate_id).raw_observations
    candidate = previewer.execute(EDITOR, (plate_id,), SETTINGS)
    assert "updated to decimal-place" in candidate.plates[0].notices[0]
    assert [a["Cultivation"] for a in candidate.plates[0].assignments[:2]] == old_ids
    saver.execute(EDITOR, candidate)
    assert [
        _well_custom(repository, plate_id, pos)["Cultivation"] for pos in ("A1", "A2")
    ] == old_ids
    assert _well_custom(repository, plate_id, "A1")["CultivationConditionKey"] != old_key
    assert _well_custom(repository, plate_id, "A1")["CultivationConcentrationDecimalPlaces"] == 2
    assert "CultivationConcentrationSignificantFigures" not in _well_custom(
        repository, plate_id, "A1"
    )
    plate_row = repository.growth_cultivation_metadata((plate_id,))[0]
    registry = json.loads(str(plate_row["plate_custom_json"]))["cultivation_registry"]
    assert registry["CultivationConcentrationDecimalPlaces"] == 2
    assert "CultivationConcentrationSignificantFigures" not in registry
    assert _counts(repository) == before_counts
    assert repository.load_plate(plate_id).raw_observations == before_wells
    import csv
    import io

    from plate_reader.application.services.growth_tabular_export import (
        ExportGrowthTabularData,
        ExportGrowthTabularDataService,
    )

    bundle = ExportGrowthTabularDataService(repository).execute(
        ExportGrowthTabularData(EDITOR, (plate_id,), require_saved_cultivation_ids=True)
    )
    metadata = list(csv.DictReader(io.StringIO(bundle.metadata.content.decode())))
    a1 = next(row for row in metadata if row["Well"] == "A1")
    assert a1["Matching concentration"] == "384"
    assert a1["Concentration matching decimal places"] == "2"
    assert saver.execute(EDITOR, previewer.execute(EDITOR, (plate_id,), SETTINGS)) == ()


def test_decimal_upgrade_rejects_saved_group_split_without_writes(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id = _import_plate(repository)
    with repository.transaction():
        repository.update_well_layout(
            plate_id,
            [
                {"position": "A1", "concentration": 384.0},
                {"position": "A2", "concentration": 383.0},
            ],
        )
    previewer = PreviewGrowthCultivationRegistryService(repository)
    SaveGrowthCultivationRegistryService(repository).execute(
        EDITOR, previewer.execute(EDITOR, (plate_id,), RegistrySettings("ST", "MP96A", 2))
    )
    before = _registry_state(repository, plate_id)
    with pytest.raises(DomainValidationError, match="changes saved condition groups"):
        previewer.execute(EDITOR, (plate_id,), SETTINGS)
    assert _registry_state(repository, plate_id) == before
    reviewed = previewer.execute(
        EDITOR,
        (plate_id,),
        RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
    )
    old_a2 = _well_custom(repository, plate_id, "A2")["Cultivation"]
    assert reviewed.plates[0].assignments[1]["PreviousCultivationIDs"] == [old_a2]
    SaveGrowthCultivationRegistryService(repository).execute(EDITOR, reviewed)
    new_a2 = _well_custom(repository, plate_id, "A2")
    assert new_a2["Cultivation"] != old_a2
    assert new_a2["PreviousCultivationIDs"] == [old_a2]
    assert new_a2["CultivationConcentrationDecimalPlaces"] == 2


def test_save_reuses_one_projection_read_set_and_rechecks_permission(
    repository: SqlPlateReaderRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plate_id = _import_plate(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    counts = {"metadata": 0, "wells": 0, "user": 0}
    original_metadata = repository.growth_cultivation_metadata
    original_wells = repository.growth_cultivation_wells
    original_user = repository.user_by_email

    def metadata(ids):
        counts["metadata"] += 1
        assert repository.connection.in_transaction
        return original_metadata(ids)

    def wells():
        counts["wells"] += 1
        assert repository.connection.in_transaction
        return original_wells()

    def user(email):
        counts["user"] += 1
        return original_user(email)

    monkeypatch.setattr(repository, "growth_cultivation_metadata", metadata)
    monkeypatch.setattr(repository, "growth_cultivation_wells", wells)
    monkeypatch.setattr(repository, "user_by_email", user)
    assert SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview) == (plate_id,)
    assert counts == {"metadata": 1, "wells": 1, "user": 2}
    assert _well_custom(repository, plate_id, "A1")["Cultivation"]


def test_saved_registry_descriptions_update_without_reformatting_ids(
    repository: SqlPlateReaderRepository,
) -> None:
    from plate_reader.application.services.growth_cultivation_bulk import (
        GrowthCultivationTarget,
        UpdateBulkGrowthCultivationMetadataService,
    )

    plate_id = _import_plate(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    before = repository.load_plate(plate_id)
    assert before is not None
    before_registry = json.loads(before.metadata["plate_custom_json"])["cultivation_registry"]
    UpdateBulkGrowthCultivationMetadataService(repository).execute(
        EDITOR,
        (GrowthCultivationTarget(plate_id, str(before.metadata["updated_at"])),),
        {"Objective": "Updated objective"},
        fill_missing_only=False,
    )
    after = repository.load_plate(plate_id)
    assert after is not None
    assert after.wells == before.wells
    assert after.raw_observations == before.raw_observations
    assert json.loads(after.metadata["plate_custom_json"])["cultivation_registry"] == {
        **before_registry,
        "Objective": "Updated objective",
    }


def test_matching_precision_can_change_both_directions_without_changing_measurements(
    repository: SqlPlateReaderRepository,
) -> None:
    from plate_reader.application.services.growth_tabular_export import (
        ExportGrowthTabularData,
        ExportGrowthTabularDataService,
    )

    plate_id = _import_plate(repository)
    with repository.transaction():
        repository.update_well_layout(
            plate_id,
            [
                {"position": "A1", "concentration": 0.00390625},
                {"position": "A2", "concentration": 0.001953125},
            ],
        )
    previewer = PreviewGrowthCultivationRegistryService(repository)
    saver = SaveGrowthCultivationRegistryService(repository)
    saver.execute(EDITOR, previewer.execute(EDITOR, (plate_id,), SETTINGS))
    before = repository.load_plate(plate_id)
    assert before is not None
    original_wells = {well["position"]: well for well in before.wells}
    targets = (
        RegistrySettings("ST", "MP96A", 3),
        RegistrySettings("ST", "MP96A", concentration_exact=True),
        RegistrySettings("ST", "MP96A", 4),
        RegistrySettings("ST", "MP96A", 2),
        SETTINGS,
    )
    for target in targets:
        reviewed = previewer.execute(
            EDITOR, (plate_id,), replace(target, reassign_changed_conditions=True)
        )
        assert saver.execute(EDITOR, reviewed) == (plate_id,)
        after = repository.load_plate(plate_id)
        assert after is not None and after.raw_observations == before.raw_observations
        registry = json.loads(after.metadata["plate_custom_json"])["cultivation_registry"]
        significant = target.concentration_significant_figures
        absent = (
            "CultivationConcentrationDecimalPlaces"
            if significant is not None
            else "CultivationConcentrationSignificantFigures"
        )
        assert absent not in registry
        for well in after.wells:
            assert well["concentration"] == original_wells[well["position"]]["concentration"]
            if well["position"] in ("A1", "A2"):
                assert absent not in json.loads(well["custom_json"])
                saved_plate_condition_identity(well, after.metadata)
        first = _well_custom(repository, plate_id, "A1")
        second = _well_custom(repository, plate_id, "A2")
        assert (first["CultivationConditionNumber"] == second["CultivationConditionNumber"]) == (
            target == SETTINGS
        )
        assert first["CultivationPlateNumber"] == second["CultivationPlateNumber"] == "01"
        assert saver.execute(EDITOR, previewer.execute(EDITOR, (plate_id,), target)) == ()
        ExportGrowthTabularDataService(repository).execute(
            ExportGrowthTabularData(EDITOR, (plate_id,), require_saved_cultivation_ids=True)
        )


def _saved_plate_with_copied_column_identity(
    repository: SqlPlateReaderRepository,
) -> tuple[PlateId, str]:
    plate_id = _import_plate(repository)
    with repository.transaction():
        repository.update_well_layout(
            plate_id,
            [
                {
                    "position": position,
                    "strain": "MG1655",
                    "medium": "M9",
                    "treatment": "drug",
                    "concentration": 1.0,
                    "concentration_unit": "uM",
                    "replicate": 8,
                    "custom_json": {"well_note": f"keep {position}"},
                }
                for position in ("A10", "A11")
            ],
        )
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR, (plate_id,), SETTINGS
    )
    SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    copied = _well_custom(repository, plate_id, "A10")
    with repository.transaction():
        repository.update_well_layout(
            plate_id,
            [{"position": "A11", "custom_json": {**copied, "well_note": "keep A11"}}],
        )
    return plate_id, str(copied["Cultivation"])


def test_reviewed_duplicate_repair_persists_and_exports_without_changing_raw_or_layout(
    repository: SqlPlateReaderRepository,
) -> None:
    import csv
    import io

    from plate_reader.application.services.growth_tabular_export import (
        ExportGrowthTabularData,
        ExportGrowthTabularDataService,
    )

    plate_id, duplicate = _saved_plate_with_copied_column_identity(repository)
    before = repository.load_plate(plate_id)
    assert before is not None
    before_counts = _counts(repository)
    before_events = repository.connection.execute(
        "SELECT count(*) FROM provenance_events"
    ).fetchone()[0]
    previewer = PreviewGrowthCultivationRegistryService(repository)
    saver = SaveGrowthCultivationRegistryService(repository)
    with pytest.raises(DomainValidationError):
        previewer.execute(EDITOR, (plate_id,), SETTINGS)
    assert repr(repository.load_plate(plate_id)) == repr(before)
    reviewed = previewer.execute(
        EDITOR,
        (plate_id,),
        RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
    )
    assert repr(repository.load_plate(plate_id)) == repr(before)
    assert saver.execute(EDITOR, reviewed) == (plate_id,)
    after = repository.load_plate(plate_id)
    assert after is not None
    assert after.raw_observations == before.raw_observations
    assert _counts(repository) == before_counts
    before_by_position = {str(well["position"]): well for well in before.wells}
    for well in after.wells:
        old = before_by_position[str(well["position"])]
        assert {
            key: value for key, value in well.items() if key not in {"custom_json", "updated_at"}
        } == {key: value for key, value in old.items() if key not in {"custom_json", "updated_at"}}
        if well["position"] not in ("A10", "A11"):
            assert well["custom_json"] == old["custom_json"]
    for position in ("A10", "A11"):
        custom = _well_custom(repository, plate_id, position)
        assert custom["Cultivation"] != duplicate
        assert duplicate in custom["PreviousCultivationIDs"]
        assert custom["well_note"] == f"keep {position}"
        assert custom["LocalReplicate"] == 8
        assert custom["InternalCultivationID"] == before_by_position[position]["well_id"]
    assert (
        _well_custom(repository, plate_id, "A10")["Cultivation"]
        != (_well_custom(repository, plate_id, "A11")["Cultivation"])
    )
    assert saver.execute(EDITOR, previewer.execute(EDITOR, (plate_id,), SETTINGS)) == ()
    assert (
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0]
        == before_events + 1
    )
    bundle = ExportGrowthTabularDataService(repository).execute(
        ExportGrowthTabularData(EDITOR, (plate_id,), require_saved_cultivation_ids=True)
    )
    metadata = list(csv.DictReader(io.StringIO(bundle.metadata.content.decode())))
    measurements = list(csv.DictReader(io.StringIO(bundle.measurements.content.decode())))
    for position in ("A10", "A11"):
        saved_id = _well_custom(repository, plate_id, position)["Cultivation"]
        assert next(row for row in metadata if row["Well"] == position)["Cultivation ID"] == (
            saved_id
        )
        assert any(row["Cultivation ID"] == saved_id for row in measurements)
    assert repr(repository.load_plate(plate_id)) == repr(after)


def test_reviewed_repair_rejects_stale_preview_without_partial_changes(
    repository: SqlPlateReaderRepository,
) -> None:
    plate_id, _duplicate = _saved_plate_with_copied_column_identity(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR,
        (plate_id,),
        RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
    )
    with repository.transaction():
        repository.update_well_layout(plate_id, [{"position": "A11", "medium": "LB"}])
    before = repr(repository.load_plate(plate_id))
    before_events = repository.connection.execute(
        "SELECT count(*) FROM provenance_events"
    ).fetchone()[0]
    with pytest.raises(StaleGrowthCultivationRegistryError):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert repr(repository.load_plate(plate_id)) == before
    assert (
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0]
        == before_events
    )


def test_reviewed_repair_mid_save_failure_rolls_back_all_well_metadata(
    repository: SqlPlateReaderRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    plate_id, _duplicate = _saved_plate_with_copied_column_identity(repository)
    preview = PreviewGrowthCultivationRegistryService(repository).execute(
        EDITOR,
        (plate_id,),
        RegistrySettings("ST", "MP96A", reassign_changed_conditions=True),
    )
    before = repr(repository.load_plate(plate_id))
    before_events = repository.connection.execute(
        "SELECT count(*) FROM provenance_events"
    ).fetchone()[0]
    original_update = repository.update_well_layout

    def update_then_fail(*args: object, **kwargs: object) -> None:
        original_update(*args, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError("failure after repaired wells were written")

    monkeypatch.setattr(repository, "update_well_layout", update_then_fail)
    with pytest.raises(RuntimeError, match="after repaired wells"):
        SaveGrowthCultivationRegistryService(repository).execute(EDITOR, preview)
    assert repr(repository.load_plate(plate_id)) == before
    assert (
        repository.connection.execute("SELECT count(*) FROM provenance_events").fetchone()[0]
        == before_events
    )
