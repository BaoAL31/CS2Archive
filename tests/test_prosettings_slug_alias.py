"""A nickname that differs from the prosettings slug still resolves.

2026-11-08: the cobrazera Cache short refused to render — prosettings indexes
him as /players/cobra/, so the naive ``nick.lower()`` slug 404'd and the
crosshair resolver hard-failed ("prosettings miss; demo fallback refused for
listed players"). HLTV demos carry no share codes, so there was no fallback at
all. The site's own search knows the mapping; a 404 must consult it.
"""
from unittest.mock import MagicMock, patch

from scrapers import prosettings


def _resp(status: int, payload=None, text: str = ""):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.json.return_value = payload if payload is not None else []
    return r


def test_slug_404_retries_via_site_search():
    sess = MagicMock()
    sess.get.side_effect = [
        _resp(404),
        _resp(200, [{"title": "cobrazera",
                     "url": "https://prosettings.net/players/cobra/",
                     "subtype": "player"}]),
        _resp(200, text="<html>page</html>"),
    ]
    resp = prosettings._player_page("cobrazera", sess)
    assert resp.status_code == 200
    urls = [c.args[0] for c in sess.get.call_args_list]
    assert urls[0] == "https://prosettings.net/players/cobrazera/"
    assert urls[-1] == "https://prosettings.net/players/cobra/"


def test_search_hit_must_match_the_nickname():
    """A fuzzy search must not swap in another player's settings."""
    sess = MagicMock()
    sess.get.side_effect = [
        _resp(404),
        _resp(200, [{"title": "Cobra", "url": "https://prosettings.net/players/cobra/"},
                    {"title": "cobraaa", "url": "https://prosettings.net/players/cobraaa/"}]),
    ]
    assert prosettings._search_slug("cobrazera", sess) is None


def test_direct_hit_never_calls_search():
    sess = MagicMock()
    sess.get.return_value = _resp(200, text="<html>page</html>")
    resp = prosettings._player_page("donk", sess)
    assert resp.status_code == 200
    assert sess.get.call_count == 1


def test_search_failure_returns_the_original_404():
    sess = MagicMock()
    sess.get.side_effect = [_resp(404), _resp(500)]
    resp = prosettings._player_page("cobrazera", sess)
    assert resp.status_code == 404


def test_crosshair_resolves_through_the_alias():
    page = "<html><section><h2>Crosshair</h2><table>" + "".join(
        f'<tr data-field="{f}"><th>{f}</th><td>{v}</td></tr>'
        for f, v in [("cl_crosshairstyle", "4"), ("cl_crosshairdot", "0"),
                     ("cl_crosshairsize", "2"), ("cl_crosshairgap", "-2"),
                     ("cl_crosshairthickness", "1"), ("cl_crosshaircolor", "4")]
    ) + "</table></section></html>"
    sess = MagicMock()
    sess.get.side_effect = [
        _resp(404),
        _resp(200, [{"title": "cobrazera",
                     "url": "https://prosettings.net/players/cobra/"}]),
        _resp(200, text=page),
    ]
    with patch.object(prosettings.requests, "Session", return_value=sess):
        cvars, info = prosettings.resolve_crosshair("cobrazera", screen_height=1440)
    assert info["source"] == "prosettings"
    assert any(c.startswith("cl_crosshair") for c in cvars)
