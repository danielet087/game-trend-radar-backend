"""The one-time deletion of September documents, against a local SQLite database."""
from pathlib import Path

from scripts.retire_documents import RETIRED, run
from tests.backend_database import SOURCE as BACKEND, BackendDatabase
from tests.frontend_database import SOURCE as FRONTEND, FrontendDatabase

ROOT = Path(__file__).resolve().parents[1]
LIVE = "experiments/steam_official_daily_catchup/checkpoint.json"
# Optional for the nightly list; only its manual continuation without refresh_today asks for it.
STILL_NAMED = "data/steam_followers_cache.json"


def databases():
    old = {source: {name: {"september": True} for name in names} for source, names in RETIRED.items()}
    frontend = FrontendDatabase({**old[FRONTEND], "data/catalog.json": {"games": []}})
    return frontend, BackendDatabase({**old[BACKEND], LIVE: {"games": {}}}, client=frontend.client)


def test_a_report_names_them_and_deletes_nothing():
    frontend, backend = databases()
    before = frontend.files(), backend.files()
    assert run(frontend.client) == {source: list(names) for source, names in RETIRED.items()}
    assert (frontend.files(), backend.files()) == before


def test_apply_deletes_exactly_those_and_can_run_again():
    frontend, backend = databases()
    before = {**frontend.files()}, {**backend.files()}
    run(frontend.client, apply=True)
    for database, files, source in zip((frontend, backend), before, (FRONTEND, BACKEND)):
        assert database.files() == {path: raw for path, raw in files.items() if path not in RETIRED[source]}
    commits = frontend.head()["generation"], backend.head()["generation"]
    assert run(frontend.client, apply=True) == {FRONTEND: [], BACKEND: []}
    assert (frontend.head()["generation"], backend.head()["generation"]) == commits


def test_no_program_here_reads_them_any_more():
    programs = {path: path.read_text(encoding="utf-8")
                for folder in ("radar_backend", "collectors", "scripts", ".github/workflows")
                for path in (ROOT / folder).rglob("*")
                if path.suffix in {".py", ".yml"} and path.name != "retire_documents.py"}
    for name in {name for names in RETIRED.values() for name in names} - {STILL_NAMED}:
        # The folder's date too: a program may join the path from its parts.
        clue = name.split("/")[1] if name.startswith("experiments/") else name.split("/")[-1]
        assert [str(path) for path, text in programs.items() if clue in text] == [], name
