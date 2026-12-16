import { ManageSchema, type Management, type ManageRequest } from "./manage";
import { invoke, isTauri } from "@tauri-apps/api/core";
import {
  SnapshotSchema,
  type Mode,
  type Scenario,
  type Snapshot,
} from "./model";
import { fixture } from "./demo";
import {
  PrivateWalletResultSchema,
  type PrivateWalletAction,
  type PrivateWalletResult,
  WalletResultSchema,
  type WalletAction,
  type WalletResult,
} from "./wallets";
import {
  SetupSchema,
  validateBudget,
  decimal,
  type Setup,
  type SetupRequest,
} from "./setup";
export interface DesktopAPI {
  mode: Mode;
  privateWalletAction?(
    request: PrivateWalletAction,
  ): Promise<PrivateWalletResult>;
  openClaude?(wallet: string, chainId: number, token: string): Promise<void>;
  manage?(request: ManageRequest): Promise<Management>;
  read(): Promise<Snapshot>;
  refresh(): Promise<Snapshot>;
  openProtected(): Promise<void>;
  setup?(request: SetupRequest): Promise<Setup>;
  selectDemoWallet?(address: string): Promise<Snapshot>;
  selectWallet?(address: string, token: string): Promise<Snapshot>;
  walletAction?(request: WalletAction): Promise<WalletResult>;
  setScenario?(scenario: Scenario): void;
}
export function demoAPI(): DesktopAPI {
  let scenario: Scenario = "ready",
    snapshot = fixture();
  let setup: Setup = { plan: null };
  const saved = new Map<string, Snapshot>();
  let wallets = structuredClone(snapshot.wallets),
    sequence = 256,
    selectionVersion = 0;
  let acknowledgementAt: number | null = null;
  const newWallets = new Set<string>();
  const publicState = () => {
    snapshot.wallets = structuredClone(wallets);
    return structuredClone(snapshot);
  };
  const freshWallet = (address: string) => {
    const value = fixture("zero", address);
    value.wallets = structuredClone(wallets);
    value.selectionState = "setup_required";
    value.limits.total = value.limits.unallocated = "0";
    value.channels[0].id = "0x" + address.slice(2).padEnd(64, "0");
    return value;
  };
  const save = () =>
    saved.set(snapshot.selectedWallet!, structuredClone(snapshot));
  return {
    mode: "demo",
    async openClaude() {
      /* Synthetic preview: never launches a real terminal. */
    },
    async manage(request) {
      if (
        request.wallet !== snapshot.selectedWallet ||
        request.chainId !== snapshot.chainId ||
        request.token !== snapshot.selectionToken
      )
        throw new Error("Wallet context changed");
      const records: Management["records"] = snapshot.history.map((r, i) => ({
        kind: r.kind === "spending_limit" ? "spending" : "deposit",
        id: `sample-${i}`,
        state: r.state,
        amount: r.amount,
      }));
      if (request.operation === "read") return { records, review: null };
      if (request.operation === "review") {
        const record = records.find(
          (r) => r.id === request.id && r.kind === request.kind,
        );
        if (!record) throw new Error("Original sample record unavailable");
        return {
          records: [],
          review: {
            kind: record.kind,
            id: record.id,
            digest: record.id,
            state: record.state,
            fields: [
              { label: "Wallet", value: snapshot.selectedWallet! },
              { label: "Network", value: String(snapshot.chainId) },
              {
                label: "Amount (USDC)",
                value:
                  record.amount === null
                    ? "Unavailable"
                    : decimal(BigInt(record.amount)),
              },
              { label: "Data", value: "Synthetic preview record" },
            ],
            actions: [],
          },
        };
      }
      throw new Error("This sample record has no pending decision");
    },
    async read() {
      if (acknowledgementAt !== null && Date.now() >= acknowledgementAt) {
        snapshot.selectionState =
          BigInt(snapshot.limits.total ?? "0") > 0n
            ? "ready"
            : "setup_required";
        snapshot.blockingReasons = snapshot.blockingReasons.filter(
          (r) => r !== "wallet_acknowledgement_required",
        );
        acknowledgementAt = null;
      }
      return publicState();
    },
    async refresh() {
      const next = fixture(
        scenario === "funded" ? "ready" : scenario,
        snapshot.selectedWallet!,
        snapshot,
      );
      next.selectionToken = snapshot.selectionToken;
      next.selectionState = snapshot.selectionState;
      next.wallets = structuredClone(wallets);
      const retained = saved.get(snapshot.selectedWallet!);
      if ((scenario === "ready" || scenario === "funded") && retained) {
        next.balance.wallet = retained.balance.wallet;
        next.limits = retained.limits;
        next.accounting.available = retained.accounting.available;
        next.channels = retained.channels;
        next.history = retained.history;
      }
      if (newWallets.has(snapshot.selectedWallet!) && !retained)
        Object.assign(next, freshWallet(snapshot.selectedWallet!));
      if (scenario === "funded") next.balance.wallet = "12000000";
      snapshot = next;
      if (scenario === "funded") save();
      return publicState();
    },
    async openProtected() {
      throw new Error(
        "This preview cannot open or modify real custody. Use your existing protected application separately.",
      );
    },
    async selectWallet(address, token) {
      if (token !== snapshot.selectionToken)
        throw new Error("Selection changed; refresh first.");
      if (!wallets.some((w) => w.address === address))
        throw new Error("Unknown wallet");
      if (address === snapshot.selectedWallet) return publicState();
      if (setup.plan && !["draft", "ready"].includes(setup.plan.state))
        throw new Error("Finish the current setup first.");
      save();
      setup = { plan: null };
      snapshot = structuredClone(
        saved.get(address) ?? fixture("ready", address),
      );
      snapshot.selectionToken = `sample-selection-${++selectionVersion}`;
      snapshot.selectionState =
        BigInt(snapshot.limits.total ?? "0") > 0n
          ? "waiting_for_agent"
          : "setup_required";
      if (snapshot.selectionState === "waiting_for_agent") {
        acknowledgementAt = Date.now() + 1000;
        snapshot.blockingReasons = ["wallet_acknowledgement_required"];
      } else acknowledgementAt = null;
      return publicState();
    },
    async walletAction(request) {
      if (request.operation === "status") return { state: "idle" };
      if (request.chainId !== snapshot.chainId)
        throw new Error("Network changed");
      if (request.operation === "create" || request.operation === "import") {
        if (wallets.length >= 16) throw new Error("Wallet limit reached");
        const address = "0x" + (++sequence).toString(16).padStart(40, "0");
        wallets = [...wallets, { address, backupConfirmed: false }];
        newWallets.add(address);
        saved.set(address, freshWallet(address));
        snapshot.wallets = structuredClone(wallets);
        return { state: "completed", address };
      }
      if ("address" in request) {
        const wallet = wallets.find((w) => w.address === request.address);
        if (!wallet) throw new Error("Wallet not in custody");
        if (request.operation === "confirm") wallet.backupConfirmed = true;
        if (request.operation === "retry") {
          if (
            request.address !== snapshot.selectedWallet ||
            request.token !== snapshot.selectionToken
          )
            throw new Error("Selection changed");
          snapshot.selectionState = "waiting_for_agent";
          acknowledgementAt = Date.now() + 1000;
        }
        snapshot.wallets = structuredClone(wallets);
        return { state: "completed", address: request.address };
      }
      throw new Error("Unsupported sample action");
    },
    async setup(request) {
      const p = setup.plan;
      if (request.operation === "prepare") {
        if (p && !["draft", "ready"].includes(p.state))
          throw new Error("Finish the original setup first.");
        const terms = validateBudget(
          snapshot,
          decimal(BigInt(request.budget)),
          decimal(BigInt(request.deposit)),
        );
        setup = {
          plan: {
            id: crypto.randomUUID(),
            digest: crypto.randomUUID(),
            state: "draft",
            wallet: snapshot.selectedWallet!,
            chainId: snapshot.chainId!,
            budget: terms.remaining.toString(),
            spent: terms.spent.toString(),
            total: terms.total.toString(),
            deposit: terms.funding.toString(),
            fee: terms.funding > 0n ? "1" : "0",
            walletBalance: terms.cash.toString(),
            escrowBalance: terms.escrow.toString(),
            perPayment: snapshot.limits.perPayment!,
            payee: "0x" + "33".repeat(20),
            origin: "https://sample.invalid",
            authorizer: "0x" + "33".repeat(20),
            channel: snapshot.channels[0].id,
            withdrawDelay: 86400,
            canCancel: true,
            funding: null,
          },
        };
      } else if (request.operation === "approve") {
        if (!p || p.id !== request.id || p.digest !== request.digest)
          throw new Error("Review changed.");
        if (p.state === "draft") {
          const terms = validateBudget(
            snapshot,
            decimal(BigInt(p.budget)),
            decimal(BigInt(p.deposit)),
          );
          if (
            terms.total.toString() !== p.total ||
            terms.cash.toString() !== p.walletBalance
          )
            throw new Error("Funds changed. Review again.");
          p.state = "permissions_pending";
          p.canCancel = false;
        }
      } else if (
        request.operation === "read" ||
        request.operation === "retry"
      ) {
        if (request.operation === "retry" && (!p || p.id !== request.id))
          throw new Error("Use the original request.");
        if (p?.state === "permissions_pending") {
          snapshot.selectionState = "ready";
          snapshot.limits.total = p.total;
          snapshot.limits.unallocated = (
            BigInt(p.total) - BigInt(snapshot.limits.committed!)
          ).toString();
          snapshot.history.push({
            kind: "spending_limit",
            amount: p.total,
            state: "active",
          });
          p.state = p.deposit === "0" ? "ready" : "funding_review";
          if (p.deposit !== "0")
            p.funding = {
              id: crypto.randomUUID(),
              digest: crypto.randomUUID(),
              amount: p.deposit,
              fee: p.fee,
              cumulative: p.fee,
              wallet: p.wallet,
              chainId: p.chainId,
              contract: "0x" + "55".repeat(20),
              token: "0x" + "66".repeat(20),
              recipient: p.payee,
              expiresAt: Math.floor(Date.now() / 1000) + 300,
              withdrawDelay: p.withdrawDelay,
            };
          save();
        } else if (p?.state === "funding_finalizing") {
          p.state = "ready";
          save();
        }
      } else if (request.operation === "cancel") {
        if (
          !p ||
          p.id !== request.id ||
          p.digest !== request.digest ||
          !p.canCancel
        )
          throw new Error("This request cannot be cancelled.");
        setup = { plan: null };
      } else if (request.operation === "deposit") {
        const f = p?.funding;
        if (
          !p ||
          !f ||
          f.id !== request.id ||
          f.digest !== request.digest ||
          f.expiresAt * 1000 <= Date.now()
        )
          throw new Error("Review the current exact deposit.");
        validateBudget(
          snapshot,
          decimal(BigInt(p.budget)),
          decimal(BigInt(p.deposit)),
        );
        snapshot.balance.wallet = (
          BigInt(snapshot.balance.wallet!) - BigInt(f.amount)
        ).toString();
        snapshot.accounting.available = (
          BigInt(snapshot.accounting.available!) +
          BigInt(f.amount) -
          BigInt(f.fee)
        ).toString();
        snapshot.limits.escrow = (
          BigInt(snapshot.limits.escrow!) +
          BigInt(f.amount) -
          BigInt(f.fee)
        ).toString();
        snapshot.limits.fees = (
          BigInt(snapshot.limits.fees!) + BigInt(f.fee)
        ).toString();
        snapshot.limits.committed = (
          BigInt(snapshot.limits.committed!) + BigInt(f.amount)
        ).toString();
        snapshot.limits.unallocated = (
          BigInt(snapshot.limits.total!) - BigInt(snapshot.limits.committed!)
        ).toString();
        snapshot.channels[0].available = snapshot.accounting.available;
        snapshot.history.push({
          kind: "escrow_deposit",
          amount: f.amount,
          state: "approved",
        });
        p.state = "funding_finalizing";
        p.funding = null;
        save();
      }
      snapshot.planState = (setup.plan?.state as Snapshot["planState"]) ?? null;
      return structuredClone(setup);
    },
    setScenario(next) {
      scenario = next;
    },
  };
}
export async function connect(): Promise<DesktopAPI> {
  if (!isTauri()) return demoAPI();
  const mode = await invoke<unknown>("desktop_mode");
  if (mode === "demo") return demoAPI();
  if (mode !== "protected") throw new Error("Unsupported desktop mode");
  let tail: Promise<unknown> = Promise.resolve();
  const native = <T>(
    command: string,
    args?: Record<string, unknown>,
  ): Promise<T> => {
    const next = tail.then(() =>
      args ? invoke<T>(command, args) : invoke<T>(command),
    );
    // The queue must not retain the last resolved private response.
    tail = next.then(() => undefined, () => undefined);
    return next;
  };
  return {
    mode: "protected",
    async privateWalletAction(request) {
      try {
        const result = PrivateWalletResultSchema.parse(
          await native("private_wallet_action", { request }),
        );
        if ((request.operation === "backup") !== ("secret" in result)) {
          if ("secret" in result) result.secret = "";
          throw new Error("Unexpected private response");
        }
        return result;
      } catch {
        // Do not propagate native or schema errors containing private input.
        throw new Error("Private wallet action could not be confirmed.");
      } finally {
        if (request.operation === "import") request.secret = "";
      }
    },
    async openClaude(wallet, chainId, token) {
      ManageSchema.parse(
        await native("wallet_manage", {
          request: { operation: "claude", wallet, chainId, token },
        }),
      );
    },
    async manage(request) {
      return ManageSchema.parse(await native("wallet_manage", { request }));
    },
    async walletAction(request) {
      return WalletResultSchema.parse(
        await native("wallet_action", { request }),
      );
    },
    async selectWallet(address, token) {
      const current = SnapshotSchema.parse(await native("read_snapshot"));
      if (!current.chainId || current.selectionToken !== token)
        throw new Error("Selection changed");
      const result = WalletResultSchema.parse(
        await native("wallet_action", {
          request: {
            operation: "select",
            address,
            token,
            chainId: current.chainId,
          },
        }),
      );
      if (!result.snapshot) throw new Error("Selection was not confirmed");
      return result.snapshot;
    },
    async setup(request) {
      return SetupSchema.parse(await native("wallet_setup", { request }));
    },
    async read() {
      return SnapshotSchema.parse(await native("read_snapshot"));
    },
    async refresh() {
      return SnapshotSchema.parse(await native("refresh_balances"));
    },
    async openProtected() {
      const result = await native<{ opened: boolean }>("open_protected_ui");
      if (result.opened !== true)
        throw new Error("Protected window unavailable");
    },
  };
}
