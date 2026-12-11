import { cleanup, render, screen } from "@testing-library/react";
import { act } from "react";
import { Streamlit } from "streamlit-component-lib";
import { afterEach, describe, expect, it } from "vitest";
import { ConnectedBoardApp, mountInteractiveBoard } from "./main";

afterEach(() => {
  cleanup();
});

describe("interactive board entrypoint", () => {
  it("exports ConnectedBoardApp and renders invalid payload fallback after Streamlit render event", () => {
    render(<ConnectedBoardApp />);
    act(() => {
      Streamlit.events.dispatchEvent(
        new CustomEvent(Streamlit.RENDER_EVENT, {
          detail: { args: {}, disabled: false },
        }),
      );
    });
    expect(screen.getByTestId("board-invalid-payload")).not.toBeNull();
  });

  it("mounts ConnectedBoardApp into a DOM container and unmounts cleanly", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    let root: ReturnType<typeof mountInteractiveBoard> | undefined;

    act(() => {
      root = mountInteractiveBoard(container);
    });
    act(() => {
      Streamlit.events.dispatchEvent(
        new CustomEvent(Streamlit.RENDER_EVENT, {
          detail: { args: {}, disabled: false },
        }),
      );
    });

    expect(container.querySelector('[data-testid="board-invalid-payload"]')).not.toBeNull();

    act(() => {
      root?.unmount();
    });
    container.remove();
  });
});
