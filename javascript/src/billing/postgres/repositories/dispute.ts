import type { QueryFn } from "../../../shared/postgres-types.js";
import type { BillingDisputeUpsert } from "../../contracts.js";
import { z } from "zod";
import { requireResultField } from "../../../shared/postgres-validation.js";

export class BillingDisputeRepository {
  constructor(private query: QueryFn) {}

  async upsert(input: BillingDisputeUpsert, paymentId: string) {
    const rows = await this.query(
      `SELECT bursar.upsert_billing_dispute($1, $2, $3::uuid, $4, $5, $6::jsonb, $7) AS outcome`,
      [
        input.provider,
        input.providerDisputeId,
        paymentId,
        input.status,
        input.reason ?? null,
        JSON.stringify(input.metadata ?? {}),
        input.providerUpdatedAt,
      ],
    );
    return requireResultField(
      rows,
      "outcome",
      z.enum([
        "dispute_recorded",
        "dispute_clawback",
        "dispute_restored",
        "dispute_grant_not_found",
      ]),
      "BillingDisputeRepository.upsert",
    );
  }
}
