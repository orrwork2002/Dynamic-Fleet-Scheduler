import { cleanup, render, screen } from "@testing-library/react";
import { act } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { BoardBootstrap, mountInteractiveBoard } from "./main";

afterEach(() => {
  cleanup();
});

describe("interactive board entrypoint", () => {
  it("renders the bootstrap placeholder shell", () => {
    render(<BoardBootstrap />);
    const main = screen.getByTestId("interactive-board-root");
    expect(main.textContent).toContain("Interactive Schedule Board loading");
  });

  it("mounts into a DOM container and unmounts cleanly", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    let root: ReturnType<typeof mountInteractiveBoard> | undefined;

    act(() => {
      root = mountInteractiveBoard(container);
    });

    expect(container.querySelector('[data-testid="interactive-board-root"]')).not.toBeNull();

    act(() => {
      root?.unmount();
    });
    container.remove();
  });
});
