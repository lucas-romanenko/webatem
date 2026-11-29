"""Save and restore switcher state POST with the CSRF token the page has.

atem_profile.js read its token from a ``csrfmiddlewaretoken`` field no
template renders, so it sent an empty X-CSRFToken: Django refused every
profile POST with a 403 ("CSRF token from the 'X-Csrftoken' HTTP header has
incorrect length"), and the dialog said "save failed" while the switcher and
the network were fine (#76). The other POSTs on the page read the csrftoken
cookie, which the control page sets.
"""
import json
import re
from pathlib import Path

import pytest
from django.test import Client

ROOT = Path(__file__).resolve().parents[2]
PROFILE_JS = ROOT / 'atem_control/static/js/atem_profile.js'
STATIC_JS = sorted((ROOT / 'atem_control/static/js').glob('*.js')) \
    + sorted((ROOT / 'atem_control/js').glob('*.js'))
TEMPLATES = sorted(ROOT.glob('atem_control/templates/**/*.html')) \
    + sorted(ROOT.glob('webatem/templates/**/*.html'))

COOKIE_READ = 'document.cookie.match(/(?:^|; )csrftoken=([^;]+)/)'


def _token_the_page_sends(page):
    """The X-CSRFToken atem_profile.js sends on this page: the csrftoken
    cookie when it reads that, the page's csrfmiddlewaretoken field when it
    reads that (empty when the page has none)."""
    js = PROFILE_JS.read_text()
    if COOKIE_READ in js:
        return page.cookies['csrftoken'].value
    m = re.search(r'name="csrfmiddlewaretoken" value="([^"]*)"', page.content.decode())
    return m.group(1) if m else ''


# (path, how the page posts to it); every ip is invalid, so a POST that gets
# past CSRF is answered by the view without reaching for a switcher
PROFILE_POSTS = [
    ('/atem/profile/save/?ip=not-an-ip', 'json', {'sections': {}}),
    ('/atem/profile/save/cancel/', 'json', {'session_id': 'abc'}),
    ('/atem/profile/load_xml/', 'multipart', {'ip': 'not-an-ip'}),
    ('/atem/profile/load/', 'multipart', {'ip': 'not-an-ip'}),
]


def _post(c, path, kind, body, token):
    if kind == 'json':
        return c.post(path, json.dumps(body), content_type='application/json',
                      HTTP_X_CSRFTOKEN=token)
    return c.post(path, body, HTTP_X_CSRFTOKEN=token)


@pytest.mark.django_db
@pytest.mark.parametrize('path, kind, body', PROFILE_POSTS, ids=[p[0] for p in PROFILE_POSTS])
def test_profile_posts_pass_csrf_with_the_pages_token(path, kind, body):
    c = Client(enforce_csrf_checks=True)
    page = c.get('/atem/control/?ip=192.168.1.240')
    assert page.status_code == 200 and 'csrftoken' in page.cookies
    r = _post(c, path, kind, body, _token_the_page_sends(page))
    assert r.status_code != 403, r.content[:200]


@pytest.mark.django_db
@pytest.mark.parametrize('path, kind, body', PROFILE_POSTS, ids=[p[0] for p in PROFILE_POSTS])
def test_profile_posts_without_a_token_are_still_refused(path, kind, body):
    # the fix is the token, not a hole in the check
    c = Client(enforce_csrf_checks=True)
    c.get('/atem/control/?ip=192.168.1.240')
    assert _post(c, path, kind, body, '').status_code == 403


def test_no_script_reads_a_csrf_field_no_template_renders():
    rendered = [t.name for t in TEMPLATES if re.search(r'{%\s*csrf_token\s*%}', t.read_text())]
    readers = [js.name for js in STATIC_JS if 'csrfmiddlewaretoken' in js.read_text()]
    assert not (readers and not rendered), \
        f'{readers} read a csrfmiddlewaretoken field; no template renders one: read the csrftoken cookie'


@pytest.mark.parametrize('src', [p for p in STATIC_JS + TEMPLATES if 'X-CSRFToken' in p.read_text()],
                         ids=lambda p: p.name)
def test_every_script_that_posts_reads_the_csrf_cookie(src):
    assert COOKIE_READ in src.read_text()
