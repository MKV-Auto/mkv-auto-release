"""
DiscDB metadata overlay onto local MakeMKV scan rows.

Only metadata fields from TheDiscDB are merged. MakeMKV-owned structural and rip-facing
fields (e.g. source_file, comment, segment_map, duration, streams, chapters) must never
be overwritten from DiscDB payloads.
"""
from __future__ import annotations

import logging

from core.angles import discdb_entry_for_title
from core.title_type_normalize import normalize_title_type_for_storage as _canonical_title_type

log = logging.getLogger(__name__)

# DiscDB keys we may copy onto a local title dict. Explicitly excludes `comment` (MakeMKV).
_DISCDB_METADATA_KEYS = ("type", "season", "episode", "title", "description", "episode_name")


def merge_discdb_enrichment_into_titles(
    titles: list[dict],
    discdb_tracks: dict[str, dict] | None,
    *,
    content_hash: str | None = None,
    strip_discdb_ignore_type: bool = False,
) -> list[dict]:
    """
    Enrich local scan titles with DiscDB metadata.

    Local scan is canonical for structure (index, source_file, segment_map, streams, size,
    duration, chapters). DiscDB is enrichment-only. ``comment`` is never read from DiscDB.

    When ``strip_discdb_ignore_type`` is True (DiscDB prefill + full labeling), do not copy
    DiscDB ``type`` when it resolves to ``ignore`` (including missing/blank type, matching
    DB overlay semantics).
    """
    if not titles or not discdb_tracks:
        return titles or []

    def _norm_source(val: str | None) -> str | None:
        if not val:
            return None
        return str(val).strip()

    def _basename(val: str | None) -> str | None:
        if not val:
            return None
        s = str(val).replace("\\", "/")
        return s.rsplit("/", 1)[-1]

    # TheDiscDB key for a local playlist: exact name first, then basename.
    key_by_source: dict[str, str] = {}
    key_by_basename: dict[str, str] = {}
    for sf in discdb_tracks:
        sf_norm = _norm_source(sf)
        if not sf_norm:
            continue
        key_by_source.setdefault(sf_norm, sf)
        base = _basename(sf_norm)
        if base:
            key_by_basename.setdefault(base, sf)

    def _discdb_key_for_local(t: dict) -> str | None:
        src = _norm_source(t.get("source_file") or t.get("track_id") or t.get("title_id"))
        if not src:
            return None
        if src in key_by_source:
            return key_by_source[src]
        return key_by_basename.get(_basename(src) or "")

    enriched: list[dict] = []
    for t in titles:
        enriched.append(dict(t))

    # Each angle of a multi-angle playlist takes TheDiscDB's entry for its own
    # segment map; a playlist TheDiscDB lists once labels angle 1 only (#904).
    enrichment_by_id: dict[int, dict] = {}
    matched_keys: set[str] = set()
    for t in titles:
        key = _discdb_key_for_local(t)
        if key is None:
            continue
        matched_keys.add(key)
        payload = discdb_entry_for_title(discdb_tracks, key, t)
        if not isinstance(payload, dict):
            continue
        pl = dict(payload)
        for dropped in ("index", "order", "Order", "angles", "angle", "segment_map"):
            pl.pop(dropped, None)
        enrichment_by_id[id(t)] = pl

    unmatched: list[tuple[str | None, dict]] = [
        (sf, payload) for sf, payload in discdb_tracks.items() if sf not in matched_keys
    ]

    for idx, t in enumerate(enriched):
        payload = enrichment_by_id.get(id(titles[idx]))
        if not payload:
            continue
        for key in _DISCDB_METADATA_KEYS:
            if key not in payload or payload[key] is None:
                continue
            if key == "type" and strip_discdb_ignore_type:
                raw_tv = payload.get("type")
                if raw_tv is None or (isinstance(raw_tv, str) and not raw_tv.strip()):
                    resolved_tv = "ignore"
                else:
                    resolved_tv = raw_tv
                if _canonical_title_type(resolved_tv) == "ignore":
                    continue
            t[key] = payload[key]

    if unmatched:
        try:
            sample = [sf for sf, _ in unmatched[:5]]
            log.warning(
                "DiscDB enrichment: %d tracks had no matching local title (disc_hash=%s, samples=%r)",
                len(unmatched),
                (content_hash or "")[:12] if content_hash else None,
                sample,
            )
        except Exception:
            pass

    return enriched
