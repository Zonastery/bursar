import { z } from "zod";
import type { CreditStore } from "./credits/store.js";
import type { AccountCreatedInput, AccountCreatedResult } from "./credits/types/index.js";
import { retryBursarOperation } from "./retry.js";

const nonEmptyText = z.string().trim().min(1);

/** Generic financial lifecycle operations for SaaS accounts. */
export class AccountService {
  constructor(private readonly store: Pick<CreditStore, "provisionAccount">) {}

  async onAccountCreated(input: AccountCreatedInput): Promise<AccountCreatedResult> {
    if (!nonEmptyText.safeParse(input.accountId).success) {
      throw new TypeError("accountId must be a non-empty string");
    }
    if (!nonEmptyText.safeParse(input.eventKey).success) {
      throw new TypeError("eventKey must be a non-empty string");
    }
    return retryBursarOperation(() => this.store.provisionAccount(input));
  }
}
