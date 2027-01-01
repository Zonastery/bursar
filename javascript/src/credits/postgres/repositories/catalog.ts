import { z } from "zod";
import { StoreError } from "../../../errors.js";
import type { CallProc, QueryFn } from "../../../shared/postgres-types.js";
import type { JsonObject, PostgresRow } from "../../../shared/json.js";
import {
  optionalRecordRow,
  pgBoolean,
  requireRecordRow,
  safeParse,
} from "../../../shared/postgres-validation.js";

const CatalogRevisionRowSchema = z
  .object({
    id: z.string().min(1),
    config: z.record(z.string(), z.json()),
    version: z.coerce.number().int().positive(),
    label: z.string().nullable(),
    active: pgBoolean,
    status: z.enum(["draft", "published", "active", "retired"]),
    created_at: z.union([z.string(), z.date().transform((v) => v.toISOString())]),
  })
  .strict();
const CatalogSummarySchema = CatalogRevisionRowSchema.omit({ config: true });
const PublishedRevisionSchema = z
  .object({
    revision_id: z.string().min(1),
    revision_no: z.coerce.number().int().positive(),
    status: z.enum(["published", "active"]),
  })
  .strict();
export type CatalogRevisionRow = z.infer<typeof CatalogRevisionRowSchema>;

function revisionFields(row: PostgresRow) {
  return {
    id: row.id,
    version: row.revision_no,
    label: row.label,
    active: row.status === "active",
    status: row.status,
    created_at: row.created_at,
  };
}

export class CatalogRepository {
  constructor(
    private readonly callproc: CallProc,
    private readonly query: QueryFn,
  ) {}

  async previewCatalogRollout(config: JsonObject, rollout: JsonObject) {
    const rows = await this.callproc("preview_catalog_rollout", [config, rollout]);
    return (rows ?? []).map((row) =>
      safeParse(
        z
          .object({
            plan_key: z.string().min(1),
            change: z.enum(["new", "changed", "unchanged", "removed"]),
            accounts: z.coerce.number().int().nonnegative().safe(),
            affected: z.coerce.number().int().nonnegative().safe(),
            pinned: z.coerce.number().int().nonnegative().safe(),
            rollout: z.enum(["immediate", "next_renewal", "new_assignments_only"]).nullable(),
          })
          .strict(),
        row,
        "CatalogRepository.previewCatalogRollout",
      ),
    );
  }

  private parseRevision(row: PostgresRow, context: string): CatalogRevisionRow {
    return safeParse(
      CatalogRevisionRowSchema,
      { ...revisionFields(row), config: row.source_document },
      context,
    );
  }

  async getActiveCatalog(): Promise<CatalogRevisionRow | null> {
    const rows = await this.callproc("active_catalog_revision", []);
    const row = optionalRecordRow(rows, "CatalogRepository.getActiveCatalog");
    if (row === null || Object.values(row).every((value) => value === null)) return null;
    return this.parseRevision(row, "CatalogRepository.getActiveCatalog");
  }

  async publishAndActivateCatalog(
    config: JsonObject,
    label: string | null,
    rollout: JsonObject,
  ): Promise<string> {
    return this.publishRevision(config, label, true, rollout);
  }

  async publishCatalogDraft(config: JsonObject, label: string | null): Promise<string> {
    return this.publishRevision(config, label, false, {});
  }

  private async publishRevision(
    config: JsonObject,
    label: string | null,
    activate = false,
    rollout: JsonObject = {},
  ): Promise<string> {
    const published = safeParse(
      PublishedRevisionSchema,
      requireRecordRow(
        await this.callproc("publish_and_activate_catalog", [1, config, label, activate, rollout]),
        "CatalogRepository.publishRevision",
      ),
      "CatalogRepository.publishRevision",
    );
    return published.revision_id;
  }

  async getCatalogHistory(): Promise<z.infer<typeof CatalogSummarySchema>[]> {
    const rows = await this.query(
      "SELECT id, revision_no, label, status, created_at " +
        "FROM bursar.catalog_history ORDER BY revision_no DESC LIMIT 500",
    );
    return rows.map((row) =>
      safeParse(CatalogSummarySchema, revisionFields(row), "CatalogRepository.getCatalogHistory"),
    );
  }

  async getCatalogRevision(version: number): Promise<CatalogRevisionRow | null> {
    const rows = await this.query(
      "SELECT id, revision_no, label, status, created_at, source_document " +
        "FROM bursar.catalog_history WHERE revision_no = $1::bigint",
      [version],
    );
    const row = optionalRecordRow(rows, "CatalogRepository.getCatalogRevision");
    return row === null ? null : this.parseRevision(row, "CatalogRepository.getCatalogRevision");
  }

  async activateCatalogRevision(version: number, rollout: JsonObject): Promise<CatalogRevisionRow> {
    const rows = await this.callproc("activate_catalog_revision", [version, rollout]);
    const row = optionalRecordRow(rows, "CatalogRepository.activateCatalogRevision");
    if (row === null || Object.values(row).every((value) => value === null)) {
      throw new StoreError(`Catalog revision ${version} was not found`);
    }
    return this.parseRevision(row, "CatalogRepository.activateCatalogRevision");
  }
}
