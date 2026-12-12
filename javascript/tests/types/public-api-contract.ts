import type DodoPayments from "dodopayments";

import type {
  BilledOperation,
  BillingEvent,
  BillingServiceOptions,
  CreditsService,
  DeductionSuccess,
  TeamDeductionSuccess,
  UsageRecordSuccess,
  Bursar,
  BursarConfigData,
  canonicalBursarConfigDict,
} from "../../src/index.js";
import type { BursarRuntimeStartOptions } from "../../src/node.js";
import type { DodoClient } from "../../src/providers/dodo/index.js";

type Equal<Left, Right> =
  (<Value>() => Value extends Left ? 1 : 2) extends <Value>() => Value extends Right ? 1 : 2
    ? (<Value>() => Value extends Right ? 1 : 2) extends <Value>() => Value extends Left ? 1 : 2
      ? true
      : false
    : false;

type Assert<Condition extends true> = Condition;

type PublicApiTypeContracts = [
  Assert<
    Equal<BursarRuntimeStartOptions["shouldRetry"], ((cause: unknown) => boolean) | undefined>
  >,
  Assert<Equal<ReturnType<typeof canonicalBursarConfigDict>, BursarConfigData>>,
  Assert<Equal<Parameters<Bursar["ingestBillingEvent"]>[0], BillingEvent>>,
  Assert<Equal<ReturnType<CreditsService["resumeBilledOperation"]>, BilledOperation>>,
  Assert<Equal<ReturnType<CreditsService["deduct"]>, Promise<DeductionSuccess>>>,
  Assert<Equal<ReturnType<BilledOperation["settle"]>, Promise<DeductionSuccess>>>,
  Assert<Equal<ReturnType<CreditsService["recordUsage"]>, Promise<UsageRecordSuccess>>>,
  Assert<Equal<ReturnType<CreditsService["deductTeam"]>, Promise<TeamDeductionSuccess>>>,
  Assert<Equal<Extract<keyof BillingServiceOptions, "provisioning">, never>>,
  Assert<DodoPayments extends DodoClient ? true : false>,
];

export type { PublicApiTypeContracts };
