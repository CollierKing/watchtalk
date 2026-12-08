import { ChatCircleTextIcon } from "@phosphor-icons/react/dist/icons/ChatCircleText";
import { GearSixIcon } from "@phosphor-icons/react/dist/icons/GearSix";
import { MoonIcon } from "@phosphor-icons/react/dist/icons/Moon";
import { PhoneCallIcon } from "@phosphor-icons/react/dist/icons/PhoneCall";
import { SunIcon } from "@phosphor-icons/react/dist/icons/Sun";
import { TimerIcon } from "@phosphor-icons/react/dist/icons/Timer";
import { useQuery } from "@tanstack/react-query";
import { Link, NavLink, Outlet, useLocation } from "react-router";
import { api } from "../lib/api.ts";
import { queryKeys } from "../lib/query-keys.ts";
import { useTheme } from "../lib/theme.ts";

// MARK: - Shell

/** The Watch app's icon: a voice as bars. */
function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 32 32" aria-hidden>
      <rect width="32" height="32" rx="7" fill="#111827" />
      <path d="M6 14v4M10 11v10M14 8v16M18 10v12M22 7v18M26 13v6" stroke="#5ec8a0" strokeWidth="2.4" strokeLinecap="round" />
    </svg>
  );
}

/** The running server's version and commit; nothing until it answers. */
function ServerVersion() {
  const { data } = useQuery({ queryKey: queryKeys.server.all, queryFn: api.server, staleTime: Infinity });
  if (!data) return null;
  return (
    <span className="server-version" title={`Server ${data.version}, commit ${data.commit}`}>
      {data.version} · {data.commit}
    </span>
  );
}

export function Shell() {
  const { theme, toggleTheme } = useTheme();
  const { pathname } = useLocation();
  const onCalls = pathname === "/" || pathname.startsWith("/calls/");
  const other = theme === "dark" ? "Use light theme" : "Use dark theme";
  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="app-header-inner">
          <Link to="/" className="brand" aria-label="WatchTalk calls">
            <BrandMark />
            <span className="brand-word">WatchTalk</span>
          </Link>
          <nav className="nav" aria-label="Pages">
            <Link to="/" aria-current={onCalls ? "page" : undefined}>
              <PhoneCallIcon size={20} weight="bold" aria-hidden />
              Calls
            </Link>
            <NavLink to="/benchmark">
              <TimerIcon size={20} weight="bold" aria-hidden />
              Benchmark
            </NavLink>
            <NavLink to="/chat">
              <ChatCircleTextIcon size={20} weight="bold" aria-hidden />
              Chat
            </NavLink>
            <NavLink to="/settings">
              <GearSixIcon size={20} weight="bold" aria-hidden />
              Settings
            </NavLink>
          </nav>
          <div className="header-end">
            <ServerVersion />
            <button type="button" className="icon-button" aria-label={other} title={other} onClick={toggleTheme}>
              {theme === "dark" ? <SunIcon size={16} aria-hidden /> : <MoonIcon size={16} aria-hidden />}
            </button>
          </div>
        </div>
      </header>
      <main className="app-main">
        <Outlet />
      </main>
    </div>
  );
}
