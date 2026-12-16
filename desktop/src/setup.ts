import { z } from "zod";
import { hasCurrentAccounting, type Snapshot } from "./model";
const units = z.string().regex(/^(0|[1-9][0-9]{0,38})$/);
const id = z.string().regex(/^[a-zA-Z0-9-]{1,128}$/);
const address = z.string().regex(/^0x[0-9a-f]{40}$/);
export const SetupSchema = z
  .object({
    legacyPending: z.boolean().optional(),
    plan: z
      .object({
        id,
        digest: id,
        state: z.string().max(40),
        fundingState: z.string().max(40).nullable().optional(),
        errorCode: z
          .string()
          .regex(/^[A-Z_]{1,80}$/)
          .nullable()
          .optional(),
        errorMessage: z.string().max(300).nullable().optional(),
        wallet: address,
        chainId: z.number().int().positive(),
        budget: units,
        spent: units,
        total: units,
        deposit: units,
        fee: units,
        walletBalance: units,
        escrowBalance: units,
        perPayment: units,
        payee: address,
        origin: z.string().url().max(2048),
        authorizer: address,
        channel: z.string().regex(/^0x[0-9a-f]{64}$/),
        withdrawDelay: z.number().int().nonnegative(),
        canCancel: z.boolean(),
        funding: z
          .object({
            id,
            digest: id,
            amount: units,
            fee: units,
            cumulative: units,
            wallet: address,
            chainId: z.number().int().positive(),
            contract: address,
            token: address,
            recipient: address,
            expiresAt: z.number().int().nonnegative(),
            withdrawDelay: z.number().int().nonnegative(),
          })
          .strict()
          .nullable(),
      })
      .strict()
      .nullable(),
  })
  .strict();
export type Setup = z.infer<typeof SetupSchema>;
export type SetupRequest =
  | { operation: "read" }
  | { operation: "prepare"; budget: string; deposit: string }
  | { operation: "approve" | "cancel" | "deposit"; id: string; digest: string }
  | { operation: "retry"; id: string };
export function parseUSDC(input: string): bigint | null {
  if (!/^(0|[1-9]\d{0,31})(\.\d{1,6})?$/.test(input)) return null;
  const [whole, fraction = ""] = input.split(".");
  return BigInt(whole) * 1000000n + BigInt(fraction.padEnd(6, "0"));
}
export function decimal(value: bigint): string {
  return `${value / 1000000n}.${(value % 1000000n).toString().padStart(6, "0")}`.replace(
    /\.?0+$/,
    "",
  );
}
export function budgetBounds(s: Snapshot, now = Date.now()) {
  if (!s.selectedWallet) throw new Error("Choose your payment wallet first.");
  if (s.recovery?.errorCode === "ACCOUNTING_RECOVERY_UNSUPPORTED")
    throw new Error(
      "The connected service needs a wallet-recovery update. Existing funds stay reserved; another deposit will not fix this.",
    );
  if (s.balance.state !== "verified" || s.balance.wallet === null)
    throw new Error(
      "Refresh your wallet balance before reviewing the budget. Existing funds stay reserved.",
    );
  if (!hasCurrentAccounting(s, now))
    throw new Error(
      "Your accounting check expired or is unavailable. Refresh existing funds to review the budget. Existing funds stay reserved.",
    );
  if (s.limits.unknownHolds !== "0")
    throw new Error(
      "Some previous payment obligations could not be attributed. Review recovery records. Existing funds stay reserved.",
    );
  if (
    s.limits.spent === null ||
    s.limits.fees === null ||
    s.limits.escrow === null ||
    s.limits.committed === null
  )
    throw new Error(
      "Existing escrow funding history is not fully verified. Check existing funds before reviewing the budget. Existing funds stay reserved.",
    );
  if (
    s.channels.some(
      (c) =>
        c.selected && ["review", "pending", "withdrawing"].includes(c.state),
    )
  )
    throw new Error(
      "The selected escrow has a payment or withdrawal under review. Existing funds stay reserved.",
    );
  if (!s.wallets.find((w) => w.address === s.selectedWallet)?.backupConfirmed)
    throw new Error(
      "Confirm this wallet’s backup in the protected wallet application first.",
    );
  if (!["ready", "setup_required"].includes(s.selectionState))
    throw new Error(
      "Wait for the agent to acknowledge this wallet before continuing.",
    );
  const cash = BigInt(s.balance.wallet),
    escrow = BigInt(s.limits.escrow),
    spent = BigInt(s.limits.spent) + BigInt(s.limits.fees),
    committed = BigInt(s.limits.committed);
  return {
    cash,
    escrow,
    spent,
    minimum: committed > spent ? committed - spent : 0n,
    maximum: cash + escrow,
  };
}
export function validateBudget(
  s: Snapshot,
  budget: string,
  deposit: string,
  now = Date.now(),
) {
  const b = budgetBounds(s, now),
    remaining = parseUSDC(budget),
    funding = parseUSDC(deposit);
  if (remaining === null || remaining <= 0n)
    throw new Error("Enter a positive budget with up to 6 decimal places.");
  if (remaining < b.minimum)
    throw new Error(
      `Keep at least ${decimal(b.minimum)} USDC to cover funds already reserved.`,
    );
  if (remaining > b.maximum)
    throw new Error(
      `Your budget can be at most ${decimal(b.maximum)} USDC from verified funds.`,
    );
  if (funding === null)
    throw new Error("Enter a deposit with up to 6 decimal places.");
  if (funding > 0n && funding < 5000000n)
    throw new Error("The minimum new deposit is 5 USDC.");
  if (funding > b.cash)
    throw new Error("The deposit exceeds the funds in your wallet.");
  if (funding + b.minimum > remaining)
    throw new Error(
      "Existing reserved funds plus this deposit exceed your budget.",
    );
  return { ...b, remaining, funding, total: b.spent + remaining };
}
