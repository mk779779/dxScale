import { expect, it } from "vitest";
import { defaultLimits, immutableImage, versionLimits } from "./forms";
it("initializes execution limits from a bounded existing version instead of excessive defaults", () => {
  expect(
    versionLimits({
      limits: {
        timeout_seconds: 240,
        max_cost_usd: 2,
        memory_mb: 512,
        cpus: 0.5,
        pids_limit: 64,
      },
    }),
  ).toEqual({
    timeout_seconds: 240,
    max_cost_usd: 2,
    memory_mb: 512,
    cpus: 0.5,
    pids_limit: 64,
  });
});
it("uses contract defaults only for omitted or invalid limits", () => {
  expect(versionLimits({})).toEqual(defaultLimits);
  expect(
    versionLimits({
      limits: { max_cost_usd: 2, cpus: "invalid", memory_mb: null },
    }),
  ).toEqual({ ...defaultLimits, max_cost_usd: 2 });
});
it("accepts only immutable digests rather than mutable image tags", () => {
  expect(immutableImage("registry/image@sha256:" + "a".repeat(64))).toBe(true);
  expect(immutableImage("registry/image:latest")).toBe(false);
  expect(immutableImage("registry/image@sha256:" + "A".repeat(64))).toBe(false);
});
