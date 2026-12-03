import { z } from "zod";

/** Only ordinary client rejections establish that a provider did not commit. */
export function isDefinitiveProviderRejection(error: unknown): boolean {
  const parsed = z
    .object({ statusCode: z.number().optional(), status: z.number().optional() })
    .safeParse(error);
  if (!parsed.success) return false;
  const status = parsed.data.statusCode ?? parsed.data.status;
  return (
    status !== undefined &&
    status >= 400 &&
    status < 500 &&
    status !== 408 &&
    status !== 409 &&
    status !== 429
  );
}
