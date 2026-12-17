"""The seam between the ATEM control app and whatever hosts it.

Standalone WebATEM needs no permissions, no audit table, no inventory: the
switchers are whatever discovery found, the connection log is the app's own
small table, a drag-drop upload runs in this process. A larger platform
hosting this app has all of those — roles, an audit log, an equipment
database with names and sightings, an upload queue — and supplies them by
subclassing ``Hooks`` and pointing ``settings.WEBATEM_HOOKS`` at the class.

Every method has a working default, so a host overrides only what it has.
Nothing in this app reaches past this class for those concerns: views call
``hooks.get()``, the consumer gates on ``can_use``, the audit facade
(``atem_control.activity``) and the sightings facade
(``atem_control.sightings``) forward here.

    # settings.py of the host
    WEBATEM_HOOKS = 'myplatform.webatem_hooks.PlatformHooks'
"""
import logging
from functools import wraps

from django.conf import settings
from django.utils.module_loading import import_string

_log = logging.getLogger('atem_control.activity')
_instance = None


def get():
    """The configured Hooks instance (one per process)."""
    global _instance
    if _instance is None:
        path = getattr(settings, 'WEBATEM_HOOKS', None) or 'atem_control.hooks.Hooks'
        _instance = import_string(path)()
    return _instance


def reset():
    """Forget the instance (tests that switch WEBATEM_HOOKS)."""
    global _instance
    _instance = None


