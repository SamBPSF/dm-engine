"""Other people playing on this engine.

The owner makes each person a link. The link is their key: it opens a space of their own, with their own
campaigns, characters, books, backups and pictures, and nothing of the owner's or of anyone else's. Opened in a
browser it shows how to add the game to Claude; given to Claude as a connector it is the game.

Only a fingerprint of each key is kept, so a link is shown once, when it is made.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

import engine
from engine import GameError

GUEST_LIST = "~players"
PICTURES_A_DAY = 10          # what a new player may have painted in a day, unless the owner says otherwise


def _everyone() -> dict[str, dict]:
    with engine.as_player(""):                               # the list is the owner's, whoever is asking
        return engine._all(GUEST_LIST, "player")


def _keep(rec: dict) -> None:
    with engine.as_player(""):
        engine._put(GUEST_LIST, "player", rec["id"], rec)


def _find(name: str) -> dict | None:
    plain, slug = " ".join(str(name).split()).casefold(), engine._slug(str(name))
    return next((r for r in _everyone().values() if r["name"].casefold() == plain or (slug and r["id"] == slug)), None)


def _print(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def who_has(key: str) -> dict | None:
    """The player a key belongs to, or None if it is nobody's or has been cancelled."""
    if not 20 <= len(key) <= 100:
        return None
    mark = _print(key)
    return next((r for r in _everyone().values()
                 if not r.get("cancelled") and hmac.compare_digest(r["key"], mark)), None)


def may_play(who: str) -> bool:
    rec = _everyone().get(who)
    return bool(rec) and not rec.get("cancelled")


def picture_limit(who: str) -> int:
    return int((_everyone().get(who) or {}).get("pictures_a_day", 0))


def invite_player(name: str, pictures_a_day: int = -1, new_link: bool = False) -> dict:
    """Make someone a link to play here in a space of their own. new_link replaces the one they have."""
    name = " ".join(str(name).split())[:40]
    if not name:
        raise GameError("Give the person's name, as it should appear on the owner's list.")
    base = engine._public_base()
    if not base:
        raise GameError("The engine does not know its own address (PUBLIC_URL), so it cannot make a link.")
    rec = _find(name)
    if rec and not new_link:
        raise GameError(f"There is already a {rec['name']} on the list"
                        + (", whose link was cancelled. " if rec.get("cancelled") else ". Links are shown only once. ")
                        + f"If this is the same person, call again with new_link=true: they get a new link to the "
                          f"same games and any old link stops. If it is someone else, use a name that tells them "
                          f"apart, such as '{name} B', or they would be given {rec['name']}'s games.")
    if rec is None:
        rec = {"id": engine._slug(name) or "player-" + secrets.token_hex(3), "name": name, "made": int(time.time()),
               "pictures_a_day": PICTURES_A_DAY}
    if int(pictures_a_day) >= 0:
        rec["pictures_a_day"] = min(int(pictures_a_day), 100)
    key = secrets.token_hex(16)                              # letters and digits only: chat apps cut other links short
    rec.update(key=_print(key), link_made=int(time.time()))
    rec.pop("cancelled", None)
    _keep(rec)
    return {"player": rec["name"], "link": f"{base}/play/{key}", "pictures_a_day": rec["pictures_a_day"],
            "tell_owner": (f"Give the owner this link exactly, on a line of its own, to send to {rec['name']} and "
                           "nobody else: whoever has it plays as them. It opens a page that shows how to add the "
                           "game to Claude. It is not shown again, but a new one can be made at any time.")}


def list_players() -> dict:
    """Everyone the owner has invited, and whether they have played."""
    out = []
    for rec in sorted(_everyone().values(), key=lambda r: r["name"].casefold()):
        with engine.as_player(rec["id"]):
            with engine._db() as con:
                last = con.execute("SELECT MAX(ts) FROM log").fetchone()[0]
            games, painted = len(engine._campaign_names()), engine._painted_today()[0]
        out.append({"player": rec["name"], "link": "cancelled" if rec.get("cancelled") else "working",
                    "invited_utc": time.strftime("%Y-%m-%d %H:%M", time.gmtime(rec["made"])), "campaigns": games,
                    "last_played_utc": time.strftime("%Y-%m-%d %H:%M", time.gmtime(last)) if last else "not yet",
                    "pictures": f"{painted} of {rec['pictures_a_day']} in the last day"})
    return {"players": out}


def cancel_player(name: str) -> dict:
    """Stop someone's link. Their games are kept, and come back if they are given a new one."""
    rec = _find(name)
    if rec is None:
        known = ", ".join(sorted(r["name"] for r in _everyone().values())) or "nobody yet"
        raise GameError(f"No player called '{name}'. Invited: {known}.")
    rec["cancelled"] = int(time.time())
    _keep(rec)
    return {"cancelled": rec["name"], "note": "Their link no longer opens anything. Their games are kept: "
                                              "invite_player with new_link=true gives them back."}
