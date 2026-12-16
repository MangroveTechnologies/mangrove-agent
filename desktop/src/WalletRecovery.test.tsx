import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { fixture } from "./demo";
import { SnapshotSchema, type Snapshot } from "./model";
import { WalletRecovery } from "./WalletRecovery";

afterEach(cleanup);
const now = Date.now();
function recovered(): Snapshot {
  const s = fixture();
  s.recovery = {
    state: "verified",
    checkedAt: Math.floor(now / 1000),
    expiresAt: Math.floor(now / 1000) + 60,
    permissionRequired: true,
    errorCode: null,
    channels: [
      {
        id: "0x" + "aa".repeat(32),
        state: "ready",
        available: "4800000",
        charged: "200000",
        reserved: "0",
        signedCeiling: "200000",
        verified: true,
      },
    ],
  };
  return s;
}
function show(snapshot: Snapshot, time = now, disconnected = false) {
  const onRefresh = vi.fn(async () => {}),
    onSetup = vi.fn(),
    onEscrow = vi.fn();
  const view = render(
    <WalletRecovery
      snapshot={snapshot}
      now={time}
      busy={false}
      disconnected={disconnected}
      onRefresh={onRefresh}
      onSetup={onSetup}
      onEscrow={onEscrow}
    />,
  );
  return { ...view, onRefresh, onSetup, onEscrow };
}
it("shows recovered credit and prior charges without approving new spending or a deposit", () => {
  const { onRefresh, onSetup, onEscrow } = show(recovered());
  expect(screen.getByText("4.8 USDC")).toBeInTheDocument();
  expect(screen.getByText("0.2 USDC")).toBeInTheDocument();
  expect(
    screen.getByText(/Spending permission is required for this installation/),
  ).toBeInTheDocument();
  expect(onSetup).not.toHaveBeenCalled();
  expect(onEscrow).not.toHaveBeenCalled();
  expect(onRefresh).not.toHaveBeenCalled();
  fireEvent.click(
    screen.getByRole("button", { name: "Review spending permission" }),
  );
  expect(onSetup).toHaveBeenCalledTimes(1);
  expect(onRefresh).not.toHaveBeenCalled();
});
it("keeps a failed channel separate from verified recovery amounts", () => {
  const s = recovered();
  s.recovery!.state = "partial";
  s.recovery!.channels.push({
    id: "0x" + "bb".repeat(32),
    state: "review",
    available: null,
    charged: "10000",
    reserved: "10000",
    signedCeiling: "20000",
    verified: false,
  });
  show(s);
  expect(screen.getByText("4.8 USDC")).toBeInTheDocument();
  expect(screen.getByText("Not verified")).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Review spending permission" }),
  ).toBeDisabled();
  expect(
    screen.getByRole("button", { name: "Review existing escrow" }),
  ).toBeEnabled();
});
it("expires recovered amounts locally and does not retry in a loop", () => {
  const s = recovered();
  const { onRefresh } = show(s, s.recovery!.expiresAt! * 1000);
  expect(screen.queryByText("4.8 USDC")).not.toBeInTheDocument();
  expect(screen.queryByText("0.2 USDC")).not.toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Review spending permission" }),
  ).toBeDisabled();
  expect(onRefresh).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Check existing funds" }));
  expect(onRefresh).toHaveBeenCalledTimes(1);
});
it.each(["review", "pending", "withdrawing"] as const)(
  "labels known %s funds as restricted rather than usable credit",
  (state) => {
    const s = recovered();
    s.recovery!.channels[0].state = state;
    show(s);
    expect(screen.getByText("Restricted escrow")).toBeInTheDocument();
    expect(screen.queryByText("Available credit")).not.toBeInTheDocument();
    expect(screen.getByText("4.8 USDC")).toBeInTheDocument();
  },
);
it("never reports unavailable recovery as an empty escrow", () => {
  const s = recovered();
  s.recovery = {
    ...s.recovery!,
    state: "unavailable",
    channels: [],
    errorCode: "RECOVERY_UNAVAILABLE",
  };
  show(s);
  expect(
    screen.getByText("Existing escrow could not be verified"),
  ).toBeInTheDocument();
  expect(
    screen.queryByText(/No escrow channels are recorded/),
  ).not.toBeInTheDocument();
  expect(
    screen.getByText(/Existing escrow is not assumed empty/),
  ).toBeInTheDocument();
});
it("fails closed on disconnect even while a previous receipt is fresh", () => {
  show(recovered(), now, true);
  expect(screen.queryByText("4.8 USDC")).not.toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Review spending permission" }),
  ).toBeDisabled();
});
it("accepts only the public recovery projection with exact integer amounts", () => {
  const s = recovered();
  expect(SnapshotSchema.parse(s).recovery?.channels[0].charged).toBe("200000");
  expect(() =>
    SnapshotSchema.parse({
      ...s,
      recovery: { ...s.recovery, secret: "never" },
    }),
  ).toThrow();
  expect(() =>
    SnapshotSchema.parse({
      ...s,
      recovery: {
        ...s.recovery,
        channels: [{ ...s.recovery!.channels[0], charged: 200000 }],
      },
    }),
  ).toThrow();
});

it("shows the failed accounting diagnostic and keeps new permission disabled", () => {
  const s = recovered();
  s.recovery = {
    ...s.recovery!,
    state: "unavailable",
    channels: [],
    checkedAt: null,
    expiresAt: null,
    errorCode: "ACCOUNTING_TRANSPORT_UNAVAILABLE",
  };
  const { onRefresh, onSetup } = show(s);
  expect(
    screen.getByText(/Reference: ACCOUNTING_TRANSPORT_UNAVAILABLE/),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Review spending permission" }),
  ).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Check existing funds" }));
  expect(onRefresh).toHaveBeenCalledTimes(1);
  expect(onSetup).not.toHaveBeenCalled();
});

it("explains when the backend needs a recovery update rather than another deposit", () => {
  const s = recovered();
  s.recovery = {
    ...s.recovery!,
    state: "unavailable",
    channels: [],
    expiresAt: null,
    errorCode: "ACCOUNTING_RECOVERY_UNSUPPORTED",
  };
  show(s);
  expect(
    screen.getByText(/connected service needs a wallet-recovery update/),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Review spending permission" }),
  ).toBeDisabled();
});
