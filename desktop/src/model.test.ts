import { describe, it, expect } from "vitest";
import { fixture } from "./demo";
import { money, currentCredit, readiness, SnapshotSchema } from "./model";
describe("public wallet projection", () => {
  it("formats exact micro-USDC beyond floating point precision", () => {
    expect(money("900719925474099312345")).toBe("900,719,925,474,099.312345");
    expect(money("0")).toBe("0");
    expect(money(null)).toBe("Not verified");
  });
  it("rejects numeric amounts and extra fields", () => {
    const s = fixture();
    expect(() =>
      SnapshotSchema.parse({ ...s, secret: "never allowed" }),
    ).toThrow();
    expect(() =>
      SnapshotSchema.parse({
        ...s,
        balance: { ...s.balance, wallet: 9007199254740992 },
      }),
    ).toThrow();
  });
  it("expires credit locally without another balance request", () => {
    const s = fixture();
    expect(currentCredit(s, s.accounting.expiresAt! * 1000)).toBeNull();
    expect(readiness(s, s.accounting.expiresAt! * 1000).title).toContain(
      "last check",
    );
  });
  it.each([
    ["empty", "Your escrow is empty"],
    ["zero", "Add funds to your wallet"],
    ["pending", "Payments are still pending"],
    ["review", "Your escrow needs review"],
    ["stale", "Balances are from your last check"],
    ["failed", "Could not refresh wallet balance"],
    ["over", "Payments blocked: commitments exceed the limit"],
    ["sync", "Wallet is not ready for payments"],
  ] as const)("explains %s without inventing cash", (scenario, title) => {
    expect(readiness(fixture(scenario)).title).toBe(title);
  });
  it("never carries another wallet balance into a failure", () => {
    const a = fixture();
    expect(
      fixture("failed", "0x" + "22".repeat(20), a).balance.lastKnown,
    ).toBeNull();
  });
});

import pythonProjection from "../fixtures/custody-view-v1.json";
it("accepts the Python projection contract without losing integer precision", () => {
  const result = SnapshotSchema.parse(pythonProjection);
  expect(result.balance.wallet).toBe("900719925474099312345");
});
