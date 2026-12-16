"""HTTP endpoints for HyperDeck transport control (clip browser + play/pause/
stop/loop + live status), called by the control-page HyperDeck modal.

Decks are addressed by IP (the deck's own 9993 address, as configured in the
HyperDecks settings panel / ATEM binding). No authentication — like the rest
of the app this is an open LAN tool by design, with the same trust model as
the ATEM control page.
"""
import json
import logging

from django.http import HttpResponseBadRequest, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from atem_control.hyperdeck.connection import with_deck
from atem_control.hooks import access_required
from atem_control.netutil import is_valid_ip
from hyperdeckwire import HyperdeckError

logger = logging.getLogger(__name__)


class _BadAction(Exception):
    pass


class _CardChanged(Exception):
    pass


def _deck_name(ip):
    # No name database in this build — the modal shows the deck's IP.
    return None


def _slot_label(sid, nslots, si):
    """Friendly bay label. The deck only names a slot once media is mounted
    (``sd1`` / ``ssd1`` / ``usb``), so empty bays get a default matching the
    hardware layout of the Studio line: SD1..SDn with the last bay as EXT
    (the USB-C "EXT DISK" port) on 3+-slot decks."""
    raw = si.get('slot name') or si.get('device') or ''
    if raw:
        return raw.upper()
    if nslots >= 3 and sid == nslots:
        return 'EXT'
    return 'SD%d' % sid


def _in_play_list(file_name, listed):
    """Is this card file in the play list? ``listed`` holds the play list's
    names, lowercased. Full name first; the file's extension is dropped only
    to match a play-list name given without one (decks differ on whether
    ``clips get`` repeats the extension)."""
    n = (file_name or '').strip().lower()
    if n in listed:
        return True
    stem, dot, _ext = n.rpartition('.')
    return bool(dot and stem) and stem in listed


def _read_state(hd):
    """Full deck snapshot: model, slots (with connected status), the deck's
    play list, the card files that aren't in it, and transport. Used on open /
    refresh; the ~1 Hz poll uses the lighter ``_read_status``.

    ``clips`` is the play list (``clips get``, the timeline of the active
    slot): what the ATEM sees and what ASC's HyperDeck tab lists, same order
    and ids, the ids ``play`` / ``goto`` take. A file can be on a card without
    being in it (AV Server's content change edits the play list and leaves
    the old file on the card), so those are ``other_files``, per slot."""
    info = hd.device_info()
    try:
        nslots = int(info.get('slot count') or 0)
    except (TypeError, ValueError):
        nslots = 0
    transport = hd.transport_info()
    try:
        active = int(transport.get('slot id'))
    except (TypeError, ValueError):
        active = None
    slots, files = [], []
    for sid in range(1, nslots + 1):
        try:
            si = hd.slot_info(sid)
        except HyperdeckError:
            continue
        status = (si.get('status') or 'unknown').lower()
        name = _slot_label(sid, nslots, si)
        slots.append({
            'id': sid, 'name': name, 'status': status,
            'connected': status == 'mounted',
            'active': sid == active,
            'volume': si.get('volume name') or '',
        })
        if status == 'mounted':
            try:
                for c in hd.disk_list(sid):
                    files.append({'name': c.name, 'duration': c.duration,
                                  'slot': sid, 'slot_name': name})
            except HyperdeckError:
                pass
    active_name = next((s['name'] for s in slots if s['id'] == active), '')
    playlist_error = None
    try:
        playlist = hd.clips_get()
    except HyperdeckError as e:
        # an empty timeline is already [] (bmdwire maps 107); this is a real
        # refusal, so say it rather than show an empty play list
        playlist, playlist_error = [], str(e) or 'the deck refused clips get'
    clips = [{'clip_id': c.clip_id, 'name': c.name, 'duration': c.duration,
              'slot': active, 'slot_name': active_name} for c in playlist]
    listed = {(c['name'] or '').strip().lower() for c in clips}
    other_files = [f for f in files
                   if f['slot'] != active or not _in_play_list(f['name'], listed)]
    return {
        'model': info.get('model') or '',
        'video_format': transport.get('video format') or '',
        'slots': slots,
        'clips': clips,
        'other_files': other_files,
        'playlist_error': playlist_error,
        'transport': transport,
    }


def _read_status(hd):
    """Just live transport status — the fast-changing part the modal polls."""
    return {'transport': hd.transport_info()}


