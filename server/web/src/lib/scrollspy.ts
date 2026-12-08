// MARK: - Scrollspy

/** Room for the sticky app header above a section scrolled to the top. Matches `scroll-margin-top` in styles.css. */
export const HEADER_OFFSET = 70;

/**
 * Which section is in view, given each section's top relative to the window.
 *
 * The last section whose top has reached `offset`; the first while none has;
 * the last once the page bottom is reached, since a short last section can
 * never scroll up to `offset`. -1 when there are no sections.
 */
export function activeSection(tops: readonly number[], offset: number, atBottom: boolean): number {
  if (tops.length === 0) return -1;
  if (atBottom) return tops.length - 1;
  let active = 0;
  tops.forEach((top, index) => {
    if (top - offset <= 1) active = index;
  });
  return active;
}
