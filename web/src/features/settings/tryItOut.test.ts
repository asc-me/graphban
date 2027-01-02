import { expect, it } from "vitest";

import { compareVersions, tryItState } from "./tryItOut";

const base = { tryIt: "page:rules", release: "v2027.01.2", running: "2027.01.2", role: "admin",
  hosted: false, projectTag: null };

it("is absent on an older version, present on the same and a later one", () => {
  expect(tryItState({ ...base, running: "2027.01.1" }).kind).toBe("later");
  expect(tryItState({ ...base, running: "2027.01.2" })).toEqual({ kind: "go", to: "/rules" });
  expect(tryItState({ ...base, running: "2027.02.1" }).kind).toBe("go");
  expect(tryItState({ ...base, running: null }).kind).toBe("later");
});

it("says why, in place of the button, when the role cannot use the page", () => {
  const s = tryItState({ ...base, role: "member" });
  expect(s.kind).toBe("blocked");
  if (s.kind === "blocked") expect(s.reason).toMatch(/owner or admin role/);
});

it("opens in the project the reader is in, and shows a command to copy", () => {
  expect(tryItState({ ...base, hosted: true, projectTag: "GRPH" })).toEqual({ kind: "go", to: "/p/GRPH/rules" });
  expect(tryItState({ ...base, tryIt: "command: gban fleet until" }))
    .toEqual({ kind: "command", text: "gban fleet until" });
  expect(tryItState({ ...base, tryIt: null }).kind).toBe("none");
});

it("compares versions by number", () => {
  expect(compareVersions("v2027.01.10", "2027.01.9")).toBe(1);
  expect(compareVersions("dev", "2027.01.1")).toBeNull();
});
