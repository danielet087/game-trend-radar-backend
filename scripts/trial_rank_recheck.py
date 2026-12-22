"""Read-only trial: which extra rechecks the wishlist-rank rule adds today."""
from copy import deepcopy
from datetime import datetime, timezone

from radar_backend.adapters import queue_inputs, scheduler_status as s
from radar_backend.domain import official_queue as q, wishlist_rank

captured = {}


def capture(*args, now, **kwargs):
    captured["args"], captured["now"] = args, now
    return {}


s.build_status = capture
s.worker.save = lambda *a, **k: None  # nothing is written
s.export_status(now=datetime.now(timezone.utc))
args, now = captured["args"], captured["now"]
wish = queue_inputs.read_wishlist()
ranks, status = wishlist_rank.usable_ranks(wish, now)
print("RANKS", status, wish.get("fetched_at") if isinstance(wish, dict) else wish)
new, info = queue_inputs.make_queue(deepcopy(args[0]), *args[1:], now=now)
real = q.official_refresh_days
q.official_refresh_days = lambda f, t=None, top=False: real(f, t, False)
old, _ = queue_inputs.make_queue(deepcopy(args[0]), *args[1:], now=now)
q.official_refresh_days = real
before = {str(r["appid"]) for r in old}
extra = [r for r in new if str(r["appid"]) not in before]
obs = q.latest_official_observations(args[0], args[2], args[6], args[7], now=now)
print("QUEUE", info["status"], "old", len(old), "new", len(new), "extra", len(extra))
for r in sorted(extra, key=lambda r: ranks[str(r["appid"])]):
    o = obs[str(r["appid"])]
    print("EXTRA", r["appid"], r["name"], ranks[str(r["appid"])], o.followers, o.checked_at, r["release_date"], sep=" | ")
low = [a for a, o in obs.items() if o.followers < 3000 and ranks and ranks.get(a, 9999) <= 2000]
print("LOW_TOP_TOTAL", len(low))