def access_required(view):
    """View decorator: ``check_access`` may answer instead of the view."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        denied = get().check_access(request)
        if denied is not None:
            return denied
        return view(request, *args, **kwargs)
    return wrapped


class Hooks:
    """Override what the host has; the defaults are standalone WebATEM."""

    # ---- access -----------------------------------------------------------
    def check_access(self, request):
        """Return an HttpResponse to refuse a page or API call (a redirect to
        a login page, a 403), or None to let it through."""
        return None

    def can_use(self, user) -> bool:
        """May this user drive a switcher over the WebSocket? ``user`` is
        ``scope['user']`` when the host's ASGI stack authenticates, else None."""
        return True

    # ---- audit ------------------------------------------------------------
    def record_activity(self, *, feature='', device='', action='', user=None,
                        target='', target_name='', summary='', **extra):
        """One operator action (a command, a profile load, a name change).
        Default: a line in the application log."""
        username = getattr(user, 'username', None) or str(user or '-')
        _log.info("activity user=%s action=%s target=%s: %s",
                  username, action, target_name or target, summary)

    async def arecord_activity(self, **kwargs):
        self.record_activity(**kwargs)

    def record_connection(self, *, user, event_type, ip, data):
        """A connect / disconnect (``event_type``) to ``ip``; ``data`` carries
        the reason and duration. Default: the app's own ATEMControlLog."""
        from atem_control.models import ATEMControlLog
        if user is not None and not getattr(user, 'is_authenticated', False):
            user = None
        ATEMControlLog.objects.create(type=event_type, data=data, user=user)

    def recent_atems(self, request, limit=5):
        """[{ip_address, equipment_name, last_connected}] for the Connect
        page's quick list. Default: the app's own log, everyone's sessions."""
        from atem_control.models import get_recent_atems
        return get_recent_atems(limit=limit)

    # ---- names and inventory ---------------------------------------------
    def name_for_ip(self, ip):
        """The switcher's friendly name for an address, or None. Default:
        what mDNS discovery has seen."""
        try:
            from atem_control import discovery
            name, _model = discovery._name_for_ip(ip)
            return name or None
        except Exception:  # noqa: BLE001
            return None

    def switchers(self):
        """[{name, ip, location}] for the name-or-IP suggestion dropdowns.
        Default: none (discovery fills the Connect page live instead)."""
        return []

    def hyperdeck_names(self):
        """{deck_ip: name} so Settings > HyperDecks can label a bound slot."""
        return {}

    def idle_disconnect_seconds(self):
        """Drop a control session after this many seconds in which nobody
        used the page (a control command, or any click, touch or key on it;
        never state from the switcher), or None for never. Default: NEVER — WebATEM is
        somebody's switcher panel and a panel does not log itself out
        (Lucas, 2026-09-14). A platform whose operators share switchers can
        return a number and get the old five-minute behaviour."""
        return None

    def discovery_enabled(self) -> bool:
        """Show the On Your Network section and serve the discovery API."""
        return True

    # ---- sightings ------------------------------------------------------
    def probe_device(self, ip):
        """The switcher's own REST config (name / model / software) for the
        Switcher Name section, or None when it has no web setup. A host
        records the probe as a sighting; the default just reads it."""
        from atem_control.control.device_api import get_device_info
        return get_device_info(ip)

    def record_named(self, ip, name):
        """We just set the switcher's stored name to ``name``."""
        return None

    def record_video_mode(self, ip, label):
        """The switcher at ``ip`` reported video mode ``label``."""
        return None

    def record_deck_model(self, ip, model):
        """The HyperDeck at ``ip`` reported its model."""
        return None

    def hyperdeck_clip_labels(self, ip, names):
        """Small labels for clips in the play list of the HyperDeck at ``ip``
        (``names``: the clip names it lists), shown as muted chips under
        the clip's name in the HyperDeck panel. Return ``{clip name: [label,
        ...]}`` where a label is ``{'text': 'Promo', 'detail': 'reverts
        Dec 18, 14:00'}`` (``detail`` optional). Optional too, a muted line
        under the chip: ``link`` (its text, a link when ``url`` is a path on
        this site or an http(s) address; opens in a new tab) then ``note``,
        e.g. ``{'link': 'Job 12', 'url': '/jobs/12', 'note': 'by sam'}``
        shows "Job 12 · by sam". Names match without regard
        to case, clips not in it get nothing. Called on every panel refresh
        (about every 2 s), so keep it cheap. Default: no labels."""
        return {}

    def hyperdeck_binding_diff(self, connection, ip):
        """After connecting: compare the switcher's HyperDeck bindings with
        what the host knows. Return {'orphans': [...]} to have the page list
        decks bound on the switcher that the host does not know, or None."""
        return None

    # ---- uploads ----------------------------------------------------------
    def validate_still(self, ip, file_path, file_name):
        """Check a still dropped on a media-pool slot of ``ip``. Return
        (ok, error).

        Default: is it an image? That is all, because the upload path already
        fits any image to the switcher's own frame the way ATEM Software
        Control does. ``uploader._prepare_frame`` reads the live video mode,
        scales to fit preserving aspect, and centres the result on a
        transparent canvas at that resolution. Refusing a picture for being
        the wrong shape would be refusing one the next step handles.

        A host with a policy of its own (a studio that wants stills to match
        a recorded video mode, or to refuse an upscale) overrides this."""
        from atem_control.uploader import _validate_image_fast
        try:
            _validate_image_fast(file_path)
        except ValueError as e:
            return False, f"{file_name}: {e}"
        return True, None

    def upload_still(self, ip, slot, file_path, job_dir, user=None):
        """A validated 1920x1080 file dropped on media-pool slot ``slot`` of
        ``ip``. Must return (ok, error). The caller keeps nothing: delete
        ``job_dir`` when done. Default: upload from this process."""
        from atem_control.media_pool import views as media_pool_views
        media_pool_views.start_in_process_upload(ip, slot, file_path, job_dir)
        return True, None

    def hold_upload_lock(self, ip):
        """A context manager held around an upload this process opens to
        ``ip`` with the uploader's own socket (a profile load's stills): one
        such upload per switcher at a time, since two at once split its
        bandwidth and churn its session slots.

        Default: a per-IP lock in this process (``atem_control.ip_upload_lock``),
        which waits up to 30 s and then lets the upload through. A host whose
        uploads also run in other processes supplies a lock they share. To
        refuse instead (the switcher stayed busy), raise
        ``atem_control.ip_upload_lock.UploadBusy`` with the operator's message;
        the caller reports it and uploads nothing."""
        from atem_control.ip_upload_lock import hold_ip_upload_lock
        return hold_ip_upload_lock(ip)

    # ---- the media pool's stills -----------------------------------------
    def still_cache_dir(self):
        """Where the media pool's stills are kept at full size, one PNG per
        picture, named by the MD5 the switcher reports for it
        (``media_pool.still_cache``). A profile save takes a still from here
        instead of downloading it again, and a slot's preview is made from it
        without a transfer. A ``pathlib.Path`` (created when first needed),
        or None to keep nothing. Default: ``still-cache`` in the data
        folder."""
        from atem_control.storage import STILL_CACHE_DIR
        return STILL_CACHE_DIR

    def still_cache_max_bytes(self) -> int:
        """The most the still cache holds; past it, the least recently used
        stills go first. Default: 1 GiB, about 300 1080p stills."""
        return 1 << 30

    def still_cache_max_age_days(self):
        """A still that no switcher has shown and no save has used for this
        many days is deleted; None keeps stills until the size cap needs the
        room. Default: 7."""
        return 7

    # ---- presentation ---------------------------------------------------
    def time_format_24h(self) -> bool:
        return True

    def template_context(self, request) -> dict:
        """Extra context for the Connect and control pages."""
        return {}
