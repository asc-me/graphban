import { afterEach, describe, expect, it, vi } from "vitest";

import BeginReporter from "./begin-reporter";

describe("BeginReporter (GRPH-3590)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("names a test and its worker as the test starts", () => {
    const write = vi.spyOn(process.stdout, "write").mockReturnValue(true);
    const test = { titlePath: () => ["", "layout", "e2e/a.play.ts", "draws"] };

    new BeginReporter().onTestBegin(test as never, { workerIndex: 7 } as never);

    expect(write).toHaveBeenCalledWith("started [worker 7] layout › e2e/a.play.ts › draws\n");
  });
});
