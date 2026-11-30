"""The steps of an upload as they happen, for a host that writes its job log
live: when each image starts, each step of its off-air wait (with the real
watch window), the tally fallback, the macros starting, the session closing,
and whether the switcher confirmed the new still. Reporting only: the cycle,
the transfer and the connection do exactly what they did before.
"""
import hashlib
import types

import pytest

import atem_control.uploader as U
from atem_control import tally

from tests.unit.test_tally_cycle import (
    MP0_FILL, SLOT, _Clock, _FakeProto, _live_during, _ns, _plain, _Session,
)
from tests.unit.test_upload_results import SWITCHER, _Done, _Protocol, _upload, no_prep  # noqa: F401


def _steps(monkeypatch, windows, observation=0.2, **kw):
    clock = _Clock()
    monkeypatch.setattr(tally, 'time', types.SimpleNamespace(time=clock.time, sleep=clock.sleep))
    steps = []
    report = tally.CycleReport(on_step=lambda step, at, seconds: steps.append((step, at, seconds)))
    ok = tally.wait_for_safe_cycle(_FakeProto(), _live_during(clock, windows),
                                   observation=observation, report=report, **kw)
    return ok, steps


# --- the cycle's steps -------------------------------------------------------

def test_off_air_from_the_start_is_watched_then_safe(monkeypatch):
    ok, steps = _steps(monkeypatch, [])
    assert ok and [s for s, _, _ in steps] == ['watching', 'safe']
    assert steps[0][2] == 0.2, 'the window really watched, not a fixed 40'
    assert steps[1][1] - steps[0][1] == pytest.approx(0.2, abs=0.06)


def test_on_air_at_the_start_waits_then_watches(monkeypatch):
    ok, steps = _steps(monkeypatch, [(0.0, 0.1)])
    assert ok and [s for s, _, _ in steps] == ['live', 'watching', 'safe']
    assert steps[0][1] == 0.0 and steps[1][1] == pytest.approx(0.1, abs=0.06)


def test_a_rotation_while_watched(monkeypatch):
    ok, steps = _steps(monkeypatch, [(0.1, 0.25)])
    assert ok and [s for s, _, _ in steps] == ['watching', 'rotation', 'safe']


def test_a_slot_that_stays_on_air_ends_without_safe(monkeypatch):
    ok, steps = _steps(monkeypatch, [(0, 999)], timeout=5)
    assert not ok and [s for s, _, _ in steps] == ['live']


def test_the_default_window_is_the_real_one(monkeypatch):
    _, steps = _steps(monkeypatch, [], observation=tally.TALLY_OBSERVATION_SECONDS)
    assert steps[0] == ('watching', 0.0, tally.TALLY_OBSERVATION_SECONDS)


