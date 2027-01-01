import { z } from "zod";
import type { QueryFn } from "../shared/postgres-types.js";

const count = z.number().int().nonnegative().default(0);
const resultSchema = z
  .object({
    status: z.enum(["completed", "partial", "busy"]),
    has_more: z.boolean().default(false),
    counts: z
      .object({
        expired_leases: count,
        expired_credits: count,
        plan_changes: count,
        grace_periods: count,
        rows_purged: count,
        partitions_created: count,
        partitions_dropped: count,
      })
      .strict()
      .default({
        expired_leases: 0,
        expired_credits: 0,
        plan_changes: 0,
        grace_periods: 0,
        rows_purged: 0,
        partitions_created: 0,
        partitions_dropped: 0,
      }),
    errors: z
      .array(
        z.object({ tenant_id: z.string().nullable(), step: z.string(), code: z.string() }).strict(),
      )
      .default([]),
  })
  .strict();

export interface MaintenanceCounts {
  expiredLeases: number;
  expiredCredits: number;
  planChanges: number;
  gracePeriods: number;
  rowsPurged: number;
  partitionsCreated: number;
  partitionsDropped: number;
}
export interface MaintenanceError {
  tenantId: string | null;
  step: string;
  code: string;
}
export interface MaintenanceResult {
  status: "completed" | "partial" | "busy";
  hasMore: boolean;
  counts: MaintenanceCounts;
  errors: MaintenanceError[];
}

/** Host-invoked tenant or operator maintenance. */
export class BursarMaintenance {
  constructor(
    private readonly query: QueryFn,
    private readonly operator = false,
  ) {}

  /** Run one pass; call commerce.autoRecharge.processDue separately to charge cards. */
  async runOnce(limit = 100): Promise<MaintenanceResult> {
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000)
      throw new RangeError("limit must be between 1 and 1000");
    const name = this.operator ? "run_maintenance" : "run_tenant_maintenance";
    const rows = await this.query(`SELECT bursar.${name}($1) AS maintenance_result`, [limit]);
    if (!rows[0]) throw new TypeError("maintenance RPC returned no result");
    const raw = rows[0].maintenance_result;
    const result = resultSchema.parse(typeof raw === "string" ? JSON.parse(raw) : raw);
    return {
      status: result.status,
      hasMore: result.has_more,
      counts: {
        expiredLeases: result.counts.expired_leases,
        expiredCredits: result.counts.expired_credits,
        planChanges: result.counts.plan_changes,
        gracePeriods: result.counts.grace_periods,
        rowsPurged: result.counts.rows_purged,
        partitionsCreated: result.counts.partitions_created,
        partitionsDropped: result.counts.partitions_dropped,
      },
      errors: result.errors.map((error) => ({
        tenantId: error.tenant_id,
        step: error.step,
        code: error.code,
      })),
    };
  }
}
