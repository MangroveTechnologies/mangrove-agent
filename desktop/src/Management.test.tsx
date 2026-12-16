import {
  render,
  screen,
  fireEvent,
  waitFor,
  cleanup,
} from "@testing-library/react";
import { afterEach, it, expect, vi } from "vitest";
import { ManagementPanel, ChannelSelection } from "./Management";
import { demoAPI } from "./api";
import { fixture } from "./demo";
import type { Management } from "./manage";
afterEach(cleanup);
it("allows choosing a verified channel while selected channel credit is unavailable", async () => {
  const s = fixture();
  s.accounting.available = null;
  s.channels[0] = {
    ...s.channels[0],
    state: "review",
    eligible: false,
    available: null,
  };
  const other = "0x" + "bb".repeat(32);
  s.channels.push({
    id: other,
    state: "ready",
    available: "1000000",
    eligible: true,
    selected: false,
  });
  const api = demoAPI();
  api.manage = vi.fn().mockResolvedValue({ records: [], review: null });
  render(<ChannelSelection api={api} snapshot={s} onReload={vi.fn()} />);
  fireEvent.change(screen.getByLabelText("Existing escrow channel"), {
    target: { value: other },
  });
  fireEvent.click(screen.getByRole("button", { name: "Use this channel" }));
  await waitFor(() => expect(api.manage).toHaveBeenCalledTimes(1));
  expect(api.manage).toHaveBeenCalledWith(
    expect.objectContaining({ operation: "channel", channel: other }),
  );
});
const review: Management["review"] = {
  kind: "spending",
  id: "original",
  digest: "reviewed",
  state: "pending",
  fields: [{ label: "Lifetime limit (USDC)", value: "12.000000" }],
  actions: ["approve", "reject"],
};
it("loads and reviews original records before approving and never retries an uncertain approval", async () => {
  const api = demoAPI();
  const manage = vi
    .fn()
    .mockResolvedValueOnce({
      records: [
        {
          kind: "spending",
          id: "original",
          state: "pending",
          amount: "12000000",
        },
      ],
      review: null,
    })
    .mockResolvedValueOnce({ records: [], review })
    .mockRejectedValueOnce(new Error("private detail"));
  api.manage = manage;
  render(<ManagementPanel api={api} snapshot={fixture()} onReload={vi.fn()} />);
  fireEvent.click(screen.getByText("Load original records"));
  fireEvent.click(await screen.findByText("Review original request"));
  await screen.findByText("12.000000");
  fireEvent.click(screen.getByText("Approve exact request"));
  await screen.findByText(/Could not verify the outcome/);
  expect(manage).toHaveBeenCalledTimes(3);
  expect(manage.mock.calls[2][0]).toMatchObject({
    operation: "decide",
    id: "original",
    digest: "reviewed",
    decision: "approve",
  });
  expect(screen.queryByText("private detail")).toBeNull();
  expect(screen.queryByText("Approve exact request")).toBeNull();
});
it("removes a reviewed approval when the selected wallet changes", async () => {
  const api = demoAPI();
  api.manage = vi.fn().mockResolvedValue({ records: [], review });
  const s = fixture();
  const props = { api, snapshot: s, onReload: vi.fn() };
  const { rerender } = render(<ManagementPanel {...props} />);
  fireEvent.click(screen.getByText("Load original records"));
  await screen.findByText("Approve exact request");
  rerender(
    <ManagementPanel
      {...props}
      snapshot={{ ...s, selectedWallet: "0x" + "22".repeat(20) }}
    />,
  );
  await waitFor(() =>
    expect(screen.queryByText("Approve exact request")).toBeNull(),
  );
});
it("shows exhausted audit delivery and retries only on an explicit click", async () => {
  const api = demoAPI();
  api.manage = vi.fn().mockResolvedValue({
    records: [],
    review: null,
    audit: {
      enabled: true,
      synced: 2,
      pending: 0,
      needs_review: 2,
      retryable: 1,
    },
  });
  render(<ManagementPanel api={api} snapshot={fixture()} onReload={vi.fn()} />);
  fireEvent.click(screen.getByText("Load original records"));
  const retry = await screen.findByText("Retry history delivery");
  expect(api.manage).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("alert").textContent).toContain(
    "not been acknowledged",
  );
  expect(screen.getByText(/Conflicting or invalid records/)).toBeTruthy();
  fireEvent.click(retry);
  await waitFor(() => expect(api.manage).toHaveBeenCalledTimes(2));
  expect(vi.mocked(api.manage!).mock.calls[1][0]).toMatchObject({
    operation: "audit_retry",
  });
});
it("pages to an older original request without changing wallet context", async () => {
  const api = demoAPI();
  api.manage = vi
    .fn()
    .mockResolvedValueOnce({
      records: [],
      review: null,
      pages: { spending: 81, deposit: null },
    })
    .mockResolvedValueOnce({
      records: [
        {
          kind: "spending",
          id: "old-original",
          state: "approved_pending_sync",
          amount: "10",
        },
      ],
      review: null,
      pages: { spending: null, deposit: null },
    });
  const s = fixture();
  render(<ManagementPanel api={api} snapshot={s} onReload={vi.fn()} />);
  fireEvent.click(screen.getByText("Load original records"));
  fireEvent.click(await screen.findByText("Older spending requests"));
  await screen.findByText("old-original");
  expect(vi.mocked(api.manage!).mock.calls[1][0]).toMatchObject({
    operation: "history",
    kind: "spending",
    before: 81,
    wallet: s.selectedWallet,
    chainId: s.chainId,
    token: s.selectionToken,
  });
});
