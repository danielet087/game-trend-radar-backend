"""Read inputs, project the scheduler dashboard and save its destination only."""
from __future__ import annotations

def export_status(*, output, now=None, clock, read, is_file, save, build_status,
                  checkpoint_path, eligible_path, prefilter_path,
                  candidate_state_path, twitch_state_path):
    observed = now or clock()
    optional = lambda path: read(path) if is_file(path) else {}
    status = build_status(
        read(checkpoint_path), read(eligible_path), read(prefilter_path), now=observed,
        candidate_state=optional(candidate_state_path),
        twitch_state=optional(twitch_state_path),
    )
    save(output, status)
    return status
