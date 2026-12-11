// @vitest-environment node
import { describe, expect, it } from "vitest";
import viteConfig from "../vite.config";

describe("vite config invariants (D-011)", () => {
  it("outputs relative-base assets into ./build with jsdom test environment", () => {
    expect(viteConfig.base).toBe("./");
    expect(viteConfig.build?.outDir).toBe("build");
    expect(viteConfig.build?.emptyOutDir).toBe(true);
    expect(viteConfig.test?.environment).toBe("jsdom");
  });
});
