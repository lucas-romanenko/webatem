"""The HyperDeck modal lists the deck's play list, like ASC.

ASC's HyperDeck tab (and the ATEM) shows the deck's play list (``clips get``,
the active slot's timeline), not every file on the card. AV Server's content
change edits the play list and leaves the old file on the card, so the modal
built from ``disk list`` showed 2 clips where ASC showed 1.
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
        self.active = sid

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


def test_play_list_refused_says_so_and_lists_files():
    st = views._read_state(_FakeDeck({1: [A]}, HyperdeckError(100, 'syntax error')))
    assert st['clips'] == [] and [f['name'] for f in st['other_files']] == [A[0]]
    assert st['playlist_error']


def test_play_list_ok_has_no_error():
    assert views._read_state(_FakeDeck({1: [A]}, [A]))['playlist_error'] is None


def test_same_stem_files_are_not_merged():
    # Intro.mov and Intro.mp4 on the card, only Intro.mp4 in the play list
    deck = _FakeDeck({1: [('Intro.mov', '1'), ('Intro.mp4', '2')]}, [('Intro.mp4', '2')])
    assert [f['name'] for f in views._read_state(deck)['other_files']] == ['Intro.mov']


def test_dotted_name_without_extension_matches_its_file():
    deck = _FakeDeck({1: [('Show v1.2.mp4', '1')]}, [('Show v1.2', '1')])
    assert views._read_state(deck)['other_files'] == []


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


def _post(client, deck, **body):
    with mock.patch('atem_control.hyperdeck.views.with_deck',
                    side_effect=lambda ip, fn: fn(deck)):
        return client.post('/atem/hyperdeck/transport/',
                           json.dumps(dict(ip='192.168.1.241', **body)),
                           content_type='application/json')


@pytest.mark.django_db
def test_play_is_refused_when_the_deck_switched_cards(client):
    # the list came from SD1; the deck is on SD2 now, where id 1 is another clip
    deck = _FakeDeck({1: [A, B], 2: [B]}, [B], active=2)
    r = _post(client, deck, action='play', clip_id=1, expect_slot=1)
    assert r.status_code == 409 and r.json()['list_changed']
    assert deck.sent == []


@pytest.mark.django_db
def test_play_on_the_expected_card_plays_without_slot_select(client):
    deck = _FakeDeck({1: [A, B]}, [B], active=1)
    r = _post(client, deck, action='goto', clip_id=1, expect_slot=1)
    assert r.status_code == 200 and deck.sent == [('goto', 1)]


@pytest.mark.django_db
def test_an_old_page_sending_slot_is_told_to_reload(client):
    # its ids are per card file, not play-list positions: playing them could
    # put another clip on air, and a slot select would undo the edited list
    deck = _FakeDeck({1: [A, B]}, [B])
    r = _post(client, deck, action='play', clip_id=1, slot=1)
    assert r.status_code == 409 and 'reload' in r.json()['error']
    assert deck.sent == []


@pytest.mark.django_db
def test_switching_cards_is_its_own_action(client):
    deck = _FakeDeck({1: [A], 2: [B]}, [A], active=1)
    r = _post(client, deck, action='slot', slot=2)
    assert r.status_code == 200 and deck.sent == [('slot select', 2)]
    assert r.json()['transport']['slot id'] == '2'



@pytest.mark.django_db
def test_play_is_refused_when_the_play_list_was_renumbered(client):
    # the modal showed [1: Old]; AV Server's content change made it [1: New]
    deck = _FakeDeck({1: [A, B]}, [B], active=1)
    r = _post(client, deck, action='play', clip_id=1, expect_slot=1,
              expect_name='Old Content.mp4')
    assert r.status_code == 409 and deck.sent == []
    r = _post(client, deck, action='play', clip_id=1, expect_slot=1,
              expect_name='new content.mp4')
    assert r.status_code == 200 and deck.sent[0][0] == 'play'


@pytest.mark.django_db
def test_a_list_read_with_no_active_card_cannot_play_by_id(client):
    deck = _FakeDeck({1: [A]}, [A], active=1)
    r = _post(client, deck, action='goto', clip_id=1, expect_slot=None)
    assert r.status_code == 409 and deck.sent == []


def test_no_card_in_the_active_slot_is_not_a_refusal():
    deck = _FakeDeck({2: [A]}, HyperdeckError(105, 'no disk'), active=1)
    st = views._read_state(deck)
    assert st['playlist_error'] is None and st['clips'] == []


def test_play_list_read_during_a_card_switch_is_tagged_with_the_new_card():
    deck = _FakeDeck({1: [A], 2: [B]}, [A], active=1)
    real = deck.clips_get

    def switching():
        out = real()
        if deck.active == 1:          # the switch lands mid-read
            deck.active, deck.playlist = 2, [B]
        return out
    deck.clips_get = switching
    st = views._read_state(deck)
    assert [(c["name"], c["slot"], c["slot_name"]) for c in st["clips"]] == [("New Content.mp4", 2, "SD2")]
    assert [s["active"] for s in st["slots"]] == [False, True]


def test_one_play_list_entry_accounts_for_one_file():
    deck = _FakeDeck({1: [('Intro.mov', '1'), ('Intro.mp4', '2')]}, [('Intro', '2')])
    assert len(views._read_state(deck)['other_files']) == 1
