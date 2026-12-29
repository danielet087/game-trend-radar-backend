"""Real SQLite primary checkpoints and the external-dispatch durability gate."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
import yaml

from radar_backend.application.content_dispatch import ContentDispatchServices, dispatch_content_event
from radar_backend.domain.content_dispatch import DispatchConfiguration, DispatchDelivery
from radar_backend.publication.database_intents import REPOSITORY, persist_dispatch_state
from radar_backend.publication.official_checkpoint import CHECKPOINT, MASTER, COHORT
from radar_backend.publication.steam import write_json
from radar_backend.state.growth import GrowthProgressWriter
from radar_core.storage import documents, primary, primary_store
from radar_core.storage.sql import SqliteClient, StorageError

NOW = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
SOURCE = REPOSITORY + '@main'


def checkpoint():
    return {'version': 1, 'cohort': COHORT, 'official_results': {},
            'pending_candidates': {}, 'attempt_events': [], 'content_dispatches': {},
            'rate_limit_count': 0, 'next_request_after_taipei': None}


def raw(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + '\n').encode()


@pytest.fixture
def db(tmp_path, monkeypatch):
    database = SqliteClient()
    documents.initialize(database)
    cp, master = checkpoint(), {'version': 1, 'games': [], 'count': 0}
    documents.publish_snapshot(database, SOURCE, 'a' * 40,
        {CHECKPOINT: raw(cp), MASTER: raw(master), 'data/other.json': b'{ "keep": 42 }\n'}, NOW.isoformat())
    primary_store.activate_primary(database, SOURCE)
    monkeypatch.setattr(primary, 'client', lambda: database)
    write_json(tmp_path / CHECKPOINT, cp)
    write_json(tmp_path / MASTER, master)
    yield database
    database.close()


def publisher(root):
    cp = json.loads((root / CHECKPOINT).read_bytes())
    master = json.loads((root / MASTER).read_bytes())
    return SimpleNamespace(root=root, baseline={'checkpoint': deepcopy(cp), 'master': deepcopy(master)},
        baseline_present={'checkpoint': True, 'master': True}, clock=lambda: NOW,
        pending_path=root / 'output/official-pending.json'), cp, master


def result():
    return {'appid': 123, 'official_followers': 6000, 'release_date': '2026-10-25',
            'store_date_exact': True, 'release_display_precision': 'date_full',
            'official_checked_at_taipei': NOW.isoformat(),
            'group_id64': '103582791429521531', 'official_source': 'Steam Community XML memberCount'}


def test_dispatch_sees_acknowledged_master_and_pending_intent_before_post(db, tmp_path):
    owner, cp, master = publisher(tmp_path)
    observation = result()
    cp['official_results']['123'] = observation
    master['games'].append({'appid': 123, 'followers': 6000, 'follower_checked_at': NOW.isoformat()})
    master['count'] = 1
    called = []
    def send(config, payload):
        current = primary.read_json(REPOSITORY, CHECKPOINT)
        assert current['content_dispatches']['123']['status'] == 'pending'
        assert primary.read_json(REPOSITORY, MASTER)['games'][0]['appid'] == 123
        called.append(payload)
        return DispatchDelivery(http=204)
    services = ContentDispatchServices(lambda: NOW,
        lambda: DispatchConfiguration('owner/content', 'secret', REPOSITORY), send, lambda *a, **k: None)
    assert dispatch_content_event(cp, observation, services=services,
        persist=lambda state: persist_dispatch_state(owner, state, master)) == 'dispatched'
    assert len(called) == 1
    assert primary.read_json(REPOSITORY, CHECKPOINT)['content_dispatches']['123']['status'] == 'dispatched'
    assert cp['official_results']['123'] is observation
    assert primary.read_files(REPOSITORY, ['data/other.json'])[1]['data/other.json'] == b'{ "keep": 42 }\n'
    assert db.execute('SELECT COUNT(*) AS n FROM radar_operations')[0]['n'] == 2


def test_dispatch_intents_wait_for_no_git_projection_so_gc_frees_old_checkpoints(db, tmp_path):
    owner, cp, master = publisher(tmp_path)
    cp['official_results']['123'] = result()
    services = ContentDispatchServices(lambda: NOW,
        lambda: DispatchConfiguration('owner/content', 'secret', REPOSITORY),
        lambda *args: DispatchDelivery(http=204), lambda *a, **k: None)
    assert dispatch_content_event(cp, cp['official_results']['123'], services=services,
        persist=lambda state: persist_dispatch_state(owner, state, master)) == 'dispatched'
    rows = db.execute('SELECT generation,manifest_digest,delivery_target FROM radar_operations ORDER BY generation')
    assert [row['delivery_target'] for row in rows] == ['database_only', 'database_only']
    # Once replicated, only the newest snapshot is still a root.
    with primary_store.maintenance(db, 'replicate'):
        documents._ack(db, SOURCE, rows[-1]['generation'])
    documents.garbage_collect(db, exclusive=True)
    stored = {row['digest'] for row in db.execute('SELECT digest FROM radar_objects')}
    assert rows[0]['manifest_digest'] not in stored and rows[-1]['manifest_digest'] in stored


def test_database_failure_never_sends_and_preserves_replayable_intent(db, tmp_path, monkeypatch):
    owner, cp, master = publisher(tmp_path)
    cp['official_results']['123'] = result()
    def fail(*args, **kwargs):
        raise StorageError('PRIMARY_UNAVAILABLE', 'Primary unavailable')
    monkeypatch.setattr(primary, 'write_files', fail)
    services = ContentDispatchServices(lambda: NOW,
        lambda: DispatchConfiguration('owner/content', 'secret'),
        lambda *args: pytest.fail('POST cannot precede DB ACK'), lambda *a, **k: None)
    with pytest.raises(StorageError):
        dispatch_content_event(cp, result(), services=services,
            persist=lambda state: persist_dispatch_state(owner, state, master))
    pending = json.loads(owner.pending_path.read_bytes())
    assert pending['recovery_eligible'] is True
    assert pending['observed']['checkpoint']['content_dispatches']['123']['status'] == 'pending'


def test_intent_cas_conflict_replays_frozen_changes_and_preserves_concurrent_queue(db, tmp_path, monkeypatch):
    owner, cp, master = publisher(tmp_path)
    cp['official_results']['123'] = result()
    original = primary.write_files
    attempts = []
    def write(repository, files, **kwargs):
        attempts.append(kwargs['operation_id'])
        if len(attempts) == 1:
            head, remote = primary.read_files(REPOSITORY, [CHECKPOINT])
            value = json.loads(remote[CHECKPOINT])
            value['pending_candidates']['999'] = {'appid': 999, 'name': 'Concurrent Twitch'}
            original(repository, {CHECKPOINT: raw(value)}, base_generation=head['generation'],
                     operation_id='competing-queue-write')
        return original(repository, files, **kwargs)
    monkeypatch.setattr(primary, 'write_files', write)
    persist_dispatch_state(owner, cp, master)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    saved = primary.read_json(REPOSITORY, CHECKPOINT)
    assert saved['pending_candidates']['999']['appid'] == 999
    assert saved['official_results']['123']['official_followers'] == 6000


def test_dispatch_never_sends_an_observation_superseded_during_db_merge(db, tmp_path):
    owner, cp, master = publisher(tmp_path)
    observation = result()
    cp['official_results']['123'] = observation
    head, files = primary.read_files(REPOSITORY, [CHECKPOINT])
    newer = json.loads(files[CHECKPOINT])
    newer['official_results']['123'] = {**observation, 'official_followers': 9000,
                                       'official_checked_at_taipei': '2026-10-15T11:00:00Z'}
    primary.write_files(REPOSITORY, {CHECKPOINT: raw(newer)},
                        base_generation=head['generation'], operation_id='newer-count')
    services = ContentDispatchServices(lambda: NOW,
        lambda: DispatchConfiguration('owner/content', 'secret'),
        lambda *args: pytest.fail('A superseded event must not be sent'), lambda *a, **k: None)
    assert dispatch_content_event(cp, observation, services=services,
        persist=lambda state: persist_dispatch_state(owner, state, master)) == 'superseded'
    assert cp['official_results']['123']['official_followers'] == 9000


def test_growth_observation_is_durable_before_return_and_db_failure_stops(db, tmp_path, monkeypatch):
    output = tmp_path / 'output/growth.json'
    path = tmp_path / CHECKPOINT
    writer = GrowthProgressWriter(output, path)
    cp = json.loads(path.read_bytes())
    cp['official_growth_observations'] = {'123': result()}
    report = {'measurements': [{'appid': 123, 'followers': 6000, 'at': NOW.isoformat()}], 'events': []}
    writer.save(cp, report)
    assert primary.read_json(REPOSITORY, CHECKPOINT)['official_growth_observations']['123']['official_followers'] == 6000
    assert json.loads(output.with_name('growth-database-pending.json').read_bytes())['recovery_eligible'] is False
    # Progress is database-only: the final checkpoint publication projects the
    # head once instead of acknowledging every measurement's save.
    progress = db.execute("SELECT delivery_target FROM radar_operations WHERE source_id=? AND operation_id LIKE 'steam-growth-%'", (SOURCE,))
    assert [row['delivery_target'] for row in progress] == ['database_only']
    cp['official_growth_observations']['123']['official_followers'] = 7000
    cp['official_growth_observations']['123']['official_checked_at_taipei'] = '2026-10-15T11:00:00+00:00'
    def fail(*a, **k):
        raise StorageError('PRIMARY_UNAVAILABLE', 'Primary unavailable')
    monkeypatch.setattr(primary, 'write_files', fail)
    with pytest.raises(StorageError):
        writer.save(cp, report)
    pending = json.loads(output.with_name('growth-database-pending.json').read_bytes())
    assert pending['recovery_eligible'] is True
    assert pending['observed']['official_growth_observations']['123']['official_followers'] == 7000


def test_twitch_collection_uses_and_pins_database_bytes_before_collecting(db, monkeypatch):
    from radar_backend.jobs import reconcile_twitch_official_queue as job
    files = {name: raw({'database_path': name}) for name in job.TWITCH_INPUTS}
    head = documents.publish_snapshot(db, job.FRONTEND_SOURCE, 'b' * 40, files, NOW.isoformat())
    primary_store.activate_primary(db, job.FRONTEND_SOURCE)
    sequence = []
    original_pin = primary_store.pin_evidence
    def pin(*args, **kwargs):
        sequence.append('pin')
        return original_pin(*args, **kwargs)
    def collect(root, proof, master, state, **kwargs):
        sequence.append('collect')
        assert proof == {'source_database_revision': head['manifest_digest'],
            'source_database_generation': head['generation'], 'source_database_namespace': job.FRONTEND_SOURCE}
        assert {name: (root / name).read_bytes() for name in files} == files
        return {'database': True}
    monkeypatch.setattr(primary_store, 'pin_evidence', pin)
    monkeypatch.setattr(job, 'collect', collect)
    assert job.collect_from_database({'games': []}, {}, caches=[], max_seconds=1) == {'database': True}
    assert sequence == ['pin', 'collect']
    # Only what the content backend reads back is kept once the snapshot is replaced.
    primary_store.publish_patch(
        db, job.FRONTEND_SOURCE, base_generation=head['generation'], operation_id='later',
        changed={name: raw({'later': name}) for name in job.TWITCH_INPUTS}, projection_required=False)
    pin_row, = db.execute('SELECT * FROM radar_evidence')
    assert pin_row['evidence_id'] == job.PROOF_PIN + head['manifest_digest']
    kept = documents._read_manifests(db, {pin_row['manifest_digest']})[0][pin_row['manifest_digest']]
    assert set(kept) == set(job.PROOF_PATHS)
    old_head, old = primary_store.read_files(db, job.FRONTEND_SOURCE, job.PROOF_PATHS, revision=head['manifest_digest'])
    assert old == {name: files[name] for name in job.PROOF_PATHS}
    assert (old_head['manifest_digest'], old_head['generation']) == (head['manifest_digest'], head['generation'])


def test_a_pin_from_before_the_change_does_not_stop_the_next_intake(db, monkeypatch):
    from radar_backend.jobs import reconcile_twitch_official_queue as job
    files = {name: raw({'database_path': name}) for name in job.TWITCH_INPUTS}
    head = documents.publish_snapshot(db, job.FRONTEND_SOURCE, 'b' * 40, files, NOW.isoformat())
    primary_store.activate_primary(db, job.FRONTEND_SOURCE)
    primary_store.pin_evidence(db, job.FRONTEND_SOURCE, revision=head['manifest_digest'], paths=job.TWITCH_INPUTS,
                               evidence_id='steam-twitch-' + head['manifest_digest'])
    monkeypatch.setattr(job, 'collect', lambda *a, **k: {'database': True})
    for _ in range(2):
        assert job.collect_from_database({'games': []}, {}, caches=[], max_seconds=1) == {'database': True}


def test_production_workflows_use_primary_entries():
    root = Path(__file__).resolve().parents[1] / '.github/workflows'
    official = yaml.safe_load((root / 'steam-official-daily-catchup-250.yml').read_text())
    job = official['jobs']['follower-catchup']
    # Since 2026-12-04 neither repository variable is read: the database is the
    # only mode, and a pause means stopping the Worker or disabling the workflow.
    assert 'if' not in job
    commands = '\n'.join(step.get('run', '') for step in job['steps'])
    assert 'python -u -m radar_backend.jobs.official_followers' in commands
    assert 'python -u -m radar_backend.jobs.reconcile_twitch_official_queue' in commands
    assert 'radar_backend.adapters.twitch_intake' not in commands
    # Loading the state again replaces every document, so the run keeps the code it tested.
    assert commands.count('python -m radar_core.storage.workspace hydrate') == 4


def test_a_merge_starts_only_the_tests():
    """Production jobs run on their schedule, after another job, or by hand (YAML reads the key ``on`` as True)."""
    root = Path(__file__).resolve().parents[1] / '.github/workflows'
    started = {path.name for path in root.glob('*.yml') if 'push' in yaml.safe_load(path.read_text())[True]}
    assert started == {'test-radar-core.yml', 'test-scheduled-failure-notice.yml'}


STEAM_WORKFLOWS = ('steam-two-phase.yml', 'steam-official-daily-catchup-250.yml', 'steam-public-growth.yml')


@pytest.mark.parametrize('name', STEAM_WORKFLOWS)
def test_steam_workflows_reach_the_frontend_only_through_the_database(name):
    """No Git command, no long-lived token, no steam-state branch, no repository variables."""
    text = (Path(__file__).resolve().parents[1] / '.github/workflows' / name).read_text()
    for gone in ('FRONTEND_REPO_TOKEN', 'STEAM_CHECKPOINT_TOKEN', 'vars.',
                 '--frontend-path', '--auth-script', 'RADAR_DATABASE_MIGRATION_PAUSE', 'RADAR_DATABASE_PRIMARY'):
        assert gone not in text, gone
    workflow = yaml.safe_load(text)
    # Nothing is pushed: only the notification job may write (its state branch).
    assert workflow['permissions'] == {'contents': 'read'}
    for job in workflow['jobs'].values():
        for step in job.get('steps', []):
            assert not re.search(r'\bgit\s', step.get('run', '')), step.get('name')
            if step.get('uses', '').startswith('actions/checkout@'):
                assert step['with']['persist-credentials'] is False


@pytest.mark.parametrize('name', STEAM_WORKFLOWS)
def test_steam_workflows_read_backend_state_only_after_loading_it_from_the_database(name):
    """data/, experiments/ and reports/ come from the database; Git copies are not inputs."""
    workflow = yaml.safe_load((Path(__file__).resolve().parents[1] / '.github/workflows' / name).read_text())
    loads = 0
    for job in workflow['jobs'].values():
        steps = job.get('steps', [])
        first = next((index for index, step in enumerate(steps)
                      if 'radar_core.storage.workspace hydrate' in step.get('run', '')), len(steps))
        loads += first < len(steps)
        for step in steps[:first]:
            text = step.get('run', '') + repr(step.get('with', {})) + repr(step.get('env', {}))
            for prefix in ('data/', 'experiments/', 'reports/'):
                assert prefix not in text, (step.get('name'), prefix)
    # steam-two-phase also loads the state in its separate wishlist-rank job.
    assert loads == (2 if name == 'steam-two-phase.yml' else 1)


def test_growth_reads_the_catalog_snapshot_and_runs_the_builder_from_a_code_checkout():
    steps = yaml.safe_load((Path(__file__).resolve().parents[1] / '.github/workflows/steam-public-growth.yml')
                           .read_text())['jobs']['observe']['steps']
    catalog = next(step for step in steps if step.get('id') == 'catalog')
    assert catalog['run'] == 'python -m radar_backend.jobs.publish_steam frontend-input --root frontend'
    code = next(step for step in steps if step.get('name') == "Check out the frontend's insights builder")
    assert code['with'] == {'repository': 'danielet087/game-trend-radar', 'ref': 'main',
                            'token': '${{ secrets.FRONTEND_READ_TOKEN }}', 'path': 'frontend-code',
                            'sparse-checkout': 'scripts', 'persist-credentials': False}
    names = [step.get('name') for step in steps]
    publish = next(step for step in steps if step.get('id') == 'publish')
    assert names.index(code['name']) < names.index(publish['name'])
    assert publish['env']['INPUT_REVISION'] == '${{ steps.catalog.outputs.revision }}'
    assert '--input-revision "$INPUT_REVISION"' in publish['run']
