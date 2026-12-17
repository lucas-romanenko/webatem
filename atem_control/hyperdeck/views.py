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


class _ListChanged(Exception):
    pass


class _OldPage(Exception):
    pass


def _slot_num(v):
    """A slot id as an int, or None ('none', empty, missing)."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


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


def _read_play_list(hd, active):
    """``clips get``, read so it belongs to ``active``: if the deck switched
    cards meanwhile (the list would be tagged with the wrong card), read
    again. Returns ``(clips, active slot, error)``; an empty timeline is
    already ``[]`` (bmdwire maps 107), so an error is a real refusal and is shown."""
    for _ in range(3):
        try:
            playlist = hd.clips_get()
        except HyperdeckError as e:
            return [], active, str(e) or 'the deck refused clips get'
        now = _slot_num(hd.transport_info().get('slot id'))
        if now == active:
            return playlist, active, None
        active = now
    return [], active, 'the deck kept switching cards; refresh to try again'


def _read_state(hd):
    """Full deck snapshot: model, slots (with connected status), the deck's
    play list and transport. Used on open / refresh; the ~1 Hz poll uses the
    lighter ``_read_status``.

    ``clips`` is the play list (``clips get``, the timeline of the active
    slot): what the ATEM sees and what ASC's HyperDeck tab lists, same order
    and ids, the ids ``play`` / ``goto`` take. Files on a card that aren't in
    it (AV Server's content change leaves the old file) are not shown: the
    modal shows what the ATEM shows. (atemwire doesn't parse the ATEM's own
    HyperDeck messages yet, so the play list is read from the deck.)"""
    info = hd.device_info()
    try:
        nslots = int(info.get('slot count') or 0)
    except (TypeError, ValueError):
        nslots = 0
    transport = hd.transport_info()
    active = _slot_num(transport.get('slot id'))
    slots = []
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
    playlist, active, playlist_error = _read_play_list(hd, active)
    for s in slots:
        s['active'] = s['id'] == active
    active_name = next((s['name'] for s in slots if s['id'] == active), '')
    if playlist_error and not any(s['active'] and s['connected'] for s in slots):
        # no card in the active slot: nothing to list, nothing refused
        playlist, playlist_error = [], None
    clips = [{'clip_id': c.clip_id, 'name': c.name, 'duration': c.duration,
              'slot': active, 'slot_name': active_name} for c in playlist]
    return {
        'model': info.get('model') or '',
        'video_format': transport.get('video format') or '',
        'slots': slots,
        'clips': clips,
        'playlist_error': playlist_error,
        'transport': transport,
    }


def _clip_labels(ip, clips):
    """Set each clip's ``labels`` from the host (``hooks.hyperdeck_clip_labels``):
    a list of ``{text, detail, link, url, note}``, empty when the host has none. A host that
    fails costs the labels, never the play list."""
    from atem_control import hooks
    for c in clips:
        c['labels'] = []
    if not clips:
        return
    try:
        got = hooks.get().hyperdeck_clip_labels(ip, [c['name'] for c in clips]) or {}
        by_name = {str(k).strip().lower(): v for k, v in got.items()}
    except Exception:  # noqa: BLE001
        logger.exception('hyperdeck_clip_labels failed for %s', ip)
        return
    for c in clips:
        labels = by_name.get((c['name'] or '').strip().lower()) or []
        if isinstance(labels, dict):
            labels = [labels]
        if not isinstance(labels, (list, tuple)):
            logger.warning('hyperdeck_clip_labels: %r is not a list of labels', labels)
            continue
        c['labels'] = [_label(lb) for lb in labels if isinstance(lb, dict) and lb.get('text')]


def _safe_url(url):
    """A label's link target: a path on this site or an http(s) address,
    anything else ('javascript:', '//host', '/\\host') is dropped. Browsers
    read a backslash as a slash and skip tabs and newlines, so a URL with
    either is dropped too."""
    url = str(url or '').strip()
    if '\\' in url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return ''
    if url.startswith('/') and not url.startswith('//'):
        return url
    if url.lower().startswith(('http://', 'https://')):
        return url
    return ''


def _label(lb):
    """One clip label for the panel: the chip (``text``, ``detail``) and an
    optional muted line under it, ``link`` (shown as a link to ``url``)
    then ``note``."""
    return {'text': str(lb.get('text') or ''), 'detail': str(lb.get('detail') or ''),
            'link': str(lb.get('link') or ''), 'url': _safe_url(lb.get('url')),
            'note': str(lb.get('note') or '')}


def _read_status(hd):
    """Just live transport status — the fast-changing part the modal polls."""
    return {'transport': hd.transport_info()}


@require_GET
@access_required
def hyperdeck_state(request):
    """Full snapshot (slots + play list + transport +
    name). Fetched on
    modal open / deck switch / manual refresh."""
    ip = (request.GET.get('ip') or '').strip()
    if not is_valid_ip(ip):
        return HttpResponseBadRequest('valid ip required')
    try:
        state = with_deck(ip, _read_state)
        state['name'] = _deck_name(ip)
    except (OSError, HyperdeckError) as e:
        return JsonResponse({'error': str(e), 'name': _deck_name(ip)}, status=502)
    _clip_labels(ip, state['clips'])        # off the deck's lock
    return JsonResponse(state)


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


def _check_play_list(hd, body):
    """Play-list ids are positions in the play list the modal showed. If the
    deck switched cards (``expect_slot``) or the list changed under the same
    id (``expect_name``: AV Server's content change renumbers it), refuse
    rather than play another clip on air."""
    if _slot_num(hd.transport_info().get('slot id')) != _slot_num(body.get('expect_slot')):
        raise _ListChanged()
    want = (body.get('expect_name') or '').strip().lower()
    if not want:
        return
    cid = int(body['clip_id'])
    try:
        names = {c.clip_id: (c.name or '').strip().lower() for c in hd.clips_get()}
    except HyperdeckError:
        raise _ListChanged()
    if names.get(cid) != want:
        raise _ListChanged()


@require_POST
@access_required
def hyperdeck_transport(request):
    """Run one transport action on a deck and return the fresh status.

    Body: ``{ip, action, clip_id?, expect_slot?, expect_name?, slot?, loop?,
    single_clip?}``;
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
        # Never select a slot for play/goto: that rebuilds the play list from
        # the card and undoes an edited one (AV Server's content change).
        # Switching cards is its own action, ``slot``.
        if action == 'slot':
            hd.slot_select(int(body['slot']))
            return hd.transport_info()
        if action in ('play', 'goto'):
            if 'expect_slot' in body:
                _check_play_list(hd, body)
            elif body.get('slot') is not None:
                # a page from before the play-list change: its ids are per
                # card file, not play-list positions
                raise _OldPage()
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
    except _ListChanged:
        return JsonResponse({'error': "The deck's play list changed. The list "
                             "is refreshed: try again.",
                             'list_changed': True}, status=409)
    except _OldPage:
        return JsonResponse({'error': 'This page is out of date: reload it '
                             'to play clips.'}, status=409)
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
