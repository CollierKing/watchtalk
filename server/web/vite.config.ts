import { execFileSync } from "node:child_process";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// MARK: - Commit titles

/** Short hash to title, so the pages can say what a release changed. A merge is titled by its pull request. */
function commitTitles(): Record<string, string> {
  try {
    const log = execFileSync("git", ["log", "-500", "--abbrev=7", "--format=%h%x1f%s%x1f%b%x1e"], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] });
    const titles: Record<string, string> = {};
    for (const entry of log.split("\x1e")) {
      const [sha, subject, body = ""] = entry.trim().split("\x1f");
      if (!sha || !subject) continue;
      const merged = /^Merge pull request (#\d+)/.exec(subject);
      // A pull request's title can be wrapped over lines in the merge's body.
      const title = merged ? `${body.trim().split(/\n\s*\n/)[0]!.replace(/\s*\n\s*/g, " ")} (${merged[1]})` : subject;
      titles[sha] = title.replace(/^\[[^\]]+\]\s*/, "");
    }
    return titles;
  } catch {
    return {};
  }
}

// MARK: - Vite

// `pnpm build` writes the app to dist (git-ignored); the Python server serves
// it at the root of its address. `pnpm dev` runs Vite's dev server and sends
// the API to a running server (WATCHTALK_WEB_API).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  define: { __COMMITS__: JSON.stringify(commitTitles()) },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    chunkSizeWarningLimit: 1500,
  },
  server: {
    host: "127.0.0.1",
    proxy: { "/api": process.env["WATCHTALK_WEB_API"] ?? "http://127.0.0.1:8765" },
  },
});
