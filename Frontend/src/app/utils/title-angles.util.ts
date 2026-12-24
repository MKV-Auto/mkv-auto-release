/**
 * Multi-angle playlists (#904).
 *
 * MakeMKV lists each angle of a playlist as its own title: same source file,
 * its own angle number. Angle 1 is what a normal copy writes. An alternate
 * angle (2 and up) is copied only when it is selected before the copy starts.
 */

export interface AngleGroup {
  sourceFile: string;
  /** Every angle of the playlist, lowest angle first. */
  titles: any[];
  /** True when the angles differ only in content, not in shape: same length
   *  and the same audio and subtitle tracks. Only such a group is folded. */
  alike: boolean;
}

export function titleAngle(title: any): number {
  const n = Number(title?.angle);
  return Number.isFinite(n) && n >= 1 ? Math.floor(n) : 1;
}

export function isAlternateAngle(title: any): boolean {
  return titleAngle(title) > 1;
}

function isIgnored(title: any): boolean {
  return (title?.type || '').toString().toLowerCase() === 'ignore';
}

function durationSeconds(title: any): number | null {
  const n = Number(title?.duration);
  return Number.isFinite(n) && n > 0 ? Math.round(n) : null;
}

/** Audio and subtitle tracks as a comparable string; null when unknown. */
function trackSignature(title: any): string | null {
  const streams = title?.streams;
  if (!Array.isArray(streams) || streams.length === 0) return null;
  return streams
    .map((s: any) => `${(s?.stream_type ?? s?.type ?? '').toString().toLowerCase()}:${(s?.language_code ?? s?.lang ?? '').toString().toLowerCase()}`)
    .filter((sig: string) => sig.startsWith('audio') || sig.startsWith('sub'))
    .sort()
    .join('|');
}

function anglesAlike(titles: any[]): boolean {
  const lengths = titles.map(durationSeconds);
  if (lengths.some((l) => l === null)) return false;
  if (new Set(lengths).size !== 1) return false;
  const tracks = titles.map(trackSignature);
  // Track lists are not always loaded; compare them only when every angle has one.
  if (tracks.every((t) => t !== null) && new Set(tracks).size !== 1) return false;
  return true;
}

/** Playlists with more than one angle, keyed by source file. */
export function buildAngleGroups(titles: any[] | null | undefined): Map<string, AngleGroup> {
  const bySource = new Map<string, any[]>();
  for (const t of titles || []) {
    const src = (t?.source_file || '').toString();
    if (!src) continue;
    const list = bySource.get(src);
    if (list) list.push(t);
    else bySource.set(src, [t]);
  }
  const groups = new Map<string, AngleGroup>();
  for (const [sourceFile, list] of bySource) {
    if (!list.some(isAlternateAngle)) continue;
    const sorted = [...list].sort((a, b) => titleAngle(a) - titleAngle(b));
    groups.set(sourceFile, { sourceFile, titles: sorted, alike: anglesAlike(sorted) });
  }
  return groups;
}

/** Alternate angles of a group that are not selected for the copy. */
export function unselectedAlternateAngles(group: AngleGroup | undefined): any[] {
  if (!group) return [];
  return group.titles.filter((t) => isAlternateAngle(t) && isIgnored(t));
}

/** True when any alternate angle is selected, which makes the copy run title by title. */
export function hasSelectedAlternateAngle(titles: any[] | null | undefined): boolean {
  return (titles || []).some((t) => isAlternateAngle(t) && !isIgnored(t));
}

/**
 * The type an alternate angle takes when it is selected: the type of angle 1
 * of the same playlist, since another angle of a movie is a movie.
 */
export function typeForSelectedAngle(group: AngleGroup | undefined, fallback: string): string {
  const first = group?.titles.find((t) => !isAlternateAngle(t));
  const type = (first?.type || '').toString();
  return type && type.toLowerCase() !== 'ignore' ? type : fallback;
}
