import {
  act,
  cleanup,
  render,
  screen,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import { afterEach, it, expect, vi } from "vitest";
import { App } from "./App";
import { demoAPI } from "./api";
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllEnvs();
});
it.each([
  [84532, "Base Sepolia · Test USDC"],
  [8453, "Base Mainnet · Real USDC"],
])("labels balances with the protected network %s", async (chainId, label) => {
  const api = demoAPI();
  const snapshot = { ...(await api.read()), chainId: Number(chainId) };
  vi.spyOn(api, "read").mockResolvedValue(snapshot);
  vi.spyOn(api, "refresh").mockResolvedValue(snapshot);
  render(<App factory={async () => api} />);
  await waitFor(() =>
    expect(screen.getByLabelText("Wallet network")).toHaveTextContent(
      String(label),
    ),
  );
});
it("dismisses a notice without changing wallet eligibility; new warnings reappear", async () => {
  vi.stubEnv("VITE_PREVIEW_CONTROLS", "1");
  const api = demoAPI();
  const open = vi.spyOn(api, "openClaude");
  render(<App factory={async () => api} />);
  const launch = await screen.findByRole("button", { name: "Open Claude" });
  await waitFor(() => expect(launch).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Dismiss notification" }));
  expect(
    screen.queryByText("Funds and permission checks are current"),
  ).toBeNull();
  expect(launch).toBeEnabled();
  fireEvent.change(screen.getByLabelText("Next refresh scenario"), {
    target: { value: "empty" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Refresh balance" }));
  await screen.findByText("Your escrow is empty");
  expect(launch).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Dismiss notification" }));
  expect(launch).toBeDisabled();
  fireEvent.click(launch);
  expect(open).not.toHaveBeenCalled();
});
it("passes the displayed wallet and acknowledgement token once to the checked launcher", async () => {
  const api = demoAPI();
  let finish!: () => void;
  const open = vi.spyOn(api, "openClaude").mockImplementation(
    () =>
      new Promise<void>((resolve) => {
        finish = resolve;
      }),
  );
  render(<App factory={async () => api} />);
  const button = await screen.findByRole("button", { name: "Open Claude" });
  await waitFor(() => expect(button).toBeEnabled());
  const s = await api.read();
  fireEvent.click(button);
  fireEvent.click(button);
  expect(open).toHaveBeenCalledExactlyOnceWith(
    s.selectedWallet,
    s.chainId,
    s.selectionToken,
  );
  finish();
  await screen.findByText("Preview only: no Terminal was opened.");
});

it("keeps a ready wallet launchable during read-only background status checks", async () => {
  const api = demoAPI();
  const current = await api.read();
  let release!: () => void;
  vi.spyOn(api, "read").mockImplementation(
    () =>
      new Promise((resolve) => {
        release = () => resolve(current);
      }),
  );
  vi.useFakeTimers();
  const factory = async () => api;
  render(<App factory={factory} />);
  await act(async () => {
    await Promise.resolve();
  });
  const button = screen.getByRole("button", { name: "Open Claude" });
  expect(button).toBeEnabled();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000);
  });
  expect(api.read).toHaveBeenCalledTimes(1);
  expect(button).toBeEnabled();
  await act(async () => {
    release();
  });
  expect(button).toBeEnabled();
  vi.useRealTimers();
});

it("reenables Claude after returning from an ineligible wallet and receiving acknowledgement", async () => {
  vi.useFakeTimers();
  const api = demoAPI();
  const original = (await api.read()).selectedWallet!;
  const added = await api.walletAction!({
    operation: "create",
    chainId: 84532,
  });
  await api.walletAction!({
    operation: "confirm",
    chainId: 84532,
    address: added.address!,
  });
  const factory = async () => api;
  render(<App factory={factory} />);
  await act(async () => {
    await Promise.resolve();
  });
  const launch = screen.getByRole("button", { name: "Open Claude" });
  expect(launch).toBeEnabled();
  await act(async () => {
    fireEvent.change(screen.getByLabelText("Payment wallet"), {
      target: { value: added.address! },
    });
  });
  expect(launch).toBeDisabled();
  await act(async () => {
    fireEvent.change(screen.getByLabelText("Payment wallet"), {
      target: { value: original },
    });
  });
  expect(launch).toBeDisabled();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000);
  });
  expect(launch).toBeEnabled();
});

