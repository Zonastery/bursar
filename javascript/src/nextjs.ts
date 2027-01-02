import type { Bursar } from "./bursar.js";
import type { EntitlementOptions } from "./entitlements.js";

type EntitlementsClient = { entitlements: Pick<Bursar["entitlements"], "snapshot"> };
export interface EntitlementsHandlerOptions extends EntitlementOptions {
  bursar: EntitlementsClient | (() => EntitlementsClient | Promise<EntitlementsClient>);
  resolveUserId(request: Request): string | null | Promise<string | null>;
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
    return Response.json(snapshot, { headers });
  };
}
