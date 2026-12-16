import { z } from "zod";
const amount = z
  .string()
  .regex(/^(0|[1-9][0-9]{0,77})$/)
  .nullable();
const stamp = z.number().int().min(0).max(253402300799).nullable();
const address = z.string().regex(/^0x[0-9a-f]{40}$/);
const state = z.enum([
  "ready",
  "draft",
  "pending",
  "active",
  "approved",
  "rejected",
  "expired",
  "cancelled",
  "approved_pending_sync",
  "needs_review",
  "review",
  "withdrawing",
  "confirmed",
  "not_checked",
  "unavailable",
  "verified",
  "stale",
  "scope_mismatch",
  "current",
  "switching",
  "waiting_for_agent",
  "sync_failed",
  "setup_required",
  "permissions_pending",
  "funding_requested",
  "funding_submitting",
  "funding_review",
  "funding_queued",
  "funding_finalizing",
  "accounting_unavailable",
  "overallocated",
]);
export const SnapshotSchema = z
  .object({
    version: z.literal(1),
    selectedWallet: address.nullable(),
    chainId: z.number().int().positive().nullable(),
    selectionState: state,
    selectionToken: z
      .string()
      .regex(/^[a-zA-Z0-9-]{1,128}$/)
      .nullable()
      .optional(),
    planState: state.nullable(),
    recovery: z
      .object({
        state: z.enum(["not_checked", "verified", "partial", "unavailable"]),
        checkedAt: stamp,
        expiresAt: stamp,
        permissionRequired: z.boolean(),
        errorCode: z
          .string()
          .regex(/^[A-Z_]{1,80}$/)
          .nullable(),
        channels: z
          .array(
            z
              .object({
                id: z.string().regex(/^0x[0-9a-f]{64}$/),
                state,
                available: amount,
                charged: amount,
                reserved: amount,
                signedCeiling: amount,
                verified: z.boolean(),
              })
              .strict(),
          )
          .max(100),
      })
      .strict()
      .optional(),
    wallets: z
      .array(z.object({ address, backupConfirmed: z.boolean() }).strict())
      .max(16),
    balance: z
      .object({
        state,
        wallet: amount,
        checkedAt: stamp,
        lastKnown: amount,
        lastCheckedAt: stamp,
      })
      .strict(),
    accounting: z
      .object({
        state,
        checkedAt: stamp,
        expiresAt: stamp,
        available: amount,
        pending: amount,
        restricted: amount,
      })
      .strict(),
    limits: z
      .object({
        remaining: amount.optional(),
        total: amount,
        perPayment: amount,
        spent: amount,
        fees: amount,
        committed: amount,
        unallocated: amount,
        escrow: amount,
        unknownHolds: amount,
      })
      .strict(),
    blockingReasons: z.array(
      z.enum([
        "wallet_required",
        "commitments_exceed_allowance",
        "accounting_not_current",
        "escrow_restricted",
        "escrow_unavailable",
        "escrow_empty_or_reserved",
        "spending_permission_exhausted",
        "wallet_acknowledgement_required",
      ]),
    ),
    channels: z
      .array(
        z
          .object({
            id: z.string().regex(/^0x[0-9a-f]{64}$/),
            state,
            available: amount,
            eligible: z.boolean(),
            selected: z.boolean(),
          })
          .strict(),
      )
      .max(100),
    history: z
      .array(
        z
          .object({
            kind: z.enum(["spending_limit", "escrow_deposit"]),
            amount,
            state,
          })
          .strict(),
      )
      .max(200),
  })
  .strict();
export type Snapshot = z.infer<typeof SnapshotSchema>;
export type Mode = "demo" | "protected";
export type Scenario =
  | "funded"
  | "ready"
  | "empty"
  | "zero"
  | "pending"
  | "review"
  | "stale"
  | "failed"
  | "over"
  | "sync";
