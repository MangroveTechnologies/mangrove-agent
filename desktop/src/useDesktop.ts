import { useEffect, useRef, useState } from "react";
import { connect, type DesktopAPI } from "./api";
import { currentCredit, type Scenario, type Snapshot } from "./model";
// The verified inventory disappears when accounting expires. That is not a
// selection change. Custody's token binds wallet, network, channel and policy
// independently of inventory freshness and acknowledgement heartbeats.
const scope = (s: Snapshot) =>
  [s.selectedWallet, s.chainId, s.selectionToken].join(":");
export function useDesktop(factory: () => Promise<DesktopAPI> = connect) {
  const [attempt, setAttempt] = useState(0);
  const [api, setAPI] = useState<DesktopAPI | null>(null),
    [snapshot, setSnapshot] = useState<Snapshot | null>(null),
    [busy, setBusy] = useState(false),
    [refreshing, setRefreshing] = useState(false),
    [error, setError] = useState<string | null>(null),
    [reads, setReads] = useState(0);
  const alive = useRef(false),
    inFlight = useRef(false),
    latest = useRef<Snapshot | null>(null),
    client = useRef<DesktopAPI | null>(null),
    generation = useRef(0),
    statusQueued = useRef(false),
    refreshQueued = useRef(false),
    activeKind = useRef<string | null>(null);
  const observed = useRef<{ scope: string; plan: string | null } | null>(null);
  const lastAccounting = useRef<Snapshot | null>(null);
  const update = (s: Snapshot) => {
    if (lastAccounting.current && scope(lastAccounting.current) !== scope(s))
      lastAccounting.current = null;
    if (currentCredit(s) !== null) lastAccounting.current = s;
    latest.current = s;
    setSnapshot(s);
  };
  async function request(
    kind: "status" | "refresh" | "select",
    address?: string,
  ) {
    const c = client.current;
    if (!c || !alive.current) return;
    if (inFlight.current) {
      // A user click must not disappear behind a read-only status request.
      // Coalesce clicks; never enqueue another refresh behind a refresh itself.
      if (kind === "refresh" && activeKind.current === "status") {
        refreshQueued.current = true;
        setRefreshing(true);
      }
      return;
    }
    inFlight.current = true;
    activeKind.current = kind;
    setBusy(true);
    if (kind === "refresh" || kind === "select") setRefreshing(true);
    if (kind === "refresh") setReads((n) => n + 1);
    const gen = generation.current;
    try {
      let result =
        kind === "select"
          ? c.selectWallet
            ? await c.selectWallet(
                address!,
                latest.current?.selectionToken ?? "",
              )
            : await c.selectDemoWallet!(address!)
          : kind === "refresh"
            ? await c.refresh()
            : await c.read();
      if (!alive.current || gen !== generation.current) return;
      const before = observed.current;
      // Consume the transition before attempting I/O. A failed refresh must
      // not turn each status tick into another balance request.
      observed.current = { scope: scope(result), plan: result.planState };
      if (
        kind === "status" &&
        before &&
        (scope(result) !== before.scope ||
          (["funding_finalizing", "ready"].includes(result.planState ?? "") &&
            result.planState !== before.plan &&
            before.plan?.startsWith("funding_")))
      ) {
        // A scope-triggered refresh also fulfils any explicit queued click.
        refreshQueued.current = false;
        activeKind.current = "refresh";
        setRefreshing(true);
        setReads((n) => n + 1);
        result = await c.refresh();
        if (alive.current && gen === generation.current) {
          observed.current = { scope: scope(result), plan: result.planState };
        }
      }
      if (alive.current && gen === generation.current) {
        update(result);
        setError(null);
        if (kind === "select") setReads((n) => n + 1);
      }
    } catch {
      if (alive.current && gen === generation.current)
        setError(
          "Could not verify the custody connection. Showing the last received wallet data; tool credit is not confirmed.",
        );
    } finally {
      if (alive.current && gen === generation.current) {
        inFlight.current = false;
        activeKind.current = null;
        setBusy(false);
        setRefreshing(false);
        if (refreshQueued.current) {
          refreshQueued.current = false;
          void request("refresh");
        } else if (statusQueued.current) {
          statusQueued.current = false;
          void request("status");
        }
      }
    }
  }
  useEffect(() => {
    alive.current = true;
    const gen = ++generation.current;
    let timer: ReturnType<typeof setInterval> | undefined;
    void factory()
      .then(async (c) => {
        if (!alive.current || gen !== generation.current) return;
        client.current = c;
        setAPI(c);
        await request("refresh");
        if (alive.current && gen === generation.current)
          timer = setInterval(() => void request("status"), 5000);
      })
      .catch(() => {
        if (alive.current && gen === generation.current)
          setError(
            "The desktop connection could not be initialized. No fallback to live or sample data was attempted.",
          );
      });
    return () => {
      alive.current = false;
      generation.current++;
      inFlight.current = false;
      statusQueued.current = false;
      refreshQueued.current = false;
      activeKind.current = null;
      client.current = null;
      if (timer) clearInterval(timer);
    };
  }, [factory, attempt]);
  return {
    api,
    snapshot,
    lastAccounting: lastAccounting.current,
    busy,
    refreshing,
    selecting: busy && activeKind.current === "select",
    error,
    reads,
    refresh: () =>
      client.current
        ? request("refresh")
        : Promise.resolve(setAttempt((n) => n + 1)),
    reloadStatus: () => {
      if (inFlight.current) {
        statusQueued.current = true;
        return Promise.resolve();
      }
      return request("status");
    },
    selectWallet: (address: string) => request("select", address),
    setScenario: (scenario: Scenario) =>
      client.current?.setScenario?.(scenario),
  };
}
