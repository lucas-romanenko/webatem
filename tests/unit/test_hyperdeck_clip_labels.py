"""The host can label clips in the HyperDeck panel's play list
(``hooks.hyperdeck_clip_labels``): AV Server tags a content change's clip
"Promo · reverts <when>" and the clip its auto-revert goes back to
"Revert · back <when>". Standalone WebATEM labels nothing."""
from unittest import mock

import pytest

from atem_control import hooks
from atem_control.hooks import Hooks
from tests.unit.test_hyperdeck_playlist import A, B, _FakeDeck

DECK = '192.168.1.241'


class LabelHooks(Hooks):
    calls = []

    def hyperdeck_clip_labels(self, ip, names):
        LabelHooks.calls.append((ip, list(names)))
        return {'NEW CONTENT.mp4': [{'text': 'Promo', 'detail': 'reverts Dec 18, 14:00'}],
                'not on the deck.mp4': [{'text': 'Revert'}]}


class BrokenHooks(Hooks):
    def hyperdeck_clip_labels(self, ip, names):
        raise RuntimeError('database down')


@pytest.fixture
def use_hooks(settings):
    def use(path):
        settings.WEBATEM_HOOKS = path
        hooks.reset()
    yield use
    hooks.reset()


def _state(client, deck):
    with mock.patch('atem_control.hyperdeck.views.with_deck',
                    side_effect=lambda ip, fn: fn(deck)):
        return client.get('/atem/hyperdeck/state/', {'ip': DECK})


def test_default_hooks_label_nothing():
    assert Hooks().hyperdeck_clip_labels(DECK, ['a.mp4']) == {}


@pytest.mark.django_db
def test_without_a_host_clips_have_no_labels(client, use_hooks):
    use_hooks(None)
    r = _state(client, _FakeDeck({1: [A, B]}, [B, A]))
    assert r.status_code == 200
    assert [c['labels'] for c in r.json()['clips']] == [[], []]


@pytest.mark.django_db
def test_host_labels_go_on_their_clips_by_name(client, use_hooks):
    use_hooks('tests.unit.test_hyperdeck_clip_labels.LabelHooks')
    calls = type(hooks.get()).calls     # the class as settings imported it
    calls.clear()
    r = _state(client, _FakeDeck({1: [A, B]}, [B, A]))
    clips = {c['name']: c['labels'] for c in r.json()['clips']}
    assert clips == {'New Content.mp4': [{'text': 'Promo', 'detail': 'reverts Dec 18, 14:00'}],
                     'Old Content.mp4': []}
    assert calls == [(DECK, ['New Content.mp4', 'Old Content.mp4'])]


@pytest.mark.django_db
def test_a_failing_host_costs_the_labels_not_the_play_list(client, use_hooks):
    use_hooks('tests.unit.test_hyperdeck_clip_labels.BrokenHooks')
    r = _state(client, _FakeDeck({1: [A, B]}, [B, A]))
    assert r.status_code == 200
    assert [(c['name'], c['labels']) for c in r.json()['clips']] == \
        [('New Content.mp4', []), ('Old Content.mp4', [])]


@pytest.mark.django_db
def test_an_empty_play_list_does_not_ask_the_host(client, use_hooks):
    use_hooks('tests.unit.test_hyperdeck_clip_labels.LabelHooks')
    calls = type(hooks.get()).calls
    calls.clear()
    r = _state(client, _FakeDeck({1: [A]}, []))
    assert r.json()['clips'] == [] and calls == []


class OddShapeHooks(Hooks):
    def hyperdeck_clip_labels(self, ip, names):
        return {'New Content.mp4': {'text': 'Promo'}, 'Old Content.mp4': 1}


@pytest.mark.django_db
def test_odd_shapes_from_the_host_never_cost_the_play_list(client, use_hooks):
    use_hooks('tests.unit.test_hyperdeck_clip_labels.OddShapeHooks')
    r = _state(client, _FakeDeck({1: [A, B]}, [B, A]))
    assert r.status_code == 200
    assert {c['name']: c['labels'] for c in r.json()['clips']} == {
        'New Content.mp4': [{'text': 'Promo', 'detail': ''}], 'Old Content.mp4': []}
