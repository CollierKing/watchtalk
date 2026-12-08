// Light and dark theme for the web app: stored choice, system default and the browser's theme color.

import {
  createContext,
  useContext,
  useLayoutEffect,
  useMemo,
  useState,
  type ComponentType,
  type ReactNode,
} from 'react';

// MARK: - Contract

export type AppTheme = 'light' | 'dark';

export interface ApplicationThemeOptions {
  storageKey: string;
  lightThemeColor?: string;
  darkThemeColor?: string;
}

export interface ApplicationThemeContextValue {
  theme: AppTheme;
  toggleTheme(): void;
}

export interface ApplicationThemeContract {
  ThemeProvider: ComponentType<{ children: ReactNode }>;
  useTheme(): ApplicationThemeContextValue;
}

const DEFAULT_LIGHT_THEME_COLOR = '#f1f1ee';
const DEFAULT_DARK_THEME_COLOR = '#151514';

// MARK: - Factory

/**
 * Creates an isolated persisted theme contract for one application.
 *
 * The product owns the storage key. The shared implementation owns root data
 * attributes, browser color-scheme synchronization, and theme-color metadata.
 */
export function createApplicationTheme({
  storageKey,
  lightThemeColor = DEFAULT_LIGHT_THEME_COLOR,
  darkThemeColor = DEFAULT_DARK_THEME_COLOR,
}: ApplicationThemeOptions): ApplicationThemeContract {
  const ThemeContext = createContext<ApplicationThemeContextValue>({
    theme: 'light',
    toggleTheme: () => undefined,
  });

  function initialTheme(): AppTheme {
    if (typeof document === 'undefined') return 'light';
    const bootstrappedTheme = document.documentElement.dataset['theme'];
    if (bootstrappedTheme === 'light' || bootstrappedTheme === 'dark') return bootstrappedTheme;
    try {
      const storedTheme = window.localStorage.getItem(storageKey);
      if (storedTheme === 'light' || storedTheme === 'dark') return storedTheme;
    } catch {
      // Storage can be unavailable in privacy-restricted browser contexts.
    }
    return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }

  function applyTheme(theme: AppTheme): void {
    document.documentElement.dataset['theme'] = theme;
    document.documentElement.dataset['mode'] = theme;
    document.documentElement.style.colorScheme = theme;
    document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')?.setAttribute(
      'content',
      theme === 'dark' ? darkThemeColor : lightThemeColor,
    );
    try {
      window.localStorage.setItem(storageKey, theme);
    } catch {
      // The in-memory theme still works when persistence is unavailable.
    }
  }

  /** Provides the configured application theme to one React tree. */
  function ThemeProvider({ children }: { children: ReactNode }) {
    const [theme, setTheme] = useState<AppTheme>(initialTheme);

    useLayoutEffect(() => applyTheme(theme), [theme]);

    const value = useMemo<ApplicationThemeContextValue>(() => ({
      theme,
      toggleTheme: () => setTheme((current) => current === 'light' ? 'dark' : 'light'),
    }), [theme]);

    return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
  }

  function useTheme(): ApplicationThemeContextValue {
    return useContext(ThemeContext);
  }

  return { ThemeProvider, useTheme };
}
