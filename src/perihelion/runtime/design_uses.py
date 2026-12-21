"""Pin only local clips actually presented for a shot's segments."""
from .store import digest, dump


def resolve(board, hits, proposed):
    shots = {shot.shot_id: shot.segment_ids for shot in board.shots}
    candidates = {(sid, c["clip_id"]): c for sid, clips in hits.items() for c in clips}
    uses, seen = [], set()
    if not isinstance(proposed, list):
        return uses
    for row in proposed:
        if not isinstance(row, dict):
            continue
        shot, sid, key = (row.get(k) for k in ("shot_id", "segment_id", "clip_ref"))
        if not all(isinstance(x, str) for x in (shot, sid, key)):
            continue
        clip = candidates.get((sid, key))
        if not clip or sid not in shots.get(shot, ()) or (shot,key) in seen:
            continue
        requested = row.get("borrow")
        allowed = clip.get("facets", [])
        borrow = [f for f in allowed if f in requested] if isinstance(requested, list) else allowed
        if not borrow:
            continue
        why = row.get("why")
        seen.add((shot,key))
        uses.append({"use_id": digest(dump([shot,sid,key]).encode()), "shot_id": shot,
                         "segment_id": sid, "clip_ref": key, "borrow": borrow,
                         "why": why[:300] if isinstance(why,str) else "", "clip": clip})
    return uses
