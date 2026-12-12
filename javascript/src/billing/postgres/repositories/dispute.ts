import type { QueryFn } from "../../../shared/postgres-types.js";
import type { BillingDisputeUpsert } from "../../contracts.js";
import { postgresUuid, requireResultField } from "../../../shared/postgres-validation.js";

export class BillingDisputeRepository {
  constructor(private query: QueryFn) {}

  async upsert(input: BillingDisputeUpsert, paymentId: string): Promise<void> {
    const rows = await this.query(
      `SELECT bursar.upsert_billing_dispute($1, $2, $3::uuid, $4, $5, $6::jsonb, $7) AS id`,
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
    requireResultField(rows, "id", postgresUuid, "BillingDisputeRepository.upsert");
  }
}
