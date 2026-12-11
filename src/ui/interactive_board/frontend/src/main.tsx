import { type ReactElement, StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";

/**
 * Minimal bootstrap shell rendered until the interactive board UI mounts in Wave 2.
 */
export function BoardBootstrap(): ReactElement {
  return (
    <main data-testid="interactive-board-root" aria-label="Interactive Schedule Board">
      <p>Interactive Schedule Board loading…</p>
    </main>
  );
}

/**
 * Mounts the interactive schedule board React tree into the provided container element.
 */
export function mountInteractiveBoard(container: HTMLElement): Root {
  const root = createRoot(container);
  root.render(
    <StrictMode>
      <BoardBootstrap />
    </StrictMode>,
  );
  return root;
}

if (typeof document !== "undefined") {
  const rootElement = document.getElementById("root");
  if (rootElement !== null) {
    mountInteractiveBoard(rootElement);
  }
}