export const scenarioLabels: Record<Scenario, string> = {
  funded: "Funds received in wallet",
  ready: "Ready to use",
  empty: "Empty escrow",
  zero: "Wallet needs funds",
  pending: "Payments pending",
  review: "Escrow needs review",
  stale: "Accounting expired",
  failed: "Refresh fails",
  over: "Limit exceeded",
  sync: "Waiting for agent",
};
export function money(value: string | null): string {
  if (value === null) return "Not verified";
  const n = BigInt(value);
  const tail = (n % 1000000n).toString().padStart(6, "0").replace(/0+$/, "");
  return `${(n / 1000000n).toLocaleString("en-US")}${tail ? "." + tail : ""}`;
}
export function short(value: string | null) {
  return value
    ? `${value.slice(0, 8)}…${value.slice(-6)}`
    : "No wallet selected";
}
export function timeLabel(value: number | null) {
  return value === null
    ? "Not checked"
    : new Date(value * 1000).toLocaleString();
}
export function currentCredit(s: Snapshot, now = Date.now()): string | null {
  return hasCurrentAccounting(s, now) ? s.accounting.available : null;
}
export function hasCurrentAccounting(s: Snapshot, now = Date.now()): boolean {
  return (
    s.accounting.state === "current" &&
    s.accounting.expiresAt !== null &&
    s.accounting.expiresAt * 1000 > now
  );
}
export type Notice = {
  level: "ok" | "warning" | "info";
  title: string;
  detail: string;
  action: string;
  route: "refresh" | "protected" | "history" | "setup" | "escrow" | "wallets";
};
export function readiness(s: Snapshot, now = Date.now()): Notice {
  const reasons = s.blockingReasons;
  const warn = (
    title: string,
    detail: string,
    action = "Review setup",
    route: Notice["route"] = "setup",
  ): Notice => ({ level: "warning", title, detail, action, route });
  if (!s.selectedWallet)
    return warn(
      "Choose a wallet",
      "Create or select a wallet in the protected application.",
      "Manage wallets",
      "wallets",
    );
  if (s.balance.state === "unavailable")
    return warn(
      "Could not refresh wallet balance",
      "The previous reading is labelled last checked. It cannot authorize a new deposit.",
      "Try again",
      "refresh",
    );
  if (s.recovery?.permissionRequired && s.limits.total === "0")
    return warn(
      "Approve spending permission for this installation",
      s.recovery.state === "verified"
        ? "Your existing funds and charges were recovered. Review a new budget using your existing escrow; no new deposit is required."
        : "Verify existing funds, then review a new budget. Importing does not restore spending permission or require another deposit.",
      s.recovery.state === "verified"
        ? "Review spending permission"
        : "Check existing funds",
      s.recovery.state === "verified" ? "setup" : "refresh",
    );
  if (reasons.includes("commitments_exceed_allowance"))
    return warn(
      "Payments blocked: commitments exceed the limit",
      `${money(s.limits.committed)} USDC committed / ${money(s.limits.total)} USDC approved. Existing escrow remains reserved; no new paid tools or deposits.`,
    );
  if (
    s.selectionState !== "ready" ||
    reasons.includes("wallet_acknowledgement_required")
  )
    return warn(
      "Wallet is not ready for payments",
      s.selectionState === "setup_required"
        ? "Review the wallet backup and spending permission."
        : "Waiting for agent acknowledgement. Your existing request remains in place.",
      s.selectionState === "setup_required" ? "Review setup" : "",
    );
  if (reasons.includes("spending_permission_exhausted"))
    return warn(
      "Your spending limit is reached",
      "Adding funds does not increase permission. Review your limit.",
    );
  if (currentCredit(s, now) === null)
    if (
      ["current", "stale"].includes(s.accounting.state) &&
      s.accounting.checkedAt !== null
    )
      return {
        level: "info",
        title: "Balances are from your last check",
        detail:
          "Refresh to update them. Payments and approvals require fresh verification.",
        action: "Refresh balance",
        route: "refresh",
      };
  if (currentCredit(s, now) === null)
    return warn(
      "Tool credit needs verification",
      "Accounting is missing or expired. Your funds are not shown as zero.",
      "Refresh balance",
      "refresh",
    );
  if (
    reasons.includes("escrow_restricted") ||
    reasons.includes("escrow_unavailable")
  )
    return warn(
      "Your escrow needs review",
      "Existing funds remain reserved. Review the original channel and request.",
      "Review escrow",
      "escrow",
    );
  if (currentCredit(s, now) === "0") {
    if (s.accounting.pending !== null && BigInt(s.accounting.pending) > 0n)
      return warn(
        "Payments are still pending",
        `${money(s.accounting.pending)} USDC is reserved. Wait for the outcome before adding more funds.`,
        "View history",
        "history",
      );
    if (s.balance.wallet === "0")
      return warn(
        "Add funds to your wallet",
        "Use USDC on the network shown, refresh, then fund escrow.",
        "Wallet details",
        "wallets",
      );
    return warn(
      "Your escrow is empty",
      "Fund escrow from your wallet to use paid tools.",
      "Fund escrow",
      "setup",
    );
  }
  return {
    level: "ok",
    title: "Funds and permission checks are current",
    detail:
      "Each paid request still checks the exact price, wallet, limits, holds and channel.",
    action: "",
    route: "protected",
  };
}

// Visual gate only. Protected custody repeats these checks at both launch steps.
export function canLaunchClaude(s: Snapshot, now = Date.now()): boolean {
  const credit = currentCredit(s, now);
  return !!(
    s.selectedWallet &&
    s.selectionToken &&
    s.chainId &&
    s.wallets.find((w) => w.address === s.selectedWallet)?.backupConfirmed &&
    s.selectionState === "ready" &&
    s.blockingReasons.length === 0 &&
    credit !== null &&
    BigInt(credit) > 0n &&
    s.limits.total !== null &&
    BigInt(s.limits.total) > 0n &&
    s.limits.remaining != null &&
    BigInt(s.limits.remaining) > 0n &&
    s.limits.perPayment !== null &&
    BigInt(s.limits.perPayment) > 0n
  );
}
