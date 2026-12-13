import {
  act,
  cleanup,
  renderHook,
  render,
  screen,
  fireEvent,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "./App";
import { demoAPI } from "./api";
import { useDesktop } from "./useDesktop";
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.useRealTimers();
});
it("refreshes an imported fourth wallet once after 70 idle seconds", async () => {
  vi.useFakeTimers();
  const api = demoAPI();
  await api.walletAction!({ operation: "create", chainId: 84532 });
  const imported = await api.walletAction!({
    operation: "import",
    chainId: 84532,
  });
  await api.walletAction!({
    operation: "confirm",
    chainId: 84532,
    address: imported.address!,
  });
  const factory = async () => api;
  const { result } = renderHook(() => useDesktop(factory));
  await act(async () => {
    await Promise.resolve();
  });
  await act(async () => {
    await result.current.selectWallet(imported.address!);
  });
  const count = result.current.reads;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(70000);
  });
  expect(result.current.reads).toBe(count);
  await act(async () => {
    await result.current.refresh();
  });
  expect(result.current.reads).toBe(count + 1);
  expect(result.current.snapshot?.selectedWallet).toBe(imported.address);
});
it("retains an explicit refresh clicked during an outstanding status read", async () => {
  vi.useFakeTimers();
  const api = demoAPI(),
    snapshot = await api.read();
  let release!: () => void;
  api.read = vi.fn(
    () =>
      new Promise<typeof snapshot>((resolve) => {
        release = () => resolve(snapshot);
      }),
  );
  const refresh = vi.spyOn(api, "refresh");
  const factory = async () => api;
  const { result } = renderHook(() => useDesktop(factory));
  await act(async () => {
    await Promise.resolve();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000);
  });
  expect(result.current.busy).toBe(true);
  await act(async () => {
    await result.current.refresh();
  });
  await act(async () => {
    release();
  });
  expect(refresh).toHaveBeenCalledTimes(2);
  expect(result.current.reads).toBe(2);
});

it("updates the visible counter and timestamp together on Wallet 4", async () => {
  vi.stubEnv("VITE_PREVIEW_CONTROLS", "1");
  vi.useFakeTimers();
  const api = demoAPI();
  await api.walletAction!({ operation: "create", chainId: 84532 });
  const fourth = await api.walletAction!({
    operation: "import",
    chainId: 84532,
  });
  await api.walletAction!({
    operation: "confirm",
    chainId: 84532,
    address: fourth.address!,
  });
  await api.selectWallet!(fourth.address!, (await api.read()).selectionToken!);
  const factory = async () => api;
  render(<App factory={factory} />);
  await act(async () => {
    await Promise.resolve();
  });
  const counter = screen.getByLabelText("Balance reads");
  const previous = (await api.read()).balance.checkedAt;
  expect(counter).toHaveTextContent("1");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(70000);
  });
  expect(counter).toHaveTextContent("1");
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Refresh balance" }));
  });
  expect(counter).toHaveTextContent("2");
  expect((await api.read()).balance.checkedAt!).toBeGreaterThan(previous!);
});
it("counts a failed refresh attempt and does not retry it on idle status ticks", async () => {
  vi.useFakeTimers();
  const api = demoAPI(),
    factory = async () => api;
  const { result } = renderHook(() => useDesktop(factory));
  await act(async () => {
    await Promise.resolve();
  });
  const refresh = vi
    .spyOn(api, "refresh")
    .mockRejectedValue(new Error("synthetic failure"));
  await act(async () => {
    await result.current.refresh();
  });
  expect(result.current.reads).toBe(2);
  expect(result.current.error).not.toBeNull();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(70000);
  });
  expect(refresh).toHaveBeenCalledTimes(1);
  expect(result.current.reads).toBe(2);
});

