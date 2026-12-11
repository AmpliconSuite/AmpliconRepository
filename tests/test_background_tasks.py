import os
import time

from caper import background_tasks as bt


class _TaskCollection:
    def __init__(self, docs=None):
        self.docs = docs or []
        self.inserted = []

    def find(self, query):
        return self.docs

    def create_index(self, *args, **kwargs):
        return None

    def insert_one(self, doc):
        self.inserted.append(doc)

    def update_one(self, *args, **kwargs):
        return None


def _make_old(path, seconds=600):
    past = time.time() - seconds
    os.utime(path, (past, past))


def test_cleanup_stale_temp_dirs_removes_only_old_orphans(tmp_path, monkeypatch):
    tmp_root = tmp_path / 'tmp'
    tmp_root.mkdir()
    old_orphan = tmp_root / 'old_orphan'
    active = tmp_root / 'active'
    recent = tmp_root / 'recent'
    old_orphan.mkdir()
    active.mkdir()
    recent.mkdir()
    _make_old(old_orphan)
    _make_old(active)

    monkeypatch.setattr(
        bt,
        '_get_tasks_collection',
        lambda: _TaskCollection([{'temp_dir': str(active)}]),
    )

    removed = bt.cleanup_stale_temp_dirs(str(tmp_root), min_age_seconds=300)

    assert removed == 1
    assert not old_orphan.exists()
    assert active.is_dir()
    assert recent.is_dir()


def test_remove_temp_dir_refuses_paths_outside_tmp_root(tmp_path):
    tmp_root = tmp_path / 'tmp'
    outside = tmp_path / 'outside'
    tmp_root.mkdir()
    outside.mkdir()

    removed = bt._remove_temp_dir(str(outside), str(tmp_root))

    assert removed is False
    assert outside.is_dir()


def test_remove_temp_dir_refuses_tmp_root_itself(tmp_path):
    tmp_root = tmp_path / 'tmp'
    tmp_root.mkdir()

    removed = bt._remove_temp_dir(str(tmp_root), str(tmp_root))

    assert removed is False
    assert tmp_root.is_dir()


def test_remove_temp_dir_refuses_symlink_without_following(tmp_path):
    tmp_root = tmp_path / 'tmp'
    outside = tmp_path / 'outside'
    symlink_path = tmp_root / 'linked_outside'
    tmp_root.mkdir()
    outside.mkdir()
    symlink_path.symlink_to(outside, target_is_directory=True)

    removed = bt._remove_temp_dir(str(symlink_path), str(tmp_root))

    assert removed is False
    assert symlink_path.is_symlink()
    assert outside.is_dir()


def test_submit_removes_temp_dir_after_task_completion(tmp_path):
    tmp_root = tmp_path / 'tmp'
    temp_dir = tmp_root / 'task'
    tmp_root.mkdir()
    temp_dir.mkdir()
    tracker = bt.BackgroundTaskTracker(
        max_workers=1,
        cleanup_interval_seconds=60 * 60 * 24,
        tmp_root=str(tmp_root),
    )
    tracker._col = _TaskCollection()

    try:
        future = tracker.submit(lambda: None, task_label='test task', temp_dir=str(temp_dir))
        future.result(timeout=5)
    finally:
        tracker.shutdown(wait=True)

    assert not temp_dir.exists()


def _fake_app(tmp_path, monkeypatch):
    """An application directory like /srv/caper: manage.py, the package, templates,
    and the real temp root under it. _APP_DIR points at it, so nothing real is at risk."""
    app = tmp_path / 'srv' / 'caper'
    for d in ('caper', 'templates', 'static', 'tmp'):
        (app / d).mkdir(parents=True)
        _make_old(app / d)
    (app / 'manage.py').write_text('')
    monkeypatch.setattr(bt, '_APP_DIR', os.path.realpath(str(app)), raising=False)
    monkeypatch.setattr(bt, '_get_tasks_collection', lambda: _TaskCollection())
    return app


def test_an_empty_tmp_root_setting_means_the_default(monkeypatch):
    import importlib
    monkeypatch.setenv('CAPER_TMP_ROOT', '')
    try:
        assert importlib.reload(bt)._DEFAULT_TMP_ROOT == './tmp'
    finally:
        monkeypatch.undo()
        importlib.reload(bt)


def test_cleanup_refuses_to_sweep_the_application_directory(tmp_path, monkeypatch):
    # The 2026-12-11 incident: the root resolved to the app directory itself.
    app = _fake_app(tmp_path, monkeypatch)
    monkeypatch.chdir(app)
    for root in ('', str(app), '.', str(app.parent)):
        assert bt.cleanup_stale_temp_dirs(root, min_age_seconds=300) == 0
    for d in ('caper', 'templates', 'static', 'tmp'):
        assert (app / d).is_dir(), d


def test_cleanup_refuses_any_directory_holding_a_manage_py(tmp_path, monkeypatch):
    _fake_app(tmp_path, monkeypatch)
    other = tmp_path / 'checkout'
    (other / 'caper').mkdir(parents=True)
    _make_old(other / 'caper')
    (other / 'manage.py').write_text('')
    assert bt.cleanup_stale_temp_dirs(str(other), min_age_seconds=300) == 0
    assert (other / 'caper').is_dir()


def test_the_real_temp_root_under_the_app_is_still_swept(tmp_path, monkeypatch):
    app = _fake_app(tmp_path, monkeypatch)
    orphan = app / 'tmp' / 'old_upload'
    orphan.mkdir()
    _make_old(orphan)
    monkeypatch.chdir(app)
    assert bt.cleanup_stale_temp_dirs('./tmp', min_age_seconds=300) == 1
    assert not orphan.exists()
    assert (app / 'caper').is_dir()


def test_remove_temp_dir_refuses_when_the_root_holds_the_application(tmp_path, monkeypatch):
    app = _fake_app(tmp_path, monkeypatch)
    assert bt._remove_temp_dir(str(app / 'caper'), str(app)) is False
    assert (app / 'caper').is_dir()


def test_cleanup_refuses_a_directory_inside_the_application(tmp_path, monkeypatch):
    # The caper package or templates as a root would lose their subdirectories.
    app = _fake_app(tmp_path, monkeypatch)
    for sub in ('harmonize', 'templatetags'):
        (app / 'caper' / sub).mkdir()
        _make_old(app / 'caper' / sub)
    (app / 'templates' / 'pages').mkdir()
    _make_old(app / 'templates' / 'pages')
    for root in (app / 'caper', app / 'templates'):
        assert bt.cleanup_stale_temp_dirs(str(root), min_age_seconds=300) == 0
    assert (app / 'caper' / 'harmonize').is_dir() and (app / 'templates' / 'pages').is_dir()


def test_cleanup_refuses_a_python_package_anywhere(tmp_path, monkeypatch):
    _fake_app(tmp_path, monkeypatch)
    pkg = tmp_path / 'elsewhere' / 'pkg'
    (pkg / 'sub').mkdir(parents=True)
    _make_old(pkg / 'sub')
    (pkg / '__init__.py').write_text('')
    assert bt.cleanup_stale_temp_dirs(str(pkg), min_age_seconds=300) == 0
    assert (pkg / 'sub').is_dir()
