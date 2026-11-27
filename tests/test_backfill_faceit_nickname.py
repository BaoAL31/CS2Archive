"""FACEIT's by-Steam64 index can miss a player who IS linked.

`/players?game=cs2&game_player_id=<steam>` returned "not linked" for ksloks
while his FACEIT profile's ``games.cs2.game_player_id`` was exactly that
Steam64 (elo 3247). The backfill therefore reported him unverifiable and the
listener skipped his lobbies.

Nickname search is only a candidate generator here; the Steam64 on the profile
remains the verification, so a spoofed nickname cannot be accepted.
"""
import asyncio
from pathlib import Path

import pytest


class FakeClient:
    def __init__(self, search_hits, profiles, steam_hits=None):
        self.search_hits = search_hits
        self.profiles = profiles
        self.steam_hits = steam_hits or {}
        self.closed = False

    async def get_player_by_steam_id(self, steam_id):
        return self.steam_hits.get(str(steam_id))

    async def _request(self, method, url, params=None, **kw):
        nick = (params or {}).get("nickname", "")
        return {"items": [{"player_id": pid, "nickname": nick}
                          for pid in self.search_hits.get(nick.casefold(), [])]}

    async def get_player(self, player_id):
        return self.profiles.get(player_id)

    async def get_match(self, match_id):
        return None

    async def close(self):
        self.closed = True


def _profile(nick: str, steam: str, elo: int = 3000) -> dict:
    return {
        "nickname": nick,
        "games": {"cs2": {"game_player_id": steam, "faceit_elo": elo}},
    }


def test_nickname_search_accepts_only_matching_steam64(tmp_path, monkeypatch):
    from cs2archive.faceit import backfill_faceit_ids as bf

    steam = "76561198257770857"
    record = {"nickname": "ksloks", "steam_id": steam, "faceit_id": ""}
    client = FakeClient(
        search_hits={"ksloks": ["good-id", "spoof-id"]},
        profiles={
            "good-id": _profile("ksloks", steam, 3247),
            "spoof-id": _profile("ksloks", "76561190000000000"),
        },
    )

    asyncio.run(bf._resolve_by_nickname(client, [record]))

    assert record["faceit_id"] == "good-id"          # the Steam64-verified one
    assert record["faceit_id_source"] == "nickname_steam_verified"


def test_nickname_search_rejects_unverified(tmp_path, monkeypatch):
    from cs2archive.faceit import backfill_faceit_ids as bf

    record = {"nickname": "ksloks", "steam_id": "76561198257770857", "faceit_id": ""}
    client = FakeClient(
        search_hits={"ksloks": ["spoof-id"]},
        profiles={"spoof-id": _profile("ksloks", "76561190000000000")},
    )

    asyncio.run(bf._resolve_by_nickname(client, [record]))

    assert record["faceit_id"] == ""