it("does not treat expired channel inventory as a new selection or refresh it every minute", async () => {
  vi.useFakeTimers();
  const api = demoAPI();
  let current = await api.read();
  const refresh = vi.spyOn(api, "refresh").mockImplementation(async () => {
    current = {
      ...current,
      balance: { ...current.balance, checkedAt: Math.floor(Date.now() / 1000) },
      accounting: {
        ...current.accounting,
        state: "current",
        expiresAt: Math.floor(Date.now() / 1000) + 60,
      },
    };
    return structuredClone(current);
  });
  vi.spyOn(api, "read").mockImplementation(async () => {
    const expired = current.accounting.expiresAt! * 1000 <= Date.now();
    return expired
      ? {
          ...structuredClone(current),
          channels: [],
          accounting: {
            ...current.accounting,
            state: "stale",
            available: null,
          },
          blockingReasons: ["accounting_not_current"],
        }
      : structuredClone(current);
  });
  const factory = async () => api;
  const { result } = renderHook(() => useDesktop(factory));
  await act(async () => {
    await Promise.resolve();
  });
  const checked = result.current.snapshot!.balance.checkedAt;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(190000);
  });
  expect(refresh).toHaveBeenCalledTimes(1);
  expect(result.current.snapshot!.balance.checkedAt).toBe(checked);
  expect(result.current.snapshot!.accounting.state).toBe("stale");
  expect(result.current.snapshot!.channels).toEqual([]);
  expect(result.current.lastAccounting!.accounting.available).toBe("4500000");
  await act(async () => {
    await result.current.refresh();
  });
  expect(refresh).toHaveBeenCalledTimes(2);
  expect(result.current.snapshot!.accounting.state).toBe("current");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(130000);
  });
  expect(refresh).toHaveBeenCalledTimes(2);
});

it("keeps expiry neutral and cached money display-only through repeated idle ticks", async () => {
  vi.useFakeTimers();
  const api = demoAPI();
  const saved = await api.read();
  saved.accounting.expiresAt = Math.floor(Date.now() / 1000) + 60;
  vi.spyOn(api, "refresh").mockResolvedValue(saved);
  vi.spyOn(api, "read").mockImplementation(async () => ({
    ...saved,
    accounting: { ...saved.accounting, state: "stale", available: null },
    blockingReasons: ["accounting_not_current"],
  }));
  render(<App factory={async () => api} />);
  await act(async () => {
    await Promise.resolve();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(190000);
  });
  expect(api.refresh).toHaveBeenCalledTimes(1);
  expect(
    screen.getByText("Balances are from your last check").closest("section"),
  ).toHaveClass("info");
  expect(screen.queryByText("Tool credit needs verification")).toBeNull();
  expect(screen.getAllByText(/Last checked .*refresh to verify/)).toHaveLength(
    2,
  );
  expect(screen.getByRole("button", { name: "Open Claude" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Dismiss notification" }));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(120000);
  });
  expect(screen.queryByText("Balances are from your last check")).toBeNull();
  expect(api.refresh).toHaveBeenCalledTimes(1);
});

it("refreshes once for a real channel selection token change even with no verified inventory", async () => {
  vi.useFakeTimers();
  const api = demoAPI();
  let current = await api.read();
  vi.spyOn(api, "read").mockImplementation(async () =>
    structuredClone(current),
  );
  const refresh = vi
    .spyOn(api, "refresh")
    .mockImplementation(async () => structuredClone(current));
  const factory = async () => api;
  renderHook(() => useDesktop(factory));
  await act(async () => {
    await Promise.resolve();
  });
  current = {
    ...current,
    selectionToken: "new-channel-selection",
    channels: [],
  };
  await act(async () => {
    await vi.advanceTimersByTimeAsync(70000);
  });
  expect(refresh).toHaveBeenCalledTimes(2);
  current = { ...current, selectionState: "waiting_for_agent" };
  await act(async () => {
    await vi.advanceTimersByTimeAsync(70000);
  });
  expect(refresh).toHaveBeenCalledTimes(2);
});
