import { beforeEach, expect, it, vi } from "vitest";
vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(), isTauri: vi.fn() }));
import { invoke, isTauri } from "@tauri-apps/api/core";
import { connect } from "./api";
import { fixture } from "./demo";
beforeEach(() => {
  vi.mocked(invoke).mockReset();
  vi.mocked(isTauri).mockReturnValue(true);
});
it("never substitutes sample data when a native mode lookup fails", async () => {
  vi.mocked(invoke).mockRejectedValue(new Error("refused"));
  await expect(connect()).rejects.toThrow();
  expect(invoke).toHaveBeenCalledExactlyOnceWith("desktop_mode");
});
it("calls only fixed native reads and rejects a secret-bearing projection", async () => {
  vi.mocked(invoke)
    .mockResolvedValueOnce("protected")
    .mockResolvedValueOnce({ ...fixture(), signature: "redacted-test-marker" });
  const api = await connect();
  await expect(api.read()).rejects.toThrow();
  expect(invoke).toHaveBeenLastCalledWith("read_snapshot");
  expect(api.selectDemoWallet).toBeUndefined();
  expect(api.setScenario).toBeUndefined();
});
it("a browser preview never invokes native custody", async () => {
  vi.mocked(isTauri).mockReturnValue(false);
  const api = await connect();
  await api.refresh();
  await expect(api.openProtected()).rejects.toThrow("preview");
  expect(invoke).not.toHaveBeenCalled();
});
it("serializes native reads and exact setup calls without retrying failed decisions", async () => {
  let release!: (value: unknown) => void;
  vi.mocked(invoke)
    .mockResolvedValueOnce("protected")
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    )
    .mockRejectedValueOnce(new Error("uncertain"))
    .mockResolvedValueOnce(fixture());
  const api = await connect();
  const read = api.read();
  const decision = api.setup!({
    operation: "approve",
    id: "original",
    digest: "reviewed",
  });
  await Promise.resolve();
  expect(invoke).toHaveBeenCalledTimes(2);
  release(fixture());
  await read;
  await expect(decision).rejects.toThrow("uncertain");
  await api.read();
  expect(
    vi.mocked(invoke).mock.calls.filter(([name]) => name === "wallet_setup"),
  ).toEqual([
    [
      "wallet_setup",
      { request: { operation: "approve", id: "original", digest: "reviewed" } },
    ],
  ]);
});
it("uses only public fields when opening a native private import dialog", async () => {
  vi.mocked(invoke)
    .mockResolvedValueOnce("protected")
    .mockResolvedValueOnce({ state: "requested" });
  const api = await connect();
  expect(
    await api.walletAction!({ operation: "import", chainId: 84532 }),
  ).toEqual({ state: "requested" });
  expect(invoke).toHaveBeenLastCalledWith("wallet_action", {
    request: { operation: "import", chainId: 84532 },
  });
});
it("binds a native wallet selection to the displayed token", async () => {
  vi.mocked(invoke)
    .mockResolvedValueOnce("protected")
    .mockResolvedValueOnce({ ...fixture(), selectionToken: "changed" });
  const api = await connect();
  await expect(
    api.selectWallet!("0x" + "22".repeat(20), "old"),
  ).rejects.toThrow("Selection changed");
  expect(
    vi.mocked(invoke).mock.calls.some(([name]) => name === "wallet_action"),
  ).toBe(false);
});
