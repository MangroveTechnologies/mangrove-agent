import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "./App";
import { demoAPI } from "./api";
import { WalletResultSchema } from "./wallets";
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
it("creates an empty sample wallet, confirms backup, and selects its own balances", async () => {
  const api = demoAPI();
  render(<App factory={async () => api} />);
  await screen.findByText("How your limit is used");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallets",
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Create wallet" }));
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }),
  );
  expect((await api.read()).wallets).toHaveLength(2);
  fireEvent.click(screen.getByRole("button", { name: "Create wallet" }));
  fireEvent.click(screen.getByRole("button", { name: "Create sample wallet" }));
  await screen.findByText("Wallet 3");
  expect((await api.read()).selectedWallet).toBe("0x" + "11".repeat(20));
  const confirm = screen.getByRole("button", { name: "Confirm backup" });
  fireEvent.click(confirm);
  const dialog = screen.getByRole("dialog");
  const approve = within(dialog).getByRole("button", {
    name: "Confirm independent backup",
  });
  expect(approve).toBeDisabled();
  fireEvent.click(within(dialog).getByRole("checkbox"));
  fireEvent.click(approve);
  await waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Confirm backup" }),
    ).not.toBeInTheDocument(),
  );
  const panel = screen.getByText("Wallet 3").closest("section")!;
  fireEvent.click(
    within(panel).getByRole("button", { name: "Use for payments" }),
  );
  await screen.findByText("Wallet 3 · selected");
  const current = await api.read();
  expect(current.balance.wallet).toBe("0");
  expect(current.limits.total).toBe("0");
  expect(current.accounting.available).toBe("0");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallet & limits",
    }),
  );
  await screen.findByText(
    "Add USDC to this wallet on the selected network, then click Refresh balance.",
  );
});
it("import and recovery use public sample actions without a secret text field", async () => {
  const api = demoAPI();
  render(<App factory={async () => api} />);
  await screen.findByText("How your limit is used");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallets",
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Import wallet" }));
  expect(
    within(screen.getByRole("dialog")).queryByRole("textbox"),
  ).not.toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Import sample wallet" }),
  ).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Import sample wallet" }));
  await screen.findByText("Wallet 3");
  expect((await api.read()).wallets[2].backupConfirmed).toBe(false);
  fireEvent.click(
    screen.getAllByRole("button", { name: "View recovery phrase" })[2],
  );
  expect(screen.getByRole("dialog")).toHaveTextContent("no recovery phrase");
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});
it("keeps new wallet funds separate and waits for acknowledgement when switching back", async () => {
  vi.useFakeTimers();
  const api = demoAPI();
  const added = await api.walletAction!({
    operation: "create",
    chainId: 84532,
  });
  await api.walletAction!({
    operation: "confirm",
    chainId: 84532,
    address: added.address!,
  });
  const before = await api.read();
  await api.selectWallet!(added.address!, before.selectionToken!);
  expect((await api.refresh()).balance.wallet).toBe("0");
  api.setScenario!("funded");
  expect((await api.refresh()).balance.wallet).toBe("12000000");
  const current = await api.read();
  const restored = await api.selectWallet!(
    before.selectedWallet!,
    current.selectionToken!,
  );
  expect(restored.selectionState).toBe("waiting_for_agent");
  expect(restored.accounting.available).toBe("4500000");
  await vi.advanceTimersByTimeAsync(1001);
  expect((await api.read()).selectionState).toBe("ready");
  await expect(
    api.selectWallet!(added.address!, before.selectionToken!),
  ).rejects.toThrow("Selection changed");
});
it("never accepts secret-bearing wallet responses", () => {
  expect(() =>
    WalletResultSchema.parse({
      state: "completed",
      secret: "private-test-marker",
    }),
  ).toThrow();
});
it("duplicate create clicks submit one sample operation", async () => {
  const api = demoAPI(),
    original = api.walletAction!;
  let finish!: () => void;
  api.walletAction = vi.fn(async (request) => {
    await new Promise<void>((resolve) => {
      finish = resolve;
    });
    return original(request);
  });
  render(<App factory={async () => api} />);
  await screen.findByText("How your limit is used");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallets",
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Create wallet" }));
  const create = screen.getByRole("button", { name: "Create sample wallet" });
  fireEvent.click(create);
  fireEvent.click(create);
  expect(api.walletAction).toHaveBeenCalledTimes(1);
  await act(async () => finish());
  await screen.findByText("Wallet 3");
});
