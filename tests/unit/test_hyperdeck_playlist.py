"""The HyperDeck modal lists the deck's play list, like ASC.

ASC's HyperDeck tab (and the ATEM) shows the deck's play list (``clips get``,
the active slot's timeline), not every file on the card. AV Server's content
change edits the play list and leaves the old file on the card, so before
2.8.2 the modal (built from ``disk list``) showed 2 clips where ASC showed 1.
Files not in the play list now come back separately as ``other_files``.
"""
import json
from unittest import mock

import pytest
from hyperdeckwire import HyperdeckError
from hyperdeckwire.client import Clip

from atem_control.hyperdeck import views


class _FakeDeck:
    """A HyperDeck with cards (files per slot) and a play list."""

    def __init__(self, cards, playlist, active=1, slots=2):
        self.cards = cards            # {slot: [(name, duration)]}
        self.playlist = playlist      # [(name, duration)] or HyperdeckError
        self.active = active
        self.slots = slots
        self.sent = []

    def device_info(self):
        return {'model': 'HyperDeck Studio HD Mini', 'slot count': str(self.slots)}

    def transport_info(self):
        return {'status': 'play', 'slot id': str(self.active), 'clip id': '1',
                'video format': '1080p30'}

    def slot_info(self, sid):
        if sid in self.cards:
            return {'status': 'mounted', 'slot name': 'sd%d' % sid}
        return {'status': 'empty'}

    def disk_list(self, sid):
        return [Clip(clip_id=i + 1, name=n, duration=d, file_format='H.264',
                     video_format='1080p30')
                for i, (n, d) in enumerate(self.cards[sid])]

    def clips_get(self):
        if isinstance(self.playlist, Exception):
            raise self.playlist
        return [Clip(clip_id=i + 1, name=n, duration=d, start='00:00:00:00')
                for i, (n, d) in enumerate(self.playlist)]

    # transport
    def slot_select(self, sid):
        self.sent.append(('slot select', sid))

    def play(self, **kw):
        self.sent.append(('play', kw))

    def goto_clip(self, cid):
        self.sent.append(('goto', cid))


A = ('Old Content.mp4', '00:00:10:00')
B = ('New Content.mp4', '00:00:20:00')


def test_clips_are_the_play_list_not_the_files():
    # after an HD->HD content change: both files on SD1, only the new one played
    st = views._read_state(_FakeDeck({1: [A, B]}, [B]))
    assert [(c['clip_id'], c['name'], c['duration']) for c in st['clips']] == \
        [(1, 'New Content.mp4', '00:00:20:00')]
    assert st['clips'][0]['slot'] == 1 and st['clips'][0]['slot_name'] == 'SD1'
    assert [(f['name'], f['slot_name']) for f in st['other_files']] == \
        [('Old Content.mp4', 'SD1')]


def test_play_list_order_and_ids_are_the_decks():
    st = views._read_state(_FakeDeck({1: [A, B]}, [B, A]))
    assert [(c['clip_id'], c['name']) for c in st['clips']] == \
        [(1, 'New Content.mp4'), (2, 'Old Content.mp4')]
    assert st['other_files'] == []


def test_files_on_the_inactive_card_are_listed_separately():
    st = views._read_state(_FakeDeck({1: [A], 2: [B]}, [B], active=2))
    assert [c['name'] for c in st['clips']] == ['New Content.mp4']
    assert st['clips'][0]['slot_name'] == 'SD2'
    assert [(f['name'], f['slot']) for f in st['other_files']] == \
        [('Old Content.mp4', 1)]
    assert [s['active'] for s in st['slots']] == [False, True]


def test_play_list_name_without_extension_still_matches_its_file():
    st = views._read_state(_FakeDeck({1: [A, B]}, [('New Content', B[1])]))
    assert [f['name'] for f in st['other_files']] == ['Old Content.mp4']


def test_empty_play_list_keeps_the_files_visible():
    st = views._read_state(_FakeDeck({1: [A, B]}, []))
    assert st['clips'] == []
    assert len(st['other_files']) == 2


def test_play_list_refused_lists_files_only():
    st = views._read_state(_FakeDeck({1: [A]}, HyperdeckError(100, 'syntax error')))
    assert st['clips'] == [] and [f['name'] for f in st['other_files']] == [A[0]]


@pytest.mark.django_db
def test_state_endpoint_returns_play_list_and_other_files(client):
    deck = _FakeDeck({1: [A, B]}, [B])
    with mock.patch('atem_control.hyperdeck.views.with_deck',
                    side_effect=lambda ip, fn: fn(deck)):
        r = client.get('/atem/hyperdeck/state/', {'ip': '192.168.1.241'})
    body = r.json()
    assert r.status_code == 200
    assert [c['name'] for c in body['clips']] == ['New Content.mp4']
    assert [f['name'] for f in body['other_files']] == ['Old Content.mp4']


@pytest.mark.django_db
def test_cueing_a_play_list_clip_does_not_select_a_slot(client):
    # the modal sends only the play-list id: a slot select would rebuild the
    # play list from the card and undo AV Server's edit
    deck = _FakeDeck({1: [A, B]}, [B])
    with mock.patch('atem_control.hyperdeck.views.with_deck',
                    side_effect=lambda ip, fn: fn(deck)):
        r = client.post('/atem/hyperdeck/transport/',
                        json.dumps({'ip': '192.168.1.241', 'action': 'goto', 'clip_id': 1}),
                        content_type='application/json')
        r2 = client.post('/atem/hyperdeck/transport/',
                         json.dumps({'ip': '192.168.1.241', 'action': 'play', 'clip_id': 1,
                                     'loop': False, 'single_clip': False}),
                         content_type='application/json')
    assert r.status_code == 200 and r2.status_code == 200
    assert deck.sent == [('goto', 1),
                         ('play', {'loop': False, 'single_clip': False, 'clip_id': 1})]
