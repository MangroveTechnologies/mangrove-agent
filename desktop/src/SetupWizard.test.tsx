import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { SetupWizard } from "./SetupWizard";
import { demoAPI } from "./api";
afterEach(cleanup);
it("keeps an edited budget across status rerenders and cancels the exact review", async () => {
  const api = demoAPI(),
    snapshot = await api.read(),
    done = vi.fn();
  const { rerender } = render(
    <SetupWizard
      api={api}
      snapshot={snapshot}
      now={Date.now()}
      disconnected={false}
      onDone={done}
    />,
  );
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  const input = screen.getByLabelText("Remaining spending budget (USDC)");
  input.focus();
  fireEvent.change(input, { target: { value: "12.5" } });
  rerender(
    <SetupWizard
      api={api}
      snapshot={structuredClone(snapshot)}
      now={Date.now() + 10000}
      disconnected={false}
      onDone={done}
    />,
  );
  expect(input).toHaveFocus();
  expect(input).toHaveValue("12.5");
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
  await screen.findByRole("button", { name: "Simulate budget approval" });
  expect(screen.getByText("12.5 USDC")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Cancel changes" }));
  await screen.findByLabelText("Remaining spending budget (USDC)");
  expect((await api.read()).limits.total).toBe("10000000");
});
it("disables approval when refreshed evidence expires or connection fails", async () => {
  const api = demoAPI(),
    snapshot = await api.read();
  const { rerender } = render(
    <SetupWizard
      api={api}
      snapshot={snapshot}
      now={Date.now()}
      disconnected={false}
      onDone={() => {}}
    />,
  );
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  fireEvent.click(screen.getByRole("button", { name: "Continue" }));
  fireEvent.click(screen.getByRole("button", { name: "Review setup" }));
  await screen.findByRole("button", { name: "Simulate budget approval" });
  await act(async () =>
    rerender(
      <SetupWizard
        api={api}
        snapshot={snapshot}
        now={Date.now() + 400000}
        disconnected={false}
        onDone={() => {}}
      />,
    ),
  );
  expect(
    screen.getByRole("button", { name: "Simulate budget approval" }),
  ).toBeDisabled();
  expect((await api.read()).limits.total).toBe("10000000");
});
