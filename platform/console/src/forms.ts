export const defaultLimits = {
  timeout_seconds: 3600,
  memory_mb: 2048,
  cpus: 1,
  max_cost_usd: 5,
  pids_limit: 128,
};
export type Limits = typeof defaultLimits;
export function versionLimits(manifest: Record<string, unknown>): Limits {
  const configured = manifest.limits;
  const result = { ...defaultLimits };
  if (
    configured &&
    typeof configured === "object" &&
    !Array.isArray(configured)
  ) {
    for (const key of Object.keys(defaultLimits) as (keyof Limits)[]) {
      const value = (configured as Record<string, unknown>)[key];
      if (typeof value === "number" && Number.isFinite(value) && value > 0)
        result[key] = value;
    }
  }
  return result;
}
export function immutableImage(image: string) {
  return (
    image.length <= 512 &&
    /^[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}$/.test(image)
  );
}
