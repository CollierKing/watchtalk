import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter, Navigate, RouterProvider } from "react-router";
import { Shell } from "./components/Shell.tsx";
import { mayRetry } from "./lib/api.ts";
import { ThemeProvider } from "./lib/theme.ts";
import { BenchmarkPage } from "./routes/Benchmark.tsx";
import { CallPage } from "./routes/Call.tsx";
import { CallsPage } from "./routes/Calls.tsx";
import { ChatPage } from "./routes/Chat.tsx";
import { SettingsPage } from "./routes/Settings.tsx";
import "./styles.css";

// MARK: - App

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      retry: (failures, error) => failures < 1 && mayRetry(error),
    },
  },
});

const router = createBrowserRouter([
  {
    path: "/",
    element: <Shell />,
    children: [
      { index: true, element: <CallsPage /> },
      { path: "calls/:id", element: <CallPage /> },
      { path: "benchmark", element: <BenchmarkPage /> },
      { path: "chat/:threadId?", element: <ChatPage /> },
      { path: "settings", element: <SettingsPage /> },
      { path: "*", element: <Navigate to="/" replace /> },
    ],
  },
]);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ThemeProvider>
  </StrictMode>,
);
