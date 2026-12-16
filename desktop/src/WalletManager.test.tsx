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
import { WalletManager } from "./WalletManager";
import { fixture } from "./demo";
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
it("discards a late import result after the active network changes", async () => {
  const api = demoAPI();
  api.mode = "protected";
  let finish!: (value: { state: "completed"; address: string }) => void;
  api.privateWalletAction = vi.fn(
    () =>
      new Promise<{ state: "completed"; address: string }>((resolve) => {
        finish = resolve;
      }),
  );
  const props = {
    api,
    snapshot: fixture(),
    onSelect: vi.fn(async () => {}),
    onReload: vi.fn(async () => {}),
    onSetup: vi.fn(),
  };
  const { rerender } = render(<WalletManager {...props} />);
  fireEvent.click(screen.getByRole("button", { name: "Import wallet" }));
  fireEvent.change(screen.getByLabelText("Recovery phrase or private key"), {
    target: { value: "synthetic-marker" },
  });
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", {
      name: "Import wallet",
    }),
  );
  rerender(
    <WalletManager
      {...props}
      snapshot={{ ...props.snapshot, chainId: 8453 }}
    />,
  );
  await act(async () =>
    finish({ state: "completed", address: props.snapshot.wallets[0].address }),
  );
  expect(props.onSelect).not.toHaveBeenCalled();
  expect(props.onReload).not.toHaveBeenCalled();
  expect(screen.queryByText(/Wallet imported:/)).not.toBeInTheDocument();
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
it("checks an imported wallet once after backup confirmation without approving spending", async () => {
  const api = demoAPI();
  const select = api.selectWallet!;
  api.selectWallet = vi.fn(select);
  const setup = api.setup!;
  api.setup = vi.fn(setup);
  render(<App factory={async () => api} />);
  await screen.findByText("How your limit is used");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallets",
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Import wallet" }));
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Import sample wallet" }));
  await screen.findByText("Wallet 3");
  expect(api.selectWallet).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Confirm backup" }));
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(
    screen.getByRole("button", { name: "Confirm independent backup" }),
  );
  await screen.findByText("Wallet 3 · selected");
  expect(api.selectWallet).toHaveBeenCalledTimes(1);
  expect(api.setup).not.toHaveBeenCalled();
  const imported = await api.read();
  expect(imported.limits.total).toBe("0");
  expect(imported.planState).not.toBe("funding_requested");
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

it("opens an empty active profile at wallet onboarding", async () => {
  const api = demoAPI(),
    read = api.read;
  api.read = async () => ({
    ...(await read()),
    wallets: [],
    selectedWallet: null,
  });
  api.refresh = api.read;
  render(<App factory={async () => api} />);
  await screen.findByText("No wallets yet");
  expect(screen.getByRole("button", { name: "Create wallet" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Import wallet" })).toBeEnabled();
});

it("imports in the protected app, clears input and never opens the legacy dialog", async () => {
  const api = demoAPI();
  api.mode = "protected";
  api.walletAction = vi.fn();
  let finish!: (value: { state: "completed"; address: string }) => void;
  api.privateWalletAction = vi.fn(
    () =>
      new Promise<{ state: "completed"; address: string }>((resolve) => {
        finish = resolve;
      }),
  );
  render(<App factory={async () => api} />);
  await screen.findByText("How your limit is used");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallets",
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Import wallet" }));
  const input = screen.getByLabelText(
    "Recovery phrase or private key",
  ) as HTMLInputElement;
  expect(input.type).toBe("password");
  fireEvent.change(input, { target: { value: "synthetic-import-marker" } });
  fireEvent.click(screen.getByRole("checkbox"));
  const submit = within(screen.getByRole("dialog")).getByRole("button", {
    name: "Import wallet",
  });
  fireEvent.click(submit);
  fireEvent.click(submit);
  expect(input.value).toBe("");
  expect(api.privateWalletAction).toHaveBeenCalledTimes(1);
  expect(api.walletAction).not.toHaveBeenCalled();
  await act(async () =>
    finish({ state: "completed", address: "0x" + "33".repeat(20) }),
  );
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(document.body.textContent).not.toContain("synthetic-import-marker");
});

it("clears private import input on blur and cancellation", async () => {
  const api = demoAPI();
  api.mode = "protected";
  api.privateWalletAction = vi.fn();
  render(<App factory={async () => api} />);
  await screen.findByText("How your limit is used");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallets",
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Import wallet" }));
  const input = screen.getByLabelText(
    "Recovery phrase or private key",
  ) as HTMLInputElement;
  fireEvent.change(input, { target: { value: "synthetic-marker" } });
  fireEvent.blur(window);
  expect(input.value).toBe("");
  fireEvent.change(input, { target: { value: "synthetic-marker" } });
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }),
  );
  expect(input.value).toBe("");
  expect(api.privateWalletAction).not.toHaveBeenCalled();
});

it("masks recovery and discards it on blur without placing it in a snapshot", async () => {
  vi.spyOn(document, "hasFocus").mockReturnValue(true);
  const api = demoAPI();
  api.mode = "protected";
  const reply = {
    state: "completed" as const,
    secret: "synthetic-recovery-marker",
  };
  api.privateWalletAction = vi.fn(async () => reply);
  render(<App factory={async () => api} />);
  await screen.findByText("How your limit is used");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallets",
    }),
  );
  fireEvent.click(
    screen.getAllByRole("button", { name: "View recovery phrase" })[0],
  );
  fireEvent.click(
    screen.getByRole("button", { name: "View recovery information" }),
  );
  const field = (await screen.findByLabelText(
    "Recovery information",
  )) as HTMLInputElement;
  expect(field.type).toBe("password");
  expect(reply.secret).toBe("");
  fireEvent.click(screen.getByRole("button", { name: "Reveal" }));
  expect(field.type).toBe("text");
  fireEvent.blur(window);
  expect(
    screen.queryByLabelText("Recovery information"),
  ).not.toBeInTheDocument();
  expect(JSON.stringify(await api.read())).not.toContain(
    "synthetic-recovery-marker",
  );
  vi.restoreAllMocks();
});

