from datetime import date

from scripts.collect_public_growth import eligible


def admitted_game():
    return {
        "appid": 123, "name": "Twitch discovery", "followers": 812,
        "follower_checked_at": "2026-10-02T06:00:00Z",
        "steam_type": "game", "sexual_content_screened": True,
        "release_start": "2026-10-02", "release_end": "2026-10-02",
        "release_precision": "day", "release_display_precision": "date_full",
        "release_date_timezone": "Asia/Taipei", "release_time_utc": "2026-10-02T07:00:00Z",
        "twitch_admission": {
            "schema_version": 1, "method": "twitch_igdb_external_steam_v1", "appid": 123,
            "twitch_game_id": "22", "igdb_id": "33", "checked_at": "2026-10-02T08:00:00Z",
            "source_frontend_commit": "a" * 40,
            "source_enrollment": {"source": "igdb_first_release_date",
                "observed_at": "2026-10-01T08:00:00Z", "viewer_count": 8000, "min_viewers": 7000},
        },
    }


def test_growth_keeps_real_low_follower_source_through_the_release_day():
    row = admitted_game()
    assert eligible(row, date(2026, 9, 15))
    assert eligible(row, date(2026, 10, 2))
    assert not eligible(row, date(2026, 10, 3))
    del row["twitch_admission"]
    assert not eligible(row, date(2026, 10, 2))
