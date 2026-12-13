import { describe, expect, it } from "vitest";
import { fixture } from "./demo";
import { demoAPI } from "./api";
import { parseUSDC, validateBudget, budgetBounds, SetupSchema } from "./setup";
describe("funds-backed remaining budgets", () => {
  it.each(["-1", "1e2", "1.0000001", "NaN", " 1", "01", "1,000"])(
    "rejects ambiguous amount %s",
    (value) => expect(parseUSDC(value)).toBeNull(),
  );
  it("keeps exact micro-units and does not count past charges or deposits twice", () => {
    const s = fixture();
    expect(parseUSDC("12.500001")).toBe(12500001n);
    expect(budgetBounds(s)).toMatchObject({
      minimum: 4500000n,
      maximum: 16500000n,
    });
    expect(validateBudget(s, "12", "5")).toMatchObject({
      remaining: 12000000n,
      total: 14500000n,
    });
    expect(() => validateBudget(s, "17", "0")).toThrow("at most");
    expect(() => validateBudget(s, "4", "0")).toThrow("already reserved");
    expect(() => validateBudget(s, "9", "5")).toThrow("exceed your budget");
    expect(() => validateBudget(s, "16", "12.1")).toThrow(
      "funds in your wallet",
    );
    expect(() => validateBudget(s, "12", "4.9")).toThrow("minimum");
  });
  it.each(["review", "failed", "stale", "sync"] as const)(
    "blocks %s instead of guessing",
    (scenario) => {
      expect(() => validateBudget(fixture(scenario), "12", "0")).toThrow();
    },
  );
  it("keeps pending amounts within existing escrow", () => {
    expect(budgetBounds(fixture("pending"))).toMatchObject({
      minimum: 4500000n,
      maximum: 16500000n,
    });
  });
  it("simulates separate acknowledgements and exact deposits without double spending", async () => {
    const api = demoAPI();
    let setup = SetupSchema.parse(
      await api.setup!({
        operation: "prepare",
        budget: "12000000",
        deposit: "5000000",
      }),
    );
    const p = setup.plan!;
    expect((await api.read()).limits.total).toBe("10000000");
    const approval = {
      operation: "approve" as const,
      id: p.id,
      digest: p.digest,
    };
    expect((await api.setup!(approval)).plan?.state).toBe(
      "permissions_pending",
    );
    expect((await api.setup!(approval)).plan?.state).toBe(
      "permissions_pending",
    );
    expect((await api.read()).balance.wallet).toBe("12000000");
    setup = await api.setup!({ operation: "read" });
    expect(setup.plan?.state).toBe("funding_review");
    expect((await api.read()).limits.total).toBe("14500000");
    const f = setup.plan!.funding!;
    await api.setup!({ operation: "deposit", id: f.id, digest: f.digest });
    expect((await api.read()).balance.wallet).toBe("7000000");
    expect((await api.read()).accounting.available).toBe("9499999");
    await expect(
      api.setup!({ operation: "deposit", id: f.id, digest: f.digest }),
    ).rejects.toThrow();
    expect((await api.refresh()).balance.wallet).toBe("7000000");
  });
  it("cancels a review without changing approval or balances", async () => {
    const api = demoAPI();
    const before = await api.read();
    const { plan: p } = await api.setup!({
      operation: "prepare",
      budget: "12000000",
      deposit: "0",
    });
    await api.setup!({ operation: "cancel", id: p!.id, digest: p!.digest });
    expect(await api.read()).toEqual(before);
  });
});
