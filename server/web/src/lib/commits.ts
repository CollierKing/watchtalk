// MARK: - Commit titles

declare const __COMMITS__: Record<string, string>;

/** Titles of the commits up to this build, by short hash (vite.config.ts). Empty when built outside git. */
const TITLES: Record<string, string> = __COMMITS__;

/** What a commit changed, or undefined for one this build does not know. `-dirty` copies use their commit's title. */
export const commitTitle = (sha: string): string | undefined => TITLES[sha.replace(/-dirty$/, "")];
