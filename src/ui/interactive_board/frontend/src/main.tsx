import { type ComponentType, StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { withStreamlitConnection } from "streamlit-component-lib";
import { App } from "./App";

export const ConnectedBoardApp: ComponentType = withStreamlitConnection(App);

/**
 * Mounts the Streamlit-connected Interactive Schedule Board React tree into the container.
 */
export function mountInteractiveBoard(container: HTMLElement): Root {
  const root = createRoot(container);
  root.render(
    <StrictMode>
      <ConnectedBoardApp />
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
