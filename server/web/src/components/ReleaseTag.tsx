import { Popover } from "@cloudflare/kumo/components/popover";
import { RocketLaunchIcon } from "@phosphor-icons/react/dist/icons/RocketLaunch";
import type { Release } from "../lib/api.ts";
import { releaseItem } from "../lib/releases.ts";

// MARK: - Release tag

/** What a release changed, in a popup: the same on a chart's line as on a row's tag. */
export function ReleasePopup({ title, items }: { title: string; items: { title: string; text: string }[] }) {
  return (
    <Popover.Content className="info-pop">
      <Popover.Title>{title}</Popover.Title>
      <ul className="release-list">
        {items.map((item) => (
          <li key={item.title + item.text}>
            <b>{item.title}</b>
            <span>{item.text}</span>
          </li>
        ))}
      </ul>
    </Popover.Content>
  );
}

/** Marks a row whose calls are the first on a release; opens to say which and what changed. */
export function ReleaseTag({ releases, zone }: { releases: readonly Release[]; zone: string | null }) {
  if (releases.length === 0) return null;
  return (
    <Popover>
      <Popover.Trigger
        openOnHover
        delay={150}
        render={
          <button type="button" className="release-tag">
            <RocketLaunchIcon size={13} weight="fill" aria-hidden />
            {releases.length === 1 ? "Release" : `${releases.length} releases`}
          </button>
        }
      />
      <ReleasePopup title={releases.length === 1 ? "Release" : "Releases"} items={releases.map((release) => releaseItem(release, zone))} />
    </Popover>
  );
}

/** Marks a benchmark batch on another commit than the batch before it. */
export function NewCommitTag() {
  return (
    <span className="release-tag plain">
      <RocketLaunchIcon size={13} weight="fill" aria-hidden />
      New commit
    </span>
  );
}