@require_GET
@access_required
def hyperdeck_state(request):
    """Full snapshot (slots + play list + other card files + transport +
    name). Fetched on
    modal open / deck switch / manual refresh."""
    ip = (request.GET.get('ip') or '').strip()
    if not is_valid_ip(ip):
        return HttpResponseBadRequest('valid ip required')
    try:
        state = with_deck(ip, _read_state)
        state['name'] = _deck_name(ip)
        return JsonResponse(state)
    except (OSError, HyperdeckError) as e:
        return JsonResponse({'error': str(e), 'name': _deck_name(ip)}, status=502)


@require_GET
@access_required
def hyperdeck_status(request):
    """Live transport status only — polled ~1 Hz while the modal is open."""
    ip = (request.GET.get('ip') or '').strip()
    if not is_valid_ip(ip):
        return HttpResponseBadRequest('valid ip required')
    try:
        return JsonResponse(with_deck(ip, _read_status))
    except (OSError, HyperdeckError) as e:
        return JsonResponse({'error': str(e)}, status=502)


@require_POST
@access_required
def hyperdeck_transport(request):
    """Run one transport action on a deck and return the fresh status.

    Body: ``{ip, action, clip_id?, expect_slot?, slot?, loop?, single_clip?}``;
    ``action`` ∈ play / pause / stop / goto / slot (make ``slot`` the active
    card, which rebuilds the play list from it).
    """
    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return HttpResponseBadRequest('invalid json')
    ip = (body.get('ip') or '').strip()
    action = body.get('action')
    if not is_valid_ip(ip) or not action:
        return HttpResponseBadRequest('valid ip and action required')

    def run(hd):
        # Play-list ids belong to the active card. ``expect_slot`` is the card
        # the modal's list came from: if the deck has switched cards since,
        # refuse rather than play whatever has that id on the new card. Never
        # select a slot here: that rebuilds the play list from the card and
        # undoes an edited one (AV Server's content change). Switching cards
        # is its own action, ``slot``.
        if action == 'slot':
            hd.slot_select(int(body['slot']))
            return hd.transport_info()
        expect = body.get('expect_slot')
        if expect is not None and action in ('play', 'goto'):
            now = hd.transport_info().get('slot id')
            if str(now) != str(expect):
                raise _CardChanged(now)
        if action == 'play':
            hd.play(loop=bool(body.get('loop')),
                    single_clip=bool(body.get('single_clip')),
                    clip_id=body.get('clip_id'))
        elif action == 'pause':
            hd.pause()
        elif action == 'stop':
            hd.stop()
        elif action == 'goto':
            hd.goto_clip(int(body['clip_id']))
        else:
            raise _BadAction(action)
        return hd.transport_info()

    try:
        transport = with_deck(ip, run)
    except _BadAction as e:
        return HttpResponseBadRequest(f'unknown action: {e}')
    except _CardChanged:
        return JsonResponse({'error': "The deck switched cards, so its play "
                             "list changed. The list is refreshed: try again.",
                             'card_changed': True}, status=409)
    except (KeyError, ValueError, TypeError):
        return HttpResponseBadRequest('bad clip_id or slot')
    except (OSError, HyperdeckError) as e:
        return JsonResponse({'error': str(e)}, status=502)

    # Activity log: a deck transport is an ATEM-Control-page action (the
    # modal lives there, matching ASC's HyperDeck palette) on a HyperDeck
    # device — the two-axis model's canonical cross-case.
    _log_transport(request, ip, action, body)

    return JsonResponse({'transport': transport})


_TRANSPORT_VERB = {'play': 'Played', 'pause': 'Paused', 'stop': 'Stopped',
                   'goto': 'Cued', 'slot': 'Switched card on'}


def _log_transport(request, ip, action, body):
    try:
        from atem_control.activity import ActivityLog, actor, record_activity
        name = _deck_name(ip) or ''
        label = name or ip
        verb = _TRANSPORT_VERB.get(action, action)
        clip = body.get('clip_id')
        extras = []
        slot = body.get('slot') if action == 'slot' else body.get('expect_slot')
        if clip is not None:
            extras.append(f"clip {clip}")
        if action == 'slot' and slot is not None:
            extras.append(f"slot {slot}")
        if action == 'play' and body.get('loop'):
            extras.append("loop")
        detail = (' (' + ', '.join(extras) + ')') if extras else ''
        record_activity(
            feature=ActivityLog.FEATURE_ATEM_CONTROL,
            device=ActivityLog.DEVICE_HYPERDECK,
            action=f'hyperdeck_{action}',
            user=actor(getattr(request, 'user', None)),
            target=ip, target_name=name,
            summary=f"{verb} HyperDeck {label}{detail}",
            clip_id=clip, loop=bool(body.get('loop')),
            slot=slot)
    except Exception:
        logger.exception("hyperdeck transport activity log failed")
