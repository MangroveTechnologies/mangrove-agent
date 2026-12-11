import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { demoAPI, type DesktopAPI } from "./api";
import { useDesktop } from "./useDesktop";
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.useRealTimers();
});
describe("desktop custody boundary", () => {
  it("renders top navigation and keeps sensitive actions as a handoff", async () => {
    const api = demoAPI(),
      open = vi.spyOn(api, "openProtected");
    const factory = vi.fn(async () => api);
    render(<App factory={factory} />);
    await screen.findByText("How your limit is used");
    const nav = screen.getByRole("navigation", { name: "Main navigation" });
    fireEvent.click(
      within(nav).getByRole("button", { name: "Wallet & limits" }),
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(
      screen.getByLabelText("Remaining spending budget (USDC)"),
    ).toBeInTheDocument();
    expect(open).not.toHaveBeenCalled();
    fireEvent.click(within(nav).getByRole("button", { name: "Wallets" }));
    fireEvent.click(screen.getByRole("button", { name: "Import wallet" }));
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(
      screen.queryByRole("button", { name: "Confirm backup" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Use for payments" }),
    ).toHaveLength(1);
    expect(screen.getByAltText("Mangrove logo")).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Next refresh scenario"),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Balance reads")).not.toBeInTheDocument();
    expect(screen.queryByText("Sample data only")).not.toBeInTheDocument();
    expect(document.querySelector(".titlebar")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Open protected wallet" }),
    ).not.toBeInTheDocument();
  });
  it("scenario changes wait for refresh; failure preserves last known balance", async () => {
    vi.stubEnv("VITE_PREVIEW_CONTROLS", "1");
    const api = demoAPI();
    render(<App factory={vi.fn(async () => api)} />);
    await screen.findByText("How your limit is used");
    fireEvent.change(screen.getByLabelText("Next refresh scenario"), {
      target: { value: "failed" },
    });
    expect(
      screen.queryByText("Could not refresh wallet balance"),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Refresh balance" }));
    await screen.findByText("Could not refresh wallet balance");
    expect(
      screen.getByText("Last known · not a fresh balance"),
    ).toBeInTheDocument();
    expect(screen.getAllByText(/Last checked .*refresh to verify/)).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Open Claude" })).toBeDisabled();
  });
  it("polls status but not balances during 70 idle seconds", async () => {
    vi.useFakeTimers();
    const api = demoAPI(),
      refresh = vi.spyOn(api, "refresh"),
      read = vi.spyOn(api, "read");
    const factory = vi.fn(async () => api);
    const { result } = renderHook(() => useDesktop(factory));
    await act(async () => {
      await Promise.resolve();
    });
    expect(refresh).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(70000);
    });
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(read.mock.calls.length).toBeGreaterThan(0);
    await act(async () => {
      await result.current.refresh();
    });
    expect(refresh).toHaveBeenCalledTimes(2);
  });
  it("does not silently fall back to demo and supports initialization retry", async () => {
    const api = demoAPI();
    const factory = vi
      .fn<() => Promise<DesktopAPI>>()
      .mockRejectedValueOnce(new Error("private detail"))
      .mockResolvedValue(api);
    render(<App factory={factory} />);
    await screen.findByText("Connection unavailable");
    expect(screen.queryByText("Sample data only")).not.toBeInTheDocument();
    expect(screen.queryByText("private detail")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry connection" }));
    await screen.findByText("How your limit is used");
  });
  it("discards a result after unmount", async () => {
    let finish!: (s: Awaited<ReturnType<DesktopAPI["refresh"]>>) => void;
    const api = demoAPI();
    const result = await api.read();
    const refresh = vi.spyOn(api, "refresh").mockImplementation(
      () =>
        new Promise((r) => {
          finish = r;
        }),
    );
    const factory = vi.fn(async () => api);
    const hook = renderHook(() => useDesktop(factory));
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
    hook.unmount();
    await act(async () => {
      finish(result);
    });
    expect(refresh).toHaveBeenCalledTimes(1);
  });
});

it("consumes a wallet-change refresh trigger even when that refresh fails", async () => {
  vi.useFakeTimers();
  const api = demoAPI();
  const first = await api.read();
  let current = first;
  const refresh = vi
    .spyOn(api, "refresh")
    .mockResolvedValueOnce(first)
    .mockRejectedValue(new Error("offline"));
  vi.spyOn(api, "read").mockImplementation(async () => current);
  const factory = vi.fn(async () => api);
  renderHook(() => useDesktop(factory));
  await act(async () => {
    await Promise.resolve();
  });
  current = { ...first, selectedWallet: "0x" + "22".repeat(20) };
  await act(async () => {
    await vi.advanceTimersByTimeAsync(20000);
  });
  expect(refresh).toHaveBeenCalledTimes(2);
});