it("expires recovery information and discards a late response after focus loss", async () => {
  vi.spyOn(document, "hasFocus").mockReturnValue(true);
  const api = demoAPI();
  api.mode = "protected";
  let finish!: (value: { state: "completed"; secret: string }) => void;
  api.privateWalletAction = vi.fn(
    () =>
      new Promise<{ state: "completed"; secret: string }>((resolve) => {
        finish = resolve;
      }),
  );
  render(<App factory={async () => api} />);
  await screen.findByText("How your limit is used");
  fireEvent.click(
    within(screen.getByRole("navigation")).getByRole("button", {
      name: "Wallets",
    }),
  );
  fireEvent.click(
    screen.getAllByRole("button", { name: "View recovery phrase" })[0],
  );
  fireEvent.click(
    screen.getByRole("button", { name: "View recovery information" }),
  );
  fireEvent.blur(window);
  const late = { state: "completed" as const, secret: "synthetic-late-marker" };
  await act(async () => finish(late));
  expect(late.secret).toBe("");
  expect(
    screen.queryByLabelText("Recovery information"),
  ).not.toBeInTheDocument();
  vi.useFakeTimers();
  fireEvent.click(
    screen.getByRole("button", { name: "View recovery information" }),
  );
  await act(async () =>
    finish({ state: "completed", secret: "synthetic-recovery-marker" }),
  );
  expect(screen.getByLabelText("Recovery information")).toBeInTheDocument();
  await act(async () => vi.advanceTimersByTimeAsync(60000));
  expect(
    screen.queryByLabelText("Recovery information"),
  ).not.toBeInTheDocument();
  vi.restoreAllMocks();
});
