import { useCallback, useEffect, useRef, useState, type MouseEvent } from "react";
import { activeSection, HEADER_OFFSET } from "../lib/scrollspy.ts";

// MARK: - Contents

export interface ContentsEntry {
  id: string;
  title: string;
}

const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/** The id of the section in view, and a function that scrolls to a section and marks it. */
function useScrollSpy(ids: readonly string[]): [string | null, (id: string) => void] {
  const [active, setActive] = useState<string | null>(ids[0] ?? null);
  // After a click the clicked entry stays marked until the reader scrolls on their own,
  // so a section near the bottom that cannot reach the top is still the one shown.
  const chosen = useRef<string | null>(null);

  useEffect(() => {
    let frame = 0;
    const measure = () => {
      frame = 0;
      if (chosen.current) return;
      const sections = ids.map((id) => document.getElementById(id));
      const present = sections.filter((section): section is HTMLElement => section !== null);
      const atBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2;
      const index = activeSection(present.map((section) => section.getBoundingClientRect().top), HEADER_OFFSET, atBottom);
      setActive(index >= 0 ? present[index]!.id : null);
    };
    const onScroll = () => {
      if (!frame) frame = window.requestAnimationFrame(measure);
    };
    const release = () => {
      chosen.current = null;
    };
    measure();
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onScroll);
    for (const name of ["wheel", "touchmove", "keydown"] as const) window.addEventListener(name, release, { passive: true });
    return () => {
      if (frame) window.cancelAnimationFrame(frame);
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onScroll);
      for (const name of ["wheel", "touchmove", "keydown"] as const) window.removeEventListener(name, release);
    };
  }, [ids]);

  const go = useCallback((id: string) => {
    const section = document.getElementById(id);
    if (!section) return;
    chosen.current = id;
    setActive(id);
    section.scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "start" });
    section.focus({ preventScroll: true });
    window.history.replaceState(null, "", `#${id}`);
  }, []);

  return [active, go];
}

/** The page's sections, the one in view marked; a click scrolls to it. Shown on wide windows only. */
export function Contents({ entries, label }: { entries: readonly ContentsEntry[]; label: string }) {
  const ids = useRef(entries.map((entry) => entry.id)).current;
  const [active, go] = useScrollSpy(ids);

  // A link to `#<section>` opens at that section once it is on the page.
  useEffect(() => {
    const id = window.location.hash.slice(1);
    if (!ids.includes(id)) return;
    const timer = window.setTimeout(() => document.getElementById(id)?.scrollIntoView({ block: "start" }), 0);
    return () => window.clearTimeout(timer);
  }, [ids]);

  const click = (event: MouseEvent<HTMLAnchorElement>, id: string) => {
    event.preventDefault();
    go(id);
  };

  return (
    <nav className="section-contents" aria-label={label}>
      <ul>
        {entries.map((entry) => (
          <li key={entry.id}>
            <a href={`#${entry.id}`} aria-current={active === entry.id ? "location" : undefined} onClick={(event) => click(event, entry.id)}>
              {entry.title}
            </a>
          </li>
        ))}
      </ul>
    </nav>
  );
}