it("shows escrow credit and unspent allowance without suggesting blocked funds are spendable", async () => {
  const api = demoAPI();
  const snapshot = await api.read();
  snapshot.limits.total = "8000000";
  snapshot.limits.committed = "11000000";
  snapshot.limits.spent = "145000";
  snapshot.limits.fees = "2";
  snapshot.accounting.available = "4854999";
  snapshot.blockingReasons = ["commitments_exceed_allowance"];
  vi.spyOn(api, "read").mockResolvedValue(snapshot);
  vi.spyOn(api, "refresh").mockResolvedValue(snapshot);
  render(<App factory={async () => api} />);
  await screen.findByText("Payments blocked: commitments exceed the limit");
  expect(
    screen.getByText(/11 USDC committed \/ 8 USDC approved/),
  ).toBeVisible();
  expect(screen.getByText("In selected escrow")).toBeVisible();
  expect(screen.getByText("Unspent allowance")).toBeVisible();
  expect(
    screen.getByText("Payments blocked · funds remain in escrow"),
  ).toBeVisible();
  expect(
    screen.getByText("Payments blocked · approved limit minus charges"),
  ).toBeVisible();
  expect(screen.queryByText("Available for tools")).toBeNull();
  expect(screen.getByRole("button", { name: "Open Claude" })).toBeDisabled();
});

it.each(["needs_review", "funding_finalizing"] as const)(
  "shows %s on Escrow and does not unlock Claude without verified credit",
  async (planState) => {
    const api = demoAPI();
    const snapshot = await api.read();
    snapshot.planState = planState;
    snapshot.selectionState = "sync_failed";
    snapshot.accounting.state = "stale";
    snapshot.accounting.available = null;
    snapshot.channels = [];
    snapshot.blockingReasons = [
      "accounting_not_current",
      "wallet_acknowledgement_required",
    ];
    vi.spyOn(api, "read").mockResolvedValue(snapshot);
    vi.spyOn(api, "refresh").mockResolvedValue(snapshot);
    render(<App factory={async () => api} />);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Open Claude" }),
      ).toBeDisabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: /^Escrow$/ }));
    expect(
      screen.getByText(
        planState === "needs_review"
          ? "Deposit setup needs review"
          : "Deposit finalizing",
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "View original deposit" }),
    ).toBeEnabled();
    expect(snapshot.blockingReasons).toEqual([
      "accounting_not_current",
      "wallet_acknowledgement_required",
    ]);
  },
);

it("allows verified finalizing escrow with zero wallet cash", async () => {
  const api = demoAPI();
  const s = await api.read();
  s.planState = "funding_finalizing";
  s.balance.wallet = "0";
  vi.spyOn(api, "read").mockResolvedValue(s);
  vi.spyOn(api, "refresh").mockResolvedValue(s);
  render(<App factory={async () => api} />);
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Open Claude" })).toBeEnabled(),
  );
});

it.each(["zero_allowance", "exhausted", "submitted_only", "no_backup"])(
  "refuses Claude for %s",
  async (fault) => {
    const api = demoAPI();
    const s = await api.read();
    if (fault === "zero_allowance") s.limits.total = "0";
    if (fault === "exhausted") s.limits.remaining = "0";
    if (fault === "submitted_only") {
      s.planState = "funding_submitting";
      s.accounting.available = "0";
    }
    if (fault === "no_backup") s.wallets[0].backupConfirmed = false;
    vi.spyOn(api, "read").mockResolvedValue(s);
    vi.spyOn(api, "refresh").mockResolvedValue(s);
    render(<App factory={async () => api} />);
    await screen.findByText("How your limit is used");
    expect(screen.getByRole("button", { name: "Open Claude" })).toBeDisabled();
  },
);
