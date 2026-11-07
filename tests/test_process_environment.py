"""Reject missing Linux process-observation capability before collecting."""
import errno
import sys
from types import SimpleNamespace

import pytest

from section_loader import load_sections


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux pidfd capability boundary')
@pytest.mark.parametrize('reason', ['missing', errno.ENOSYS, errno.EPERM])
def test_environment_rejects_unavailable_pidfd_before_browser_start(monkeypatch, reason):
    app = load_sections('imports', 'config', 'worker')
    monkeypatch.setattr(app.importlib.metadata, 'version', lambda name: app.RUNTIME_REQUIREMENTS[name])
    monkeypatch.setattr(app, 'sys', SimpleNamespace(platform='linux', version_info=(3, 12)))
    process_os = SimpleNamespace(**vars(app.os))
    if reason == 'missing':
        if hasattr(process_os, 'pidfd_open'):
            del process_os.pidfd_open
    else:
        def denied(*args):
            raise OSError(reason, 'controlled process observation refusal')
        process_os.pidfd_open = denied
    monkeypatch.setattr(app, 'os', process_os)
    with pytest.raises(app.CrawlerError) as error:
        app.check_environment()
    assert error.value.code == 'environment_invalid'


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux pidfd signaling boundary')
@pytest.mark.parametrize('missing', [True, False])
def test_environment_rejects_missing_or_denied_pidfd_signaling(monkeypatch, missing):
    app = load_sections('imports', 'config', 'worker')
    monkeypatch.setattr(app.importlib.metadata, 'version', lambda name: app.RUNTIME_REQUIREMENTS[name])
    process_signals = SimpleNamespace(**vars(app.signal))
    if missing:
        del process_signals.pidfd_send_signal
    else:
        def denied(*args):
            raise PermissionError(errno.EPERM, 'controlled signal capability refusal')
        process_signals.pidfd_send_signal = denied
    monkeypatch.setattr(app, 'signal', process_signals)
    with pytest.raises(app.CrawlerError) as error:
        app.check_environment()
    assert error.value.code == 'environment_invalid'
