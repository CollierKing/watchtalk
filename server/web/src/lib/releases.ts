import type { Batch, Release } from "./api.ts";
import { commitTitle } from "./commits.ts";
import { formatDateTime } from "./format.ts";

// MARK: - Releases in words

export const releaseName = (release: Pick<Release, "kind" | "value">) =>
  release.kind === "server" ? `Server ${release.value.replace(/-dirty$/, " (edited)")}` : `Watch app ${release.value}`;

/** What it changed, when this build knows the commit. */
export const releaseTitle = (release: Pick<Release, "kind" | "value">) =>
  release.kind === "server" ? commitTitle(release.value) : undefined;

export const releaseWhen = (release: Release, zone: string | null) => `First call ${formatDateTime(release.started, zone)}`;

/** A release as a heading and a line: what it changed when known, then which version and when. */
export function releaseItem(release: Release, zone: string | null): { title: string; text: string } {
  const title = releaseTitle(release);
  return { title: title ?? releaseName(release), text: `${title ? `${releaseName(release)}. ` : ""}${releaseWhen(release, zone)}` };
}

export const weekReleases = (releases: readonly Release[], week: string) => releases.filter((release) => release.week === week);

export const callReleases = (releases: readonly Release[], sessionId: string) => releases.filter((release) => release.session_id === sessionId);

/** One chart mark per day: a day can have several releases. */
export function releaseDays(releases: readonly Release[]): string[] {
  return [...new Set(releases.map((release) => release.day))];
}

/** Whether a batch ran on other commits than the one before it. `batches` is oldest first. */
export function isNewCommit(batches: readonly Batch[], index: number): boolean {
  const before = batches[index - 1];
  return before !== undefined && before.server_sha.join() !== batches[index]!.server_sha.join();
}
