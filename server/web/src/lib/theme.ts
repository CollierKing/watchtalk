import { createApplicationTheme } from "../design/theme.tsx";

// MARK: - Theme

/** System preference on first load; the toggle's choice persists per browser. */
export const { ThemeProvider, useTheme } = createApplicationTheme({ storageKey: "watchtalk:theme" });
