"""Multi-angle playlists: every angle is its own title (#904, mkv-auto-release#16).

MakeMKV lists each angle of a playlist as a separate title: same playlist file,
its own title number, its own segment map. Star Wars uses angles for localized
opening crawls; Star Trek TOS uses them for the remastered and original-effects
versions of an episode.

Three facts everything here follows from:

* A title row is identified by ``(source_file, angle)``, never by the playlist
  name alone. Angle 1 is the row a bare playlist name means.
* MakeMKV's "copy all" writes angle 1 only. An alternate angle (angle > 1) is
  written only when it is asked for by title number.
* An alternate angle is ignored until something un-ignores it: TheDiscDB naming
  it, or the user ticking it. Ignored is the existing "not part of this job"
  state, so labelling, post-process and transfer need no second concept.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def title_angle(title: Any) -> int:
    """Angle number of a title row or scan dict; 1 when unset or unreadable."""
    try:
        angle = int(_get(title, "angle") or 1)
    except (TypeError, ValueError):
        return 1
    return angle if angle >= 1 else 1


def is_alternate_angle(title: Any) -> bool:
    return title_angle(title) > 1


def title_key(title: Any) -> Optional[tuple[str, int]]:
    """``(source_file, angle)``: what identifies a title on its disc."""
    source = _get(title, "source_file") or _get(title, "track_id")
    if not source:
        return None
    return (str(source), title_angle(title))


def _is_ignored(title: Any) -> bool:
    return str(_get(title, "type") or "").strip().lower() == "ignore"


def normalize_segment_map(value: Any) -> str:
    """Segment map with whitespace removed, so two sources compare equal."""
    return "".join(str(value or "").split())


def selected_alternate_angles(titles: Iterable[Any]) -> list[Any]:
    """Alternate angles that should be copied: un-ignored, with a title number."""
    return [
        t for t in titles or []
        if is_alternate_angle(t) and not _is_ignored(t) and _get(t, "index") is not None
    ]


def rip_set_for_selected_angles(titles: Iterable[Any]) -> Optional[list[int]]:
    """Title numbers for a per-title copy, or None to keep "copy all".

    "Copy all" never writes an alternate angle, so one being selected means the
    whole job is copied by title: every title that is part of the job (not
    ignored, not folded into another title) plus the selected angles. With no
    alternate angle selected this returns None and the copy is exactly what it
    was before angles were tracked.
    """
    titles = list(titles or [])
    if not selected_alternate_angles(titles):
        return None
    indexes: set[int] = set()
    for t in titles:
        if _is_ignored(t) or _get(t, "subsumed_by_title_id") is not None:
            continue
        index = _get(t, "index")
        if index is None:
            continue
        try:
            indexes.add(int(index))
        except (TypeError, ValueError):
            continue
    return sorted(indexes)


def written_by_copy(title: Any, rip_set: Optional[Iterable[int]]) -> bool:
    """Whether this copy writes a file for the title.

    Per-title copy: only the titles it names. "Copy all": everything except
    alternate angles, which MakeMKV skips.
    """
    if rip_set:
        index = _get(title, "index")
        try:
            return index is not None and int(index) in {int(i) for i in rip_set}
        except (TypeError, ValueError):
            return False
    return not is_alternate_angle(title)


# ── TheDiscDB ────────────────────────────────────────────────────────────────
#
# TheDiscDB lists each angle as its own title with the same ``sourceFile`` and a
# different ``segmentMap``. The track mapping stays ``{sourceFile: payload}``;
# a playlist TheDiscDB lists more than once keeps its first title as that
# payload and adds every listing, in order, under ``payload["angles"]``.

def add_discdb_track(
    mapping: dict, source_file: str, payload: dict, segment_map: Any, order: Any = None
) -> None:
    """Add one TheDiscDB title to a ``{sourceFile: payload}`` mapping.

    A playlist listed once is stored exactly as before. A second listing of the
    same playlist turns the entry into an angle set. ``order`` is TheDiscDB's
    title index: the angles of a playlist are numbered in that order.
    """
    variant = dict(payload)
    variant["segment_map"] = segment_map
    variant["_order"] = order
    existing = mapping.get(source_file)
    if not isinstance(existing, dict):
        mapping[source_file] = dict(payload)
        mapping[source_file]["_variants"] = [variant]
        return
    existing["_variants"].append(variant)


def finish_discdb_tracks(mapping: dict) -> dict:
    """Turn the listings ``add_discdb_track`` collected into the final mapping.

    A playlist listed once ends up as its plain payload. A playlist listed more
    than once gets ``angles``: its listings in TheDiscDB order, numbered from 1,
    with the first one's fields as the entry's own (what angle 1 is called).
    """
    for source_file, payload in list(mapping.items()):
        if not isinstance(payload, dict):
            continue
        variants = payload.pop("_variants", None) or []
        if len(variants) < 2:
            continue
        variants = [
            v for _, v in sorted(
                enumerate(variants),
                key=lambda iv: (iv[1]["_order"] if isinstance(iv[1].get("_order"), int) else 10**9, iv[0]),
            )
        ]
        for n, v in enumerate(variants, start=1):
            v.pop("_order", None)
            v["angle"] = n
        first = {k: v for k, v in variants[0].items() if k not in ("segment_map", "angle")}
        mapping[source_file] = {**first, "angles": variants}
    return mapping


def discdb_entry_for_title(db_mapping: Any, source_file: Any, title: Any) -> Optional[dict]:
    """TheDiscDB's payload for one title, or None when it names nothing for it.

    ``source_file`` is the mapping key that matched the title's playlist.
    A playlist TheDiscDB lists once labels angle 1 only: a bare playlist name
    never labels an alternate angle. A playlist it lists per angle is matched
    by segment map, which is the one field that tells the angles apart; the
    listing order is used only when a segment map is missing on either side.
    """
    if not isinstance(db_mapping, dict) or source_file is None:
        return None
    entry = db_mapping.get(source_file)
    if not isinstance(entry, dict):
        return None
    angle = title_angle(title)
    variants = entry.get("angles")
    if not isinstance(variants, list) or not variants:
        return entry if angle == 1 else None
    wanted = normalize_segment_map(_get(title, "segment_map"))
    known = [v for v in variants if isinstance(v, dict)]
    if wanted and all(normalize_segment_map(v.get("segment_map")) for v in known):
        for v in known:
            if normalize_segment_map(v.get("segment_map")) == wanted:
                return v
        return None
    for v in known:
        if v.get("angle") == angle:
            return v
    return None


def titles_expected_from_copy(titles: Iterable[Any], job: Any) -> list[Any]:
    """The titles a job's copy should leave a file for.

    * A per-title copy chosen for selected angles writes exactly the titles it
      names.
    * "Copy all" writes everything except alternate angles.
    * A segment-reorder job's per-title copy (the only other writer of
      ``rip_set``; it always sets ``segment_reorder_state``) keeps its
      long-standing expectations; only an alternate angle it did not ask for
      is left out.
    """
    titles = list(titles or [])
    rip_set = _get(job, "rip_set")
    rip_set = rip_set if isinstance(rip_set, list) and rip_set else None
    if rip_set and not _get(job, "segment_reorder_state"):
        return [t for t in titles if written_by_copy(t, rip_set)]
    return [t for t in titles if not is_alternate_angle(t) or written_by_copy(t, rip_set)]
