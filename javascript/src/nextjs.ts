import type { Bursar } from "./bursar.js";
import type { EntitlementOptions } from "./entitlements.js";

type EntitlementsClient = { entitlements: Pick<Bursar["entitlements"], "snapshot"> };
export interface EntitlementsHandlerOptions extends EntitlementOptions {
  bursar: EntitlementsClient | (() => EntitlementsClient | Promise<EntitlementsClient>);
  resolveUserId(request: Request): string | null | Promise<string | null>;
  /** Parse and validate the snapshot before returning it. */
  // A parser accepts arbitrary input and may transform it into any JSON response shape.
  // oxlint-disable-next-line anti-slop/no-unknown-parameters, anti-slop/no-unknown-returns
  schema?: { parse(input: unknown): unknown };
}

/** App Router GET handler. Throwing identity providers can use the app's error boundary. */
export function createEntitlementsHandler(options: EntitlementsHandlerOptions) {
  const headers = { "Cache-Control": "private, no-store" };
  return async function GET(request: Request): Promise<Response> {
    const userId = await options.resolveUserId(request);
    if (!userId?.trim()) return Response.json({ error: "Unauthorized" }, { status: 401, headers });
    const client = typeof options.bursar === "function" ? await options.bursar() : options.bursar;
    const snapshot = await client.entitlements.snapshot(userId, {
      counters: options.counters,
      exposureCatalog: options.exposureCatalog,
    });
    return Response.json(options.schema ? options.schema.parse(snapshot) : snapshot, { headers });
  };
}
