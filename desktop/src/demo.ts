import { SnapshotSchema, type Snapshot, type Scenario } from "./model";
const primary = "0x" + "11".repeat(20),
  secondary = "0x" + "22".repeat(20),
  channel = "0x" + "44".repeat(32);
export function fixture(
  scenario: Scenario = "ready",
  selected = primary,
  previous?: Snapshot,
): Snapshot {
  const now = Math.floor(Date.now() / 1000),
    newWallet = selected === secondary,
    zero = scenario === "zero" || newWallet;
  const s: Snapshot = {
    version: 1,
    selectedWallet: selected,
    chainId: 84532,
    selectionToken: "sample-selection-token",
    selectionState: newWallet ? "setup_required" : "ready",
    planState: null,
    wallets: [
      { address: primary, backupConfirmed: true },
      { address: secondary, backupConfirmed: true },
    ],
    balance: {
      state: "verified",
      wallet: zero ? "0" : "12000000",
      checkedAt: now,
      lastKnown: null,
      lastCheckedAt: null,
    },
    accounting: {
      state: "current",
      checkedAt: now,
      expiresAt: now + 300,
      available: zero ? "0" : "4500000",
      pending: "0",
      restricted: "0",
    },
    limits: {
      remaining: newWallet ? "0" : "7500000",
      total: newWallet ? "0" : "10000000",
      perPayment: "100000",
      spent: zero ? "0" : "2500000",
      fees: "0",
      committed: zero ? "0" : "7000000",
      unallocated: zero ? (newWallet ? "0" : "10000000") : "3000000",
      escrow: zero ? "0" : "4500000",
      unknownHolds: "0",
    },
    blockingReasons: [],
    channels: [
      {
        id: channel,
        state: "ready",
        available: zero ? "0" : "4500000",
        eligible: !zero,
        selected: true,
      },
    ],
    history: zero
      ? []
      : [
          { kind: "spending_limit", amount: "10000000", state: "active" },
          { kind: "escrow_deposit", amount: "7000000", state: "approved" },
        ],
  };
  if (scenario === "empty") {
    s.accounting.available = "0";
    s.limits.spent = "7000000";
    s.limits.escrow = "0";
    s.blockingReasons = ["escrow_empty_or_reserved"];
  }
  if (scenario === "pending") {
    s.accounting.available = "0";
    s.accounting.pending = "4500000";
    s.blockingReasons = ["escrow_empty_or_reserved"];
  }
  if (scenario === "review") {
    s.accounting.available = "0";
    s.accounting.restricted = "4500000";
    s.blockingReasons = ["escrow_restricted"];
  }
  if (scenario === "stale" || scenario === "failed") {
    s.accounting.state = "stale";
    s.accounting.available = null;
    s.accounting.expiresAt = now - 1;
    s.blockingReasons = ["accounting_not_current"];
  }
  if (scenario === "failed")
    s.balance = {
      state: "unavailable",
      wallet: null,
      checkedAt: null,
      lastKnown:
        previous?.selectedWallet === selected
          ? (previous.balance.wallet ?? previous.balance.lastKnown)
          : null,
      lastCheckedAt:
        previous?.selectedWallet === selected
          ? (previous.balance.checkedAt ?? previous.balance.lastCheckedAt)
          : null,
    };
  if (scenario === "over") {
    s.limits.committed = "11000000";
    s.limits.escrow = "8500000";
    s.limits.unallocated = "0";
    s.blockingReasons = ["commitments_exceed_allowance"];
  }
  if (scenario === "sync") {
    s.selectionState = "waiting_for_agent";
    s.blockingReasons = ["wallet_acknowledgement_required"];
  }
  s.channels[0] = {
    ...s.channels[0],
    available: s.accounting.available,
    eligible:
      s.accounting.state === "current" &&
      s.accounting.available !== null &&
      BigInt(s.accounting.available) > 0n &&
      scenario !== "review",
    state: scenario === "review" ? "review" : "ready",
  };
  return SnapshotSchema.parse(s);
}
