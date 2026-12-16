import {
  render,
  screen,
  fireEvent,
  cleanup,
  waitFor,
} from "@testing-library/react";
import { afterEach, it, expect, vi } from "vitest";
import { EscrowReturn } from "./EscrowReturn";
import { demoAPI } from "./api";
import { fixture } from "./demo";

afterEach(cleanup);
const s = fixture();
const record = {
  id: "original",
  digest: "exact-review",
  wallet: s.selectedWallet!,
  chainId: s.chainId!,
  channel: s.channels[0].id,
  amount: "4999999",
  state: "draft",
  transaction: null,
  errorCode: null,
};
it("requires exact native approval and recovers only the original request", async () => {
  const api = demoAPI(),
    manage = vi
      .fn()
      .mockResolvedValueOnce({ records: [], review: null, refund: record })
      .mockResolvedValueOnce({
        records: [],
        review: null,
        refund: { ...record, state: "submitted" },
      })
      .mockResolvedValueOnce({
        records: [],
        review: null,
        refund: { ...record, state: "submitted" },
      });
  api.manage = manage;
  render(<EscrowReturn api={api} snapshot={s} onReload={vi.fn()} />);
  expect(manage).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("Review return of unused funds"));
  await screen.findByText("4.999999 USDC");
  expect(manage).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByText("Approve exact return"));
  fireEvent.click(await screen.findByText("Recover original return"));
  await waitFor(() => expect(manage).toHaveBeenCalledTimes(3));
  expect(manage.mock.calls[1][0]).toMatchObject({
    action: "approve",
    id: "original",
    digest: "exact-review",
  });
  expect(manage.mock.calls[2][0]).toMatchObject({
    action: "retry",
    id: "original",
    digest: "exact-review",
  });
  expect(screen.queryByText("Review return of unused funds")).toBeNull();
});
it("discards a late review after wallet context changes", async () => {
  const api = demoAPI();
  let resolve!: (v: unknown) => void;
  api.manage = vi.fn().mockImplementation(
    () =>
      new Promise((r) => {
        resolve = r;
      }),
  );
  const view = render(
    <EscrowReturn api={api} snapshot={s} onReload={vi.fn()} />,
  );
  fireEvent.click(screen.getByText("Review return of unused funds"));
  view.rerender(
    <EscrowReturn
      api={api}
      snapshot={{ ...s, selectionToken: "changed" }}
      onReload={vi.fn()}
    />,
  );
  resolve({ records: [], review: null, refund: record });
  await waitFor(() =>
    expect(
      screen.getByText("Review return of unused funds"),
    ).not.toBeDisabled(),
  );
  expect(screen.queryByText("Approve exact return")).toBeNull();
});
it("does not repeat an uncertain approval or display private errors", async () => {
  const api = demoAPI();
  const manage = vi
    .fn()
    .mockResolvedValueOnce({ records: [], review: null, refund: record })
    .mockRejectedValueOnce(new Error("private provider data"));
  api.manage = manage;
  render(<EscrowReturn api={api} snapshot={s} onReload={vi.fn()} />);
  fireEvent.click(screen.getByText("Review return of unused funds"));
  fireEvent.click(await screen.findByText("Approve exact return"));
  await screen.findByText(/The return could not be verified/);
  expect(manage).toHaveBeenCalledTimes(2);
  expect(screen.queryByText("private provider data")).toBeNull();
});

it("recovers an ineligible old channel without changing the payment channel", async () => {
  const api = demoAPI(),
    oldChannel = s.channels[0].id,
    currentChannel = "0x" + "77".repeat(32);
  const snapshot = {
    ...s,
    channels: [
      {
        ...s.channels[0],
        id: oldChannel,
        selected: false,
        eligible: false,
        state: "pending" as const,
      },
      { ...s.channels[0], id: currentChannel, selected: true },
    ],
  };
  const manage = vi.fn().mockResolvedValue({
    records: [],
    review: null,
    refund: { ...record, channel: oldChannel, state: "needs_review" },
  });
  api.manage = manage;
  render(<EscrowReturn api={api} snapshot={snapshot} onReload={vi.fn()} />);
  fireEvent.change(screen.getByLabelText("Channel to return or recover"), {
    target: { value: oldChannel },
  });
  fireEvent.click(screen.getByText("Check original return"));
  fireEvent.click(await screen.findByText("Recover original return"));
  await waitFor(() => expect(manage).toHaveBeenCalledTimes(2));
  expect(manage.mock.calls[1][0]).toMatchObject({
    operation: "refund",
    action: "retry",
    channel: oldChannel,
    id: "original",
  });
  expect(snapshot.channels[1].selected).toBe(true);
});

it("can inspect a sole pending channel even without an active payment selection", async () => {
  const api = demoAPI(),
    manage = vi.fn().mockResolvedValue({
      records: [],
      review: null,
      refund: { ...record, state: "needs_review" },
    });
  api.manage = manage;
  const snapshot = {
    ...s,
    channels: [
      {
        ...s.channels[0],
        selected: false,
        eligible: false,
        state: "pending" as const,
      },
    ],
  };
  render(<EscrowReturn api={api} snapshot={snapshot} onReload={vi.fn()} />);
  fireEvent.click(screen.getByText("Check original return"));
  await screen.findByText("Recover original return");
  expect(manage.mock.calls[0][0].channel).toBe(s.channels[0].id);
});

it("keeps the channel paused while pre-submission cancellation is fenced", async () => {
  const api = demoAPI(),
    manage = vi
      .fn()
      .mockResolvedValueOnce({
        records: [],
        review: null,
        refund: { ...record, state: "approved", canCancel: true },
      })
      .mockResolvedValueOnce({
        records: [],
        review: null,
        refund: { ...record, state: "cancel_requested", canCancel: false },
      });
  api.manage = manage;
  render(<EscrowReturn api={api} snapshot={s} onReload={vi.fn()} />);
  fireEvent.click(screen.getByText("Check original return"));
  fireEvent.click(await screen.findByText("Cancel before submission"));
  await screen.findByText(/Cancellation is being checked/);
  expect(manage.mock.calls[1][0]).toMatchObject({
    action: "cancel",
    id: "original",
    digest: "exact-review",
  });
  expect(screen.queryByText("Cancel before submission")).toBeNull();
  expect(screen.queryByText("Review return of unused funds")).toBeNull();
});
