from __future__ import annotations

from collections.abc import Mapping

from bursar.credits.postgres.repositories._types import DbQuery
from bursar.credits.postgres.repositories._utils import optional_mapping_row, require_mapping_row, validate_row
from bursar.credits.postgres.repositories.schemas import CatalogRevisionRow, CatalogRevisionSummaryRow
from bursar.credits.types import CatalogRolloutPreview
from bursar.errors import StoreError


def _revision_fields(row: dict[str, object]) -> dict[str, object]:
    status = row.get("status")
    if status not in ("draft", "published", "active", "retired") or row.get("id") is None:
        raise StoreError("CatalogRepository returned an invalid catalog revision")
    return {
        "id": str(row["id"]),
        "version": row.get("revision_no"),
        "label": row.get("label"),
        "active": status == "active",
        "created_at": row.get("created_at"),
    }


class CatalogRepository:
    def __init__(self, callproc: DbQuery, query: DbQuery) -> None:
        self._callproc = callproc
        self._query = query

    @staticmethod
    def _parse_revision(row: dict[str, object]) -> CatalogRevisionRow:
        return validate_row(
            CatalogRevisionRow,
            {**_revision_fields(row), "config": row.get("source_document"), "status": row.get("status")},
            "CatalogRepository",
        )

    def get_active_catalog(self) -> CatalogRevisionRow | None:
        rows = self._callproc("active_catalog_revision", []) or []
        row = optional_mapping_row(rows, "CatalogRepository.get_active_catalog")
        if row is None or all(value is None for value in row.values()):
            return None
        return self._parse_revision(row)

    def preview_catalog_rollout(
        self, config: dict[str, object], rollout: Mapping[str, object]
    ) -> list[CatalogRolloutPreview]:
        rows = self._callproc("preview_catalog_rollout", [config, rollout]) or []
        return [validate_row(CatalogRolloutPreview, row, "CatalogRepository.preview_catalog_rollout") for row in rows]

    def publish_and_activate_catalog(
        self,
        config: dict[str, object],
        label: str | None,
        rollout: Mapping[str, object],
    ) -> str:
        return self._publish_revision(config, label, rollout, activate=True)

    def publish_catalog_draft(self, config: dict[str, object], label: str | None) -> str:
        return self._publish_revision(config, label, {}, activate=False)

    def _publish_revision(
        self,
        config: dict[str, object],
        label: str | None,
        rollout: Mapping[str, object],
        *,
        activate: bool,
    ) -> str:
        row = require_mapping_row(
            self._callproc(
                "publish_and_activate_catalog",
                [1, config, label, activate, rollout],
            ),
            "CatalogRepository.publish_revision",
        )
        revision_no = row.get("revision_no")
        if not isinstance(revision_no, int):
            raise StoreError("CatalogRepository.publish_revision returned an invalid revision_no")
        revision_id = row.get("revision_id")
        if revision_id is None or not str(revision_id).strip():
            raise StoreError("CatalogRepository.publish_revision returned an invalid revision_id")
        return str(revision_id)

    def get_catalog_history(self) -> list[CatalogRevisionSummaryRow]:
        rows = self._query(
            "SELECT id, revision_no, label, status, created_at "
            "FROM bursar.catalog_history ORDER BY revision_no DESC LIMIT 500",
            [],
        )
        revisions: list[CatalogRevisionSummaryRow] = []
        for row in rows:
            if not isinstance(row, dict):
                raise StoreError("CatalogRepository.get_catalog_history returned a non-object row")
            revisions.append(
                validate_row(CatalogRevisionSummaryRow, _revision_fields(row), "CatalogRepository.get_catalog_history")
            )
        return revisions

    def get_catalog_revision(self, version: int) -> CatalogRevisionRow | None:
        rows = self._query(
            "SELECT id, revision_no, label, status, created_at, source_document "
            "FROM bursar.catalog_history WHERE revision_no = %s::bigint",
            [version],
        )
        row = optional_mapping_row(rows, "CatalogRepository.get_catalog_revision")
        return self._parse_revision(row) if row is not None else None

    def activate_catalog_revision(
        self,
        version: int,
        rollout: Mapping[str, object],
    ) -> CatalogRevisionRow:
        rows = self._callproc("activate_catalog_revision", [version, rollout]) or []
        row = optional_mapping_row(rows, "CatalogRepository.activate_catalog_revision")
        if row is None or all(value is None for value in row.values()):
            raise StoreError(f"Catalog revision {version} was not found")
        return self._parse_revision(row)
