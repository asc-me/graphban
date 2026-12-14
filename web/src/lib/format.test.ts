import { describe, expect, it } from "vitest";
import { formatCount } from "./format";

describe("formatCount", () => {
  it("groups thousands with a comma and no space", () => {
    expect(formatCount(52113)).toBe("52,113");
    expect(formatCount(667214)).toBe("667,214");
    expect(formatCount(1430155)).toBe("1,430,155");
  });
  it("prints small numbers as they are", () => {
    expect(formatCount(0)).toBe("0");
    expect(formatCount(7)).toBe("7");
    expect(formatCount(999)).toBe("999");
  });
});
