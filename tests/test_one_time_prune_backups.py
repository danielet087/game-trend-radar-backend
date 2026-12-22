import pytest

from scripts import one_time_prune_backups as prune


def everything():
    assets = [{"name": str(number), "state": "uploaded"} for number in range(3)]
    return [{"id": identifier, "tag_name": prune.PREFIX + day, "assets": assets}
            for day, identifier in {**prune.KEEP, **prune.DELETE}.items()]


def test_only_the_agreed_days_go():
    assert len(prune.KEEP) == 32 and len(prune.DELETE) == 37
    assert {day for day in prune.KEEP if day < "2026-11-23"} == {"2026-10-15", "2026-11-01"}
    assert max(prune.DELETE) == "2026-11-22"
    newer = {"id": 1, "tag_name": prune.PREFIX + "2026-12-23", "assets": []}
    assert dict(prune.check([*everything(), newer])) == prune.DELETE


def test_a_second_run_has_nothing_left():
    kept = [release for release in everything() if release["id"] in prune.KEEP.values()]
    assert prune.check(kept) == []


def test_a_missing_kept_backup_or_another_release_stops_before_deleting():
    releases = everything()
    with pytest.raises(ValueError):
        prune.check([release for release in releases if release["id"] != prune.KEEP["2026-11-01"]])
    changed = [{**release, "tag_name": "other"} if release["id"] == prune.DELETE["2026-10-16"] else release
               for release in releases]
    with pytest.raises(ValueError):
        prune.check(changed)