def test_a_gap_is_two_steps_and_the_cycle_starts_again(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(tally, 'time', types.SimpleNamespace(time=clock.time, sleep=clock.sleep))
    session = _Session(clock, on_air=[], gaps=[(10, 15)])
    steps = []
    report = tally.CycleReport(on_step=lambda *s: steps.append(s))
    assert tally.wait_for_safe_cycle(session, _plain(session), report=report)
    kinds = [s for s, _, _ in steps]
    assert kinds == ['watching', 'gone', 'back', 'watching', 'safe']
    gone, back = steps[1], steps[2]
    assert gone[1] == pytest.approx(10, abs=0.1)
    assert back[2] == pytest.approx(back[1] - gone[1]), 'how long it was gone'


def test_a_step_listener_that_raises_changes_nothing(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(tally, 'time', types.SimpleNamespace(time=clock.time, sleep=clock.sleep))

    def broken(*a):
        raise RuntimeError('host gone')
    plain = tally.CycleReport()
    noisy = tally.CycleReport(on_step=broken)
    windows = [(0.1, 0.25)]
    a = tally.wait_for_safe_cycle(_FakeProto(), _live_during(clock, windows),
                                  observation=0.2, report=plain)
    t_a = clock.time()
    clock.t = 0.0
    b = tally.wait_for_safe_cycle(_FakeProto(), _live_during(clock, windows),
                                  observation=0.2, report=noisy)
    assert (a, plain.ended, plain.seen_live) == (b, noisy.ended, noisy.seen_live)
    assert clock.time() == pytest.approx(t_a)


# --- the tally fallback ------------------------------------------------------

class _NoTally(_Session):
    """A session whose state carries no program tally."""
    state = {'video-mode': _ns(name='1080p50'),
             'mediaplayer-selected': {0: _ns(source_type=1, slot=SLOT)}}

    @property
    def mixerstate(self):
        return self.state


def _no_tally_session(clock):
    return _NoTally(clock, on_air=[], gaps=[])


def test_no_tally_from_the_switcher_is_a_step(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(tally, 'time', types.SimpleNamespace(time=clock.time, sleep=clock.sleep))
    monkeypatch.setattr(U, '_source_on_air', lambda ms, ids: False)
    session = _no_tally_session(clock)
    steps = []
    report = tally.CycleReport(on_step=lambda *s: steps.append(s[0]))
    assert U._wait_for_safe_upload_window(session, SLOT, U._Canceller(None), lambda m: None,
                                          observation=0.2, report=report)
    assert steps == ['fallback', 'watching', 'safe']


def test_with_tally_there_is_no_fallback_step(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(tally, 'time', types.SimpleNamespace(time=clock.time, sleep=clock.sleep))
    session = _Session(clock, on_air=[], gaps=[])
    assert MP0_FILL                        # the session carries a program tally
    steps = []
    report = tally.CycleReport(on_step=lambda *s: steps.append(s[0]))
    U._wait_for_safe_upload_window(session, SLOT, U._Canceller(None), lambda m: None,
                                   observation=0.2, report=report)
    assert steps == ['watching', 'safe']


# --- confirmed ---------------------------------------------------------------

def test_a_still_the_switcher_confirmed(no_prep):
    r = _upload(_Done(every=0.001, budgets=1))
    assert r.success and r.confirmed is True


def test_a_slot_that_held_the_still_already_is_not_called_confirmed(no_prep):
    p = _Done(every=0.001, budgets=1)
    p.mixerstate['mediaplayer-file-info'][0] = types.SimpleNamespace(
        hash=hashlib.md5(b'x' * 16).digest())
    r = _upload(p)
    assert r.success and r.confirmed is False


def test_a_failure_is_never_confirmed(no_prep):
    from tests.unit.test_slow_link_upload import _SlowLink
    r = _upload(_SlowLink(every=0.01, budgets=2))
    assert not r.success and r.confirmed is False


# --- the events of a whole run -----------------------------------------------

@pytest.fixture
def connects(monkeypatch):
    monkeypatch.setattr(U, 'AtemProtocol', _Protocol)
    monkeypatch.setattr(U, 'wait_ready', lambda p, **kw: None)
    monkeypatch.setattr(U, 'close_protocol', lambda p: None)
    monkeypatch.setattr('atem_control.sightings.record_video_mode', lambda *a: None)


def _one(steps_by_slot, fail=()):
    def one(protocol, slot, path, w, h, canceller, log, skip, progress=None, on_step=None):
        for step, seconds in steps_by_slot.get(slot, []):
            if on_step:
                on_step(step, 100.0 + slot, seconds)
        return U.ItemResult(slot=slot, image_path=path, success=slot not in fail,
                            reason='image' if slot in fail else None)
    return one


def test_a_run_tells_every_step_in_order(monkeypatch, connects):
    monkeypatch.setattr(U, '_upload_one', _one({0: [('live', 0), ('watching', 40.0), ('safe', 0)],
                                                1: [('fallback', 0), ('watching', 40.0),
                                                    ('safe', 0)]}))
    monkeypatch.setattr(U, 'apply_macro_xml', lambda p, x, log: None)
    events = []
    U.execute_upload([(SWITCHER, 0, '/a.png'), (SWITCHER, 1, '/b.png')], skip_tally=False,
                     macro_xml_path='/m.xml', on_event=events.append)
    assert [(e.kind, e.slot, e.reason) for e in events] == [
        ('connected', None, ''),
        ('item-start', 0, ''), ('tally', 0, 'live'), ('tally', 0, 'watching'),
        ('tally', 0, 'safe'), ('item', 0, ''),
        ('item-start', 1, ''), ('tally', 1, 'fallback'), ('tally', 1, 'watching'),
        ('tally', 1, 'safe'), ('item', 1, ''),
        ('macro-start', None, ''), ('macro', None, ''),
        ('disconnected', None, ''),
    ]
    watching = [e for e in events if e.reason == 'watching']
    assert all(e.seconds == 40.0 and e.at == 100.0 + e.slot for e in watching)
    assert events[1].path == '/a.png' and events[-3].path == '/m.xml'
    assert events[-1].seconds >= 0


def test_a_failed_image_skips_the_macro_without_a_macro_start(monkeypatch, connects):
    monkeypatch.setattr(U, '_upload_one', _one({}, fail={1}))
    events = []
    U.execute_upload([(SWITCHER, 0, '/a.png'), (SWITCHER, 1, '/b.png')], skip_tally=True,
                     macro_xml_path='/m.xml', on_event=events.append)
    kinds = [e.kind for e in events]
    assert 'macro-start' not in kinds
    assert kinds[-2:] == ['macro-skipped', 'disconnected']


def test_disconnected_is_told_even_when_the_run_raises(monkeypatch, connects):
    def boom(*a, **kw):
        raise RuntimeError('bug')
    monkeypatch.setattr(U, '_upload_one', boom)
    events = []
    with pytest.raises(RuntimeError):
        U.execute_upload([(SWITCHER, 0, '/a.png')], skip_tally=True, on_event=events.append)
    assert events[-1].kind == 'disconnected'


def test_without_a_listener_nothing_is_passed_down(monkeypatch, connects):
    # a stand-in written for 2.7.0 (no on_step) still works without on_event
    def one(protocol, slot, path, w, h, canceller, log, skip, progress=None):
        return U.ItemResult(slot=slot, image_path=path, success=True)
    monkeypatch.setattr(U, '_upload_one', one)
    out = U.execute_upload([(SWITCHER, 0, '/a.png')], skip_tally=True)
    assert out[0].success
