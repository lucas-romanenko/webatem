"""The subnet scan says hello again to addresses that stay silent, so one
lost packet on a lossy link doesn't hide a switcher (#76: a Mini Pro over a
lossy VPN was missed five scans in a row when each address got one hello).
It still opens no session: every handshake reply gets a goodbye and the
third leg is never sent. Real UDP on loopback, against tiny fake switchers
that answer only the handshake."""
import socket
import struct
import sys
import threading
import time

import pytest

from atem_control import discovery

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'),
                                reason='needs 127.0.0.x beyond .1 (Linux loopback)')


class _Responder:
    """Answers an ATEM hello like a switcher (SYN, opcode 0x02) after
    dropping the first ``drop`` hellos. Records every opcode it gets."""

    def __init__(self, ip, port, drop=0, delay=0.0):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((ip, port))
        self.sock.settimeout(0.05)
        self.drop = drop
        self.delay = delay
        self.replies = 0
        self.got = []
        self.stop = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop:
            try:
                data, addr = self.sock.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            if len(data) < 13:
                self.got.append('short')
                continue
            flags = struct.unpack_from('>H', data)[0] >> 11
            if not flags & 0x02:
                self.got.append('flags%02x' % flags)
                continue
            op = data[12]
            self.got.append({1: 'hello', 4: 'goodbye'}.get(op, 'op%02x' % op))
            if op == 0x01:
                if self.drop:
                    self.drop -= 1
                    continue
                sid = struct.unpack_from('>H', data, 2)[0]
                reply = (struct.pack('>HHHHHH', (0x02 << 11) | 20, sid, 0, 0, 0, 0)
                         + bytes([0x02, 0, 0, 0, 0, 0, 0, 0]))
                self.replies += 1
                if self.delay:
                    threading.Timer(self.delay, self.sock.sendto, (reply, addr)).start()
                else:
                    self.sock.sendto(reply, addr)

    def close(self):
        self.stop = True
        self.thread.join(1)
        self.sock.close()


@pytest.fixture
def switchers(monkeypatch):
    """Start responders on 127.0.0.2, .3, ... on one shared port, which the
    sweep is pointed at."""
    made = []
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(('127.0.0.2', 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setattr(discovery, '_ATEM_PORT', port)

    def start(*drops):
        for i, drop in enumerate(drops):
            try:
                made.append(_Responder('127.0.0.%d' % (2 + i), port, drop))
            except OSError as e:
                pytest.skip('loopback address not usable: %s' % e)
        return made

    yield start
    for r in made:
        r.close()


def test_a_switcher_that_misses_the_first_hello_is_found(switchers):
    (lossy,) = switchers(1)
    assert discovery.sweep_ips(['127.0.0.2'], pass_gap=0.1, settle=0.3) == ['127.0.0.2']
    time.sleep(0.1)
    assert lossy.got == ['hello', 'hello', 'goodbye', 'goodbye']


def test_a_switcher_that_misses_two_hellos_is_found_on_the_third_pass(switchers):
    (lossy,) = switchers(2)
    assert discovery.sweep_ips(['127.0.0.2'], pass_gap=0.1, settle=0.3) == ['127.0.0.2']
    time.sleep(0.1)
    assert lossy.got == ['hello', 'hello', 'hello', 'goodbye', 'goodbye']


def test_one_pass_alone_misses_it_as_before(switchers):
    """What 2.8.0 did: one hello per address, so one drop hides it."""
    switchers(1)
    assert discovery.sweep_ips(['127.0.0.2'], passes=1, settle=0.3) == []


def test_a_switcher_that_answered_gets_no_more_hellos(switchers):
    quick, lossy = switchers(0, 1)
    found = discovery.sweep_ips(['127.0.0.2', '127.0.0.3', '127.0.0.9'],
                                pass_gap=0.1, settle=0.3)
    assert found == ['127.0.0.2', '127.0.0.3']
    time.sleep(0.1)
    assert quick.got == ['hello', 'goodbye', 'goodbye']
    assert lossy.got == ['hello', 'hello', 'goodbye', 'goodbye']


def test_no_session_is_ever_opened(switchers):
    """Only hellos and goodbyes reach a switcher: never the ACK that would
    complete the handshake, never any other packet."""
    rs = switchers(0, 1, 2)
    discovery.sweep_ips(['127.0.0.2', '127.0.0.3', '127.0.0.4'], pass_gap=0.1, settle=0.3)
    time.sleep(0.1)
    for r in rs:
        assert set(r.got) <= {'hello', 'goodbye'}
        # A goodbye for its reply, then one more at the end (a lost first
        # one would leave the hello half-open).
        assert r.got[-2:] == ['goodbye', 'goodbye'] and r.got.count('goodbye') == 2


def test_a_late_reply_still_gets_its_goodbye(switchers, monkeypatch):
    """A reply that arrives after the next pass's hello went out (a slow
    link) is closed like the first: every handshake reply gets a goodbye."""
    (r,) = switchers(0)
    r.delay = 0.25
    assert discovery.sweep_ips(['127.0.0.2'], pass_gap=0.1, settle=0.3) == ['127.0.0.2']
    time.sleep(0.4)
    assert r.got.count('hello') == r.replies >= 2
    assert r.got.count('goodbye') == r.got.count('hello') + 1


def test_nobody_there_ends_within_its_bound(switchers):
    """Silence everywhere: three passes, the gaps, one quiet settle, done."""
    switchers()
    t = time.monotonic()
    assert discovery.sweep_ips(['127.0.0.%d' % i for i in range(2, 40)],
                               pass_gap=0.1, settle=0.3) == []
    assert time.monotonic() - t < 1.5


def test_the_default_scan_of_a_24_is_not_slower_than_before(switchers):
    """A /24 with nothing on it: 2.8.0 took 2 s (one pass, 2 s settle). The
    three passes fit in about the same time."""
    switchers()
    t = time.monotonic()
    assert discovery.sweep_ips(['127.0.1.%d' % i for i in range(1, 255)]) == []
    assert time.monotonic() - t < 2.6


def test_everyone_answered_stops_at_once(switchers):
    switchers(0, 0)
    t = time.monotonic()
    assert discovery.sweep_ips(['127.0.0.2', '127.0.0.3']) == ['127.0.0.2', '127.0.0.3']
    assert time.monotonic() - t < 0.5


def test_the_settle_never_runs_past_its_cap(monkeypatch, switchers):
    """The quiet window is a no-progress timeout with a hard cap."""
    switchers()
    monkeypatch.setattr(discovery, '_SETTLE_MAX', 0.5)
    t = time.monotonic()
    discovery.sweep_ips(['127.0.0.2'], passes=1, settle=5.0)
    assert time.monotonic() - t < 1.0
