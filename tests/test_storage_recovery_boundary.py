"""A transport failure cannot resume while progress and file logs are unwritable."""
import errno
import logging
from pathlib import Path

from test_runner import app_module, config, successful_worker


def test_response_timeout_then_progress_and_log_eperm_stops_without_losing_checkpoint(
        tmp_path, monkeypatch, capsys):
    app = app_module()
    cfg = dict(config(app, tmp_path), auto_recovery_rounds=2, auto_recovery_cooldown=0)
    denied = False
    attempts = []
    original_open = Path.open

    class DeniedFlush:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def flush(self):
            raise PermissionError(errno.EPERM, 'controlled filesystem refusal')

    def open_file(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        if denied and path.name.startswith('.progress.json.') and path.suffix == '.tmp':
            return DeniedFlush(handle)
        return handle

    class LogStream:
        def write(self, text):
            pass

        def flush(self):
            if denied:
                raise PermissionError(errno.EPERM, 'controlled log refusal')

    def timeout():
        nonlocal denied
        attempts.append('collect')
        denied = True
        raise app.CrawlerError('response_timeout', 'controlled response timeout')

    runner = app.Runner(cfg, worker_factory=successful_worker(app, [], on_collect=timeout))
    handler = logging.StreamHandler(LogStream())
    runner.logger.addHandler(handler)
    monkeypatch.setattr(Path, 'open', open_file)
    monkeypatch.setattr(app, 'command_line', lambda argv: runner.run(run_id='fixed'))
    try:
        assert app.main([]) == 4
    finally:
        runner.logger.removeHandler(handler)
        denied = False
        handler.close()
    stderr = capsys.readouterr().err
    assert 'storage_error' in stderr
    assert 'controlled filesystem refusal' in stderr and 'controlled log refusal' in stderr
    assert attempts == ['collect']
    progress = app.read_json(tmp_path / '.runs/fixed/progress.json')
    assert progress['cursor'] == 0
    assert progress['current']['attempt_count'] == 1
    assert progress['current']['reserved'] > 0
    assert not list(tmp_path.rglob('*.csv'))
    plan = (tmp_path / '.runs/fixed/run.json').read_bytes()

    # Once storage is writable, resume the saved reservation rather than
    # resetting the task or publishing the unsuccessful attempt.
    recovered = app.Runner(cfg, worker_factory=successful_worker(app, []))
    assert recovered.run(resume='fixed') == 0
    assert (tmp_path / '.runs/fixed/run.json').read_bytes() == plan
    receipt = next(app.read_json(p) for p in tmp_path.rglob('*.meta.json')
                   if app.read_json(p)['task_index'] == 0)
    assert receipt['status'] == 'succeeded'
    assert len(list(tmp_path.rglob('*.csv'))) == 2
