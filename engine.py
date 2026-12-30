"""Game state and rules for the DM engine.

Everything that has to be honest lives here: dice the DM rolls, hit points,
spell slots, combat order, villain clocks and the sealed campaign notes.
The chat model (the Narrator) calls these functions through server.py and
reports what they return. It never holds the numbers itself.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from typing import Any

DATA_DIR = os.environ.get("DATA_DIR", "./data")
os.makedirs(DATA_DIR, exist_ok=True)

# Other people can play here too, each in a space of their own (players.py makes their links). The server sets
# who is asking before any tool runs: "" is the owner, whose files are where they always were, and anyone else
# has a folder with their own games, characters, books, backups and pictures.
PLAYER: contextvars.ContextVar[str] = contextvars.ContextVar("player", default="")
GUEST_DIR = os.path.join(DATA_DIR, "players")
# Not for guests: the table-map painter and the voices spend the owner's money, and only the owner lets people in.
OWNER_ONLY = frozenset(("paint_map", "enlarge_map", "map_proof", "finish_map", "voice_test", "voice_reply",
                        "invite_player", "list_players", "cancel_player"))


def _home(name: str) -> str:
    """Where a file or folder of whoever is asking is kept."""
    who = PLAYER.get()
    if not who:
        return os.path.join(DATA_DIR, name)
    os.makedirs(os.path.join(GUEST_DIR, who), exist_ok=True)
    return os.path.join(GUEST_DIR, who, name)


@contextlib.contextmanager
def as_player(who: str):
    """Do something in one person's space ("" for the owner's), then come back."""
    before = PLAYER.set(who)
    try:
        yield
    finally:
        PLAYER.reset(before)


def room_for_guests() -> bool:
    """Whether the disk can take more from guests. The last part of it is kept for the owner's own games."""
    import shutil
    disk = shutil.disk_usage(DATA_DIR)
    return disk.free > disk.total * 0.15


_rng = secrets.SystemRandom()

def _doc(name: str) -> str:
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name)) as f:
            return f.read()
    except OSError:
        return ""


PLAYBOOK = _doc("playbook.md")
AUTHOR = _doc("author.md")
REVIEWER = _doc("reviewer.md")
SETUP = _doc("setup.md")


# ---------------------------------------------------------------- storage

def _db() -> sqlite3.Connection:
    con = sqlite3.connect(_home("engine.db"))
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS doc (
            campaign TEXT, kind TEXT, id TEXT, data TEXT,
            PRIMARY KEY (campaign, kind, id));
        CREATE TABLE IF NOT EXISTS log (
            campaign TEXT, ts REAL, kind TEXT, text TEXT);
        """
    )
    return con


def _get(campaign: str, kind: str, id: str, default: Any = None) -> Any:
    with _db() as con:
        row = con.execute(
            "SELECT data FROM doc WHERE campaign=? AND kind=? AND id=?",
            (campaign, kind, id),
        ).fetchone()
    return json.loads(row[0]) if row else default


def _put(campaign: str, kind: str, id: str, data: Any) -> None:
    with _db() as con:
        con.execute(
            "INSERT OR REPLACE INTO doc VALUES (?,?,?,?)",
            (campaign, kind, id, json.dumps(data)),
        )


def _all(campaign: str, kind: str) -> dict[str, Any]:
    with _db() as con:
        rows = con.execute(
            "SELECT id, data FROM doc WHERE campaign=? AND kind=?", (campaign, kind)
        ).fetchall()
    return {r[0]: json.loads(r[1]) for r in rows}


def _log(campaign: str, kind: str, text: str) -> None:
    with _db() as con:
        con.execute("INSERT INTO log VALUES (?,?,?,?)", (campaign, time.time(), kind, text))


_BACKUP_NAME = re.compile(r"^\d{8}-\d{6}-[a-z0-9-]*\.db$")


def snapshot(reason: str = "auto", min_gap_minutes: float = 10) -> str | None:
    """Copy the whole saved game to the backups folder. Keeps the newest 30 copies."""
    folder = _home("backups")
    os.makedirs(folder, exist_ok=True)
    have = sorted(f for f in os.listdir(folder) if _BACKUP_NAME.match(f))
    if have and min_gap_minutes and time.time() - os.path.getmtime(os.path.join(folder, have[-1])) < min_gap_minutes * 60:
        return None
    name = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + _slug(reason)[:24] + ".db"
    src, dst = _db(), sqlite3.connect(os.path.join(folder, name))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    for old in sorted(f for f in os.listdir(folder) if _BACKUP_NAME.match(f))[:-30]:
        os.remove(os.path.join(folder, old))
    return name


def _safe_snapshot(reason: str) -> None:
    try:
        snapshot(reason)
    except Exception:  # a failed backup must never stop play
        pass


def list_backups() -> dict:
    folder = _home("backups")
    os.makedirs(folder, exist_ok=True)
    out = []
    for f in sorted((f for f in os.listdir(folder) if _BACKUP_NAME.match(f)), reverse=True):
        out.append({"backup": f, "taken_utc": f"{f[0:4]}-{f[4:6]}-{f[6:8]} {f[9:11]}:{f[11:13]}",
                    "reason": f[16:-3]})
    return {"backups": out, "note": "Backups are taken automatically before sessions, prep and reviews."}


def restore_campaign(campaign: str, backup: str) -> dict:
    """Put one campaign back to how it was in a backup. Other campaigns are untouched."""
    if not _BACKUP_NAME.match(backup) or not os.path.exists(os.path.join(_home("backups"), backup)):
        raise GameError(f"No backup called '{backup}'. Call list_backups for the names.")
    old = sqlite3.connect(os.path.join(_home("backups"), backup))
    try:
        docs = old.execute("SELECT campaign, kind, id, data FROM doc WHERE campaign=?", (campaign,)).fetchall()
        logs = old.execute("SELECT campaign, ts, kind, text FROM log WHERE campaign=?", (campaign,)).fetchall()
    finally:
        old.close()
    if not docs:
        raise GameError(f"That backup holds nothing for campaign '{campaign}'.")
    kept = snapshot("before-restore", 0)
    with _db() as con:
        con.execute("DELETE FROM doc WHERE campaign=?", (campaign,))
        con.execute("DELETE FROM log WHERE campaign=?", (campaign,))
        con.executemany("INSERT INTO doc VALUES (?,?,?,?)", docs)
        con.executemany("INSERT INTO log VALUES (?,?,?,?)", logs)
    return {"restored": campaign, "from": backup, "entries": len(docs),
            "undo": f"The state just replaced was saved as '{kept}'."}


def _meta(campaign: str) -> dict:
    return _get(campaign, "meta", "meta", {
        "session": 0, "world_hours": 0.0, "last_danger_session": 0,
        "session_damage": 0, "last_summary": "", "open_threads": [],
    })


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


class GameError(Exception):
    """A mistake in how a tool was called. The message tells the Narrator how to fix it."""


def _entity(campaign: str, id: str) -> dict:
    e = _get(campaign, "entity", _slug(id))
    if e is None:
        known = ", ".join(sorted(_all(campaign, "entity"))) or "none yet"
        raise GameError(f"No entity '{id}' in campaign '{campaign}'. Known: {known}.")
    return e


# ------------------------------------------------------------------- dice

_TERM = re.compile(r"([+-]?)\s*(?:(\d*)d(\d+)|(\d+))")


def roll_expr(expr: str, crit: bool = False) -> dict:
    """Roll something like '2d6+3' or '1d20-1'. A crit doubles the dice, not the bonus."""
    cleaned = expr.replace(" ", "").lower()
    if not cleaned or not re.fullmatch(r"([+-]?(\d*d\d+|\d+))+", cleaned):
        raise GameError(f"Can't read dice expression '{expr}'. Use forms like 1d20+5 or 2d6+3.")
    total, parts = 0, []
    for sign, n, sides, flat in _TERM.findall(cleaned):
        mult = -1 if sign == "-" else 1
        if sides:
            count = int(n or 1) * (2 if crit else 1)
            if count > 100 or int(sides) > 1000:
                raise GameError("Dice expression too large.")
            rolls = [_rng.randint(1, int(sides)) for _ in range(count)]
            total += mult * sum(rolls)
            parts.append(f"{'-' if mult < 0 else ''}{count}d{sides}{rolls}")
        else:
            total += mult * int(flat)
            parts.append(f"{'-' if mult < 0 else '+'}{flat}")
    return {"total": total, "detail": " ".join(parts)}


def _d20(advantage: str = "none") -> tuple[int, str]:
    a, b = _rng.randint(1, 20), _rng.randint(1, 20)
    if advantage == "advantage":
        return max(a, b), f"d20 {a},{b} (advantage)"
    if advantage == "disadvantage":
        return min(a, b), f"d20 {a},{b} (disadvantage)"
    return a, f"d20 {a}"


def roll(campaign: str, expr: str, reason: str) -> dict:
    r = roll_expr(expr)
    _log(campaign, "roll", f"{reason}: {expr} = {r['total']} ({r['detail']})")
    return {"reason": reason, **r}


# --------------------------------------------------------------- entities

def upsert_entity(campaign: str, name: str, kind: str, sheet: dict) -> dict:
    """Create or update a character or creature. `sheet` fields are merged over what exists."""
    if kind not in ("pc", "ally", "npc", "creature"):
        raise GameError("kind must be pc, ally, npc or creature.")
    id = _slug(name)
    e = _get(campaign, "entity", id, {})
    sheet = dict(sheet)
    if sheet.pop("from_library", False):               # a rested copy of the library character
        master = _get(LIBRARY, "character", id)
        if master is None:
            raise GameError(f"No character called '{name}' in the library. Save the sheet with library_save first.")
        e = _fresh(master)
    e.update(sheet)
    e.update({"id": id, "name": e.get("name", name), "kind": kind})
    if "max_hp" not in e:
        raise GameError("sheet needs max_hp (and ac) the first time an entity is saved.")
    e.setdefault("hp", e["max_hp"])
    e.setdefault("ac", 10)
    e.setdefault("temp_hp", 0)
    e.setdefault("conditions", [])
    e.setdefault("attacks", [])
    e.setdefault("saves", {})
    e.setdefault("init", 0)
    if "max_slots" in e:
        e.setdefault("slots", dict(e["max_slots"]))
    if kind == "pc":
        e.setdefault("death", {"successes": 0, "failures": 0})
    for r in e.get("resources", {}).values():
        r.setdefault("recharge", "long")
        r.setdefault("current", r.get("max", 0))
    if kind == "pc":
        _recognise_reactions(e)
    _put(campaign, "entity", id, e)
    return e


def sheet_check(e: dict) -> list[str]:
    """What a player character's sheet still lacks for the engine and the Author to do their jobs."""
    gaps = []
    casts = bool(e.get("spells") or e.get("cantrips"))
    if not e.get("attacks"):
        gaps.append("attacks: each weapon or attack cantrip as {name, to_hit, damage, type}. Without them fights cannot be rated.")
    if len(e.get("saves", {})) < 6:
        gaps.append("saves: the bonus for all six saving throws.")
    if len(e.get("abilities", {})) < 6:
        gaps.append("abilities: the six ability scores.")
    if not e.get("skills"):
        gaps.append("skills: the bonus for each skill.")
    if not e.get("class") or not e.get("level"):
        gaps.append("class and level.")
    if not e.get("proficiency_bonus"):
        gaps.append("proficiency_bonus.")
    if not e.get("features"):
        gaps.append("features: class features and feats, one line each saying what it does.")
    if casts and not e.get("max_slots") and not any("slot" in k.lower() for k in e.get("resources", {})):
        gaps.append("max_slots: spell slots by level, for example {\"1\": 4, \"2\": 2}.")
    if casts and not (e.get("spellcasting") or {}).get("save_dc"):
        gaps.append("spellcasting: {ability, save_dc, attack_bonus}.")
    if e.get("features") and not e.get("resources") and re.search(
            r"per (short|long) rest|/ ?(short|long) rest|per day|times per|once per (short|long)",
            " ".join(_strings(e.get("features"))).lower()):
        gaps.append("resources: limited-use features as {name: {max, recharge: short or long}} so the engine can count them.")
    if len(str(e.get("notes", "")) + str(e.get("backstory", ""))) < 80:
        gaps.append("notes: a few lines on who they are. What they want, someone they care about, someone "
                    "they owe or fear. The Author builds the adventure's hook from this; ask the player.")
    return gaps


def use_resource(campaign: str, who: str, name: str, amount: int = 1) -> dict:
    """Spend a limited-use feature: Bardic Inspiration, Luck Points, pact slots and the like."""
    e = _entity(campaign, who)
    res = e.get("resources", {})
    key = next((k for k in res if k.lower() == name.lower()), None)
    if key is None:
        raise GameError(f"{e['name']} has no resource '{name}'. On the sheet: {', '.join(res) or 'none'}.")
    r = res[key]
    r.setdefault("current", r.get("max", 0))
    if amount < 1 or r["current"] < amount:
        raise GameError(f"{e['name']} has {r['current']} of {key} left and cannot spend {amount}.")
    r["current"] -= amount
    _put(campaign, "entity", e["id"], e)
    _log(campaign, "resource", f"{e['name']} spends {amount} {key}: {r['current']}/{r.get('max', 0)} left")
    return {"who": e["name"], "resource": key, "left": r["current"], "max": r.get("max", 0)}


def get_entity(campaign: str, name: str) -> dict:
    return _entity(campaign, name)


def _status(e: dict) -> str:
    if e.get("dead"):
        return "dead"
    if e["hp"] <= 0:
        if e["kind"] in ("pc", "ally"):
            return "down but stable" if e.get("stable") else "down and dying"
        return "dead"
    frac = e["hp"] / e["max_hp"]
    if frac <= 0.25:
        return "badly hurt"
    if frac <= 0.5:
        return "bloodied"
    return "hurt" if frac < 1 else "unhurt"


def _public(e: dict) -> dict:
    out = {"name": e["name"], "kind": e["kind"], "status": _status(e), "conditions": e["conditions"]}
    if e.get("concentrating"):
        out["concentrating_on"] = e["concentrating"]
    if e["kind"] in ("pc", "ally"):
        out.update({"hp": e["hp"], "max_hp": e["max_hp"], "temp_hp": e["temp_hp"], "ac": e["ac"]})
        if "slots" in e:
            out["slots"] = e["slots"]
        if e.get("resources"):
            out["resources"] = {k: f"{r.get('current', r.get('max', 0))}/{r.get('max', 0)}"
                                for k, r in e["resources"].items()}
    return out


def apply_damage(campaign: str, target: str, amount: int, damage_type: str = "",
                 source: str = "", crit: bool = False) -> dict:
    e = _entity(campaign, target)
    if amount < 0:
        raise GameError("Damage must be zero or more. Use heal for healing.")
    note = ""
    dt = damage_type.lower()
    if dt and dt in [x.lower() for x in e.get("immune", [])]:
        amount, note = 0, "immune"
    elif dt and dt in [x.lower() for x in e.get("resist", [])]:
        amount, note = amount // 2, "resisted (halved)"
    elif dt and dt in [x.lower() for x in e.get("vulnerable", [])]:
        amount, note = amount * 2, "vulnerable (doubled)"
    absorbed = min(e["temp_hp"], amount)
    e["temp_hp"] -= absorbed
    dealt = amount - absorbed
    was_down = e["hp"] <= 0
    before = e["hp"]
    e["hp"] = max(0, e["hp"] - dealt)
    events = []
    if e["kind"] in ("pc", "ally"):
        who = "The character" if e["kind"] == "pc" else e["name"]
        if e["kind"] == "pc":
            m = _meta(campaign)
            m["session_damage"] += dealt
            if e["hp"] <= e["max_hp"] / 2 and dealt > 0:
                m["last_danger_session"] = m["session"]
            _put(campaign, "meta", "meta", m)
        e.setdefault("death", {"successes": 0, "failures": 0})
        if was_down and dealt > 0 and not e.get("dead"):
            e["death"]["failures"] += 2 if crit else 1
            e["stable"] = False
            events.append(f"Damage while down: death save failure ({e['death']['failures']}/3).")
        elif e["hp"] == 0 and dealt - before >= e["max_hp"]:
            e["dead"] = True
            events.append(f"Massive damage: {who} is killed outright.")
        elif e["hp"] == 0 and not was_down:
            e["death"] = {"successes": 0, "failures": 0}
            e["stable"] = False
            if "unconscious" not in e["conditions"]:
                e["conditions"].append("unconscious")
            events.append(f"{who} drops to 0 HP: unconscious and making death saves."
                          + ("" if e["kind"] == "pc" else " The engine rolls them on this companion's turns. "
                             "They can be stabilised or healed before the third failure."))
        if e["death"]["failures"] >= 3 and not e.get("dead"):
            e["dead"] = True
            events.append(f"Three failures: {who} is dead.")
    elif e["hp"] == 0:
        e["dead"] = True
        events.append(f"{e['name']} is killed.")
    spell = e.get("concentrating")
    if spell and dealt > 0:
        dc = max(10, dealt // 2)
        if e["hp"] == 0:
            e["concentrating"] = ""
            events.append(f"Concentration on {spell} ends.")
        elif e["kind"] == "pc":
            events.append(f"Concentration on {spell}: the player rolls a Constitution save, DC {dc}. "
                          + (e.get("save_notes", "") + " " if e.get("save_notes") else "")
                          + "If it fails, call concentrate with an empty spell.")
        else:
            nat, _ = _d20()
            total = nat + int(e.get("saves", {}).get("con", 0))
            if total < dc:
                e["concentrating"] = ""
                events.append(f"{e['name']} rolls {total} against DC {dc} and loses concentration on {spell}.")
            else:
                events.append(f"{e['name']} rolls {total} against DC {dc} and holds concentration on {spell}.")
    _put(campaign, "entity", e["id"], e)
    _log(campaign, "damage", f"{e['name']} takes {dealt} {damage_type} from {source or 'unknown'} -> {e['hp']}/{e['max_hp']}")
    return {"target": _public(e), "damage_dealt": dealt, "note": note, "events": events}


def concentrate(campaign: str, who: str, spell: str = "") -> dict:
    """Record that someone is concentrating on a spell, or (empty spell) that they have stopped."""
    e = _entity(campaign, who)
    dropped = e.get("concentrating") or ""
    e["concentrating"] = spell
    _put(campaign, "entity", e["id"], e)
    out = {"who": e["name"], "concentrating_on": spell or None}
    if dropped and dropped != spell:
        out["ended"] = dropped
    return out


def heal(campaign: str, target: str, amount: int) -> dict:
    e = _entity(campaign, target)
    if e.get("dead"):
        raise GameError(f"{e['name']} is dead. Healing does nothing.")
    e["hp"] = min(e["max_hp"], e["hp"] + max(0, amount))
    if e["hp"] > 0:
        _drop_condition(e, "unconscious")
        e["stable"] = False
        if "death" in e:
            e["death"] = {"successes": 0, "failures": 0}
    _put(campaign, "entity", e["id"], e)
    return {"target": _public(e)}


# ------------------------------------------------------------- conditions

CONDITION_RULES = {
    "blinded": "Cannot see and fails any check that needs sight. Its attacks have disadvantage; attacks "
               "against it have advantage.",
    "charmed": "Cannot attack the charmer or target them with anything harmful. The charmer has advantage "
               "on social checks with it.",
    "deafened": "Cannot hear and fails any check that needs hearing.",
    "frightened": "Disadvantage on attacks and ability checks while the source of the fear is in sight. "
                  "Cannot willingly move closer to it.",
    "grappled": "Speed 0. Disadvantage on attacks against anyone but the grappler. Ends if the grappler is "
                "incapacitated or the two are forced apart.",
    "incapacitated": "No actions, bonus actions or reactions. Concentration ends. Cannot speak.",
    "invisible": "Cannot be seen without magic or a special sense. Its attacks have advantage; attacks "
                 "against it have disadvantage.",
    "paralyzed": "No actions, speed 0. Fails Strength and Dexterity saves. Attacks against it have "
                 "advantage, and a hit from within 5 ft is a critical hit.",
    "petrified": "Turned to stone: no actions, speed 0, resists all damage. Fails Strength and Dexterity "
                 "saves. Attacks against it have advantage.",
    "poisoned": "Disadvantage on attack rolls and ability checks.",
    "prone": "Can only crawl; standing up costs half its speed. Its attacks have disadvantage. Attacks "
             "against it have advantage from within 5 ft and disadvantage from further away.",
    "restrained": "Speed 0. Its attacks have disadvantage; attacks against it have advantage. Disadvantage "
                  "on Dexterity saves.",
    "stunned": "No actions. Fails Strength and Dexterity saves. Attacks against it have advantage.",
    "unconscious": "No actions, prone, unaware, drops what it holds. Fails Strength and Dexterity saves. "
                   "Attacks against it have advantage, and a hit from within 5 ft is a critical hit.",
    "exhaustion": "Each level: -2 on every d20 roll and -5 ft of speed. Death at level 6. A long rest "
                  "removes one level. Record it as 'exhaustion 1', 'exhaustion 2' and so on.",
}
_NO_ACTIONS = {"incapacitated", "paralyzed", "petrified", "stunned", "unconscious"}
_OWN_ATTACKS_DISADV = {"blinded", "frightened", "poisoned", "prone", "restrained"}
_ATTACKED_WITH_ADV = {"blinded", "paralyzed", "petrified", "restrained", "stunned", "unconscious"}
_FAILS_STR_DEX = {"paralyzed", "petrified", "stunned", "unconscious"}
_CRIT_WHEN_ADJACENT = {"paralyzed", "unconscious"}


def _conds(e: dict) -> set[str]:
    """Condition names without any level, so 'exhaustion 2' reads as 'exhaustion'."""
    return {c.split()[0] for c in e.get("conditions", []) if c}


def _exhaustion(e: dict) -> int:
    for c in e.get("conditions", []):
        parts = c.split()
        if parts and parts[0] == "exhaustion":
            return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
    return 0


def _drop_condition(e: dict, name: str) -> bool:
    name = name.lower().strip()
    had = [c for c in e.get("conditions", []) if c == name or c.split()[0] == name]
    e["conditions"] = [c for c in e.get("conditions", []) if c not in had]
    for c in had:
        e.get("condition_info", {}).pop(c, None)
    return bool(had)


def _condition_line(e: dict, c: str) -> dict:
    info = e.get("condition_info", {}).get(c, {})
    line = {"condition": c, "rule": CONDITION_RULES.get(c.split()[0], "No standard rule: apply it as described when it was set.")}
    if info.get("rounds"):
        line["rounds_left"] = info["rounds"]
    if info.get("save_dc"):
        line["ends_on"] = f"{info['save_ability']} save, DC {info['save_dc']}, at the end of each of its turns"
    if info.get("source"):
        line["source"] = info["source"]
    return line


def set_condition(campaign: str, target: str, condition: str, active: bool, rounds: int = 0,
                  save_ability: str = "", save_dc: int = 0, source: str = "") -> dict:
    """Put a condition on someone or take it off. rounds: it ends by itself after that many of the target's
    turns. save_ability and save_dc: the target repeats that save at the end of each of its turns and the
    condition ends on a success. source: who or what caused it."""
    e = _entity(campaign, target)
    c = " ".join(condition.lower().split())
    # Durations can also ride in the name, for chats without the newer parameters:
    # 'poisoned for 3 rounds' or 'frightened, save wis 14'.
    m = re.search(r"[,;]?\s*\(?for (\d+) rounds?\)?", c)
    if m:
        rounds, c = rounds or int(m.group(1)), (c[:m.start()] + c[m.end():]).strip(" ,;")
    m = re.search(r"[,;]?\s*\(?save (str|dex|con|int|wis|cha)\w*,? (?:dc ?)?(\d+)\)?", c)
    if m:
        save_ability, save_dc = save_ability or m.group(1), save_dc or int(m.group(2))
        c = (c[:m.start()] + c[m.end():]).strip(" ,;")
    if not c:
        raise GameError("Name the condition.")
    if not active:
        _drop_condition(e, c)
        _put(campaign, "entity", e["id"], e)
        return {"target": _public(e), "removed": c}
    if c.split()[0] == "exhaustion":
        _drop_condition(e, "exhaustion")  # one level at a time on file
        if _exhaustion({"conditions": [c]}) >= 6:
            e["dead"] = True
    if c not in e["conditions"]:
        e["conditions"].append(c)
    info = {k: v for k, v in {"rounds": int(rounds), "save_ability": save_ability.lower()[:3],
                              "save_dc": int(save_dc), "source": source}.items() if v}
    e.setdefault("condition_info", {})[c] = info
    if _conds(e) & _NO_ACTIONS and e.get("concentrating"):
        info["note"] = f"Concentration on {e['concentrating']} ends."
        e["concentrating"] = ""
    _put(campaign, "entity", e["id"], e)
    _log(campaign, "condition", f"{e['name']} is {c}" + (f" for {rounds} rounds" if rounds else "")
         + (f" ({source})" if source else ""))
    out = {"target": _public(e), **_condition_line(e, c)}
    if not rounds and not save_dc and c.split()[0] not in ("exhaustion", "unconscious"):
        out["lasts"] = ("Until you remove it. To have the engine end it, set rounds or a repeated save "
                        "(or name it like 'poisoned for 3 rounds' or 'frightened, save wis 14').")
    if info.get("note"):
        out["note"] = info["note"]
    if e.get("dead"):
        out["note"] = "Exhaustion level 6: dead."
    return out


def _end_of_turn(campaign: str, e: dict) -> list[str]:
    """Count down this creature's conditions as its turn ends. Returns what the Narrator must report or do."""
    events = []
    for c in list(e.get("conditions", [])):
        info = e.get("condition_info", {}).get(c)
        if not info:
            continue
        if info.get("save_dc"):
            ab, dc = info["save_ability"], info["save_dc"]
            if e["kind"] == "pc":
                events.append(f"{e['name']} may shake off '{c}': the player rolls a {ab.upper()} save, DC {dc}. "
                              f"Call saving_throw with player_total and ends_condition '{c}'.")
            elif ab in ("str", "dex") and _conds(e) & _FAILS_STR_DEX:
                events.append(f"{e['name']} cannot shake off '{c}' (fails {ab.upper()} saves in this state).")
            else:
                nat, _ = _d20()
                total = nat + int(e.get("saves", {}).get(ab, 0)) - 2 * _exhaustion(e)
                if total >= dc:
                    _drop_condition(e, c)
                    events.append(f"{e['name']} rolls {total} against DC {dc} and shakes off '{c}'.")
                    continue
                events.append(f"{e['name']} rolls {total} against DC {dc} and is still {c}.")
        if info.get("rounds"):
            info["rounds"] -= 1
            if info["rounds"] <= 0:
                _drop_condition(e, c)
                events.append(f"'{c}' ends on {e['name']}.")
    if events:
        _put(campaign, "entity", e["id"], e)
    return events


def _expire_timed_conditions(campaign: str) -> list[str]:
    """Outside a fight, anything counted in rounds is over within a minute."""
    ended = []
    for id, e in _all(campaign, "entity").items():
        timed = [c for c, i in e.get("condition_info", {}).items() if i.get("rounds")]
        for c in timed:
            _drop_condition(e, c)
            ended.append(f"'{c}' ends on {e['name']}.")
        if timed:
            _put(campaign, "entity", id, e)
    return ended


def _adjacent(campaign: str, a: dict, t: dict) -> bool | None:
    """True if the two stand within 5 ft on the battle map, None if the map does not say."""
    s = _get(campaign, "combat", "combat")
    m = _get(campaign, "map", "map")
    if not s or not s.get("active") or not m:
        return None
    sa, st = _space(campaign, m, a["id"]), _space(campaign, m, t["id"])
    if sa is None or st is None:
        return None
    return _gap(sa, st) <= 1                               # from the nearest square either of them fills


def _attack_mode(campaign: str, a: dict, t: dict, asked: str = "none") -> tuple[str, list[str], bool, list[str]]:
    """Work out advantage or disadvantage from conditions. Returns (mode, reasons, auto_crit, notes)."""
    ca, ct = _conds(a), _conds(t)
    adv, dis, notes = [], [], []
    if asked == "advantage":
        adv.append("as called")
    if asked == "disadvantage":
        dis.append("as called")
    dis += [f"{a['name']} is {c}" for c in sorted(ca & _OWN_ATTACKS_DISADV)]
    if "invisible" in ca:
        adv.append(f"{a['name']} is invisible")
    if "grappled" in ca:
        src = a.get("condition_info", {}).get("grappled", {}).get("source", "")
        if src and _slug(src) != t["id"]:
            dis.append(f"{a['name']} is grappled by {src}")
        elif not src:
            notes.append(f"{a['name']} is grappled: disadvantage unless the target is the grappler.")
    adv += [f"{t['name']} is {c}" for c in sorted(ct & _ATTACKED_WITH_ADV)]
    if "invisible" in ct:
        dis.append(f"{t['name']} is invisible")
    near = _adjacent(campaign, a, t)
    if "prone" in ct or "unconscious" in ct:
        if "unconscious" in ct:
            if near is False:
                dis.append(f"{t['name']} is down and more than 5 ft away")
        elif near is True:
            adv.append(f"{t['name']} is prone and within 5 ft")
        elif near is False:
            dis.append(f"{t['name']} is prone and more than 5 ft away")
        else:
            notes.append(f"{t['name']} is prone: advantage from within 5 ft, disadvantage from further away.")
    auto_crit = bool(ct & _CRIT_WHEN_ADJACENT) and near is True
    if ct & _CRIT_WHEN_ADJACENT and near is None:
        notes.append(f"{t['name']} is helpless: a hit from within 5 ft is a critical hit.")
    mode = "advantage" if adv and not dis else "disadvantage" if dis and not adv else "none"
    return mode, adv + dis, auto_crit, notes


def spend_slot(campaign: str, caster: str, level: int) -> dict:
    e = _entity(campaign, caster)
    slots = e.get("slots", {})
    left = slots.get(str(level), 0)
    if left <= 0:
        raise GameError(f"{e['name']} has no level {level} slots left. The spell cannot be cast at that level.")
    slots[str(level)] = left - 1
    e["slots"] = slots
    _put(campaign, "entity", e["id"], e)
    return {"caster": e["name"], "level": level, "slots_left": slots}


# ----------------------------------------------------------------- combat

def _land(campaign: str, a: dict, t: dict, atk: dict, crit: bool, out: dict,
          halve: bool = False, reduce: int = 0) -> dict:
    dmg = roll_expr(atk["damage"], crit=crit)
    out["damage_roll"] = dmg["detail"]
    amount = dmg["total"]
    if halve:
        amount //= 2
        out["damage_roll"] += f", halved to {amount}"
    if reduce:
        amount = max(0, amount - int(reduce))
        out["damage_roll"] += f", reduced by {int(reduce)} to {amount}"
    out.update(apply_damage(campaign, t["id"], amount, atk.get("type", ""), a["name"], crit=crit))
    if atk.get("rider"):
        out["rider"] = atk["rider"]
    return out


# Reactions a character can use against an attack that has hit them. Recognised by name on any sheet.
# effect: ac_bonus (turns the hit if the bonus is enough), roll_penalty (the player rolls a die that is
# subtracted from the attack roll), disadvantage (the engine rolls again and the lower die stands),
# halve_damage, reduce_damage (the player rolls the reduction).
REACTION_CATALOGUE: list[tuple[str, dict]] = [
    (r"^shield$", {"name": "Shield", "effect": "ac_bonus", "ac_bonus": 5, "until_next_turn": True,
                   "cost": "a 1st-level spell slot (or a free casting, if the sheet has one)"}),
    (r"^cutting words$", {"name": "Cutting Words", "effect": "roll_penalty", "die": "1d6",
                          "resource_like": "bardic inspiration", "cost": "one Bardic Inspiration die"}),
    (r"^lucky$", {"name": "Lucky", "effect": "disadvantage", "uses_reaction": False,
                  "resource_like": "luck", "cost": "one Luck Point"}),
    (r"^uncanny dodge$", {"name": "Uncanny Dodge", "effect": "halve_damage", "cost": "nothing but the reaction"}),
    (r"^defensive duelist$", {"name": "Defensive Duelist", "effect": "ac_bonus", "ac_bonus": "proficiency",
                              "until_next_turn": True, "melee_only": True, "cost": "nothing but the reaction"}),
    (r"^parry$", {"name": "Parry", "effect": "ac_bonus", "ac_bonus": "proficiency", "melee_only": True,
                  "cost": "nothing but the reaction"}),
    (r"^deflect (attacks?|missiles?)$", {"name": "Deflect Attacks", "effect": "reduce_damage", "die": "1d10",
                                           "cost": "nothing but the reaction"}),
    (r"^warding flare$", {"name": "Warding Flare", "effect": "disadvantage", "resource_like": "warding flare",
                          "cost": "one use of Warding Flare"}),
    (r"^silvery barbs$", {"name": "Silvery Barbs", "effect": "disadvantage", "cost": "a 1st-level spell slot"}),
]


def _strings(x: Any) -> list[str]:
    if isinstance(x, str):
        return [x]
    if isinstance(x, dict):
        return [s for k, v in x.items() for s in ([k] if isinstance(v, (dict, str)) and not str(k).isdigit() else []) + _strings(v)]
    if isinstance(x, (list, tuple)):
        return [s for v in x for s in _strings(v)]
    return []


def _recognise_reactions(e: dict) -> list[str]:
    """Find known reactions among a character's features, feats and spells, and put them on the sheet
    in a form the engine can run. Anything already listed by that name is kept as the player set it."""
    have = e.setdefault("reactions", [])
    for r in have:                                    # the earlier, simpler form
        if "effect" not in r and "ac_bonus" in r:
            r["effect"] = "ac_bonus"
    names = {r["name"].lower() for r in have}
    labels = set()
    for text in _strings([e.get(k) for k in ("features", "feats", "spells", "cantrips", "traits", "monster_reactions")]):
        labels.add(re.split(r"[:(\[,–—]| - ", text, maxsplit=1)[0].strip().lower())
    found = []
    die = re.search(r"\bd(6|8|10|12)\b", " ".join(k for k in e.get("resources", {}) if "inspiration" in k.lower())
                    + " " + " ".join(t for t in _strings(e.get("features")) if "inspiration" in t.lower()))
    for pattern, template in REACTION_CATALOGUE:
        if template["name"].lower() in names or not any(re.match(pattern, lab) for lab in labels):
            continue
        r = dict(template)
        like = r.pop("resource_like", None)
        if like:
            key = next((k for k in e.get("resources", {}) if like in k.lower()), None)
            if key:
                r["resource"] = key
        if r["name"] == "Cutting Words" and die:
            r["die"] = f"1d{die.group(1)}"
        if r.get("ac_bonus") == "proficiency":
            r["ac_bonus"] = int(e.get("proficiency_bonus", 2))
        if r["name"] == "Deflect Attacks":
            r["die"] = f"1d10+{_mod(e.get('abilities', {}).get('dex', 10)) + int(e.get('level', 1) or 1)}"
        have.append(r)
        found.append(r["name"])
    if not have:
        e.pop("reactions")
    return found


def _reaction_options(t: dict, atk: dict, st: dict, skip: list[str]) -> list[dict]:
    """Which of the target's reactions could change this hit. st: nat, total, ac, mode."""
    if t["kind"] != "pc" or t["hp"] <= 0 or _conds(t) & _NO_ACTIONS:
        return []
    ranged = str(atk.get("reach", "")).startswith("range")
    out = []
    for r in t.get("reactions", []):
        name, effect = r["name"], r.get("effect", "ac_bonus")
        if name in skip or (r.get("uses_reaction", True) and t.get("reaction_used")):
            continue
        if r.get("melee_only") and ranged:
            continue
        res = t.get("resources", {}).get(r.get("resource", ""))
        if r.get("resource") and (not res or res.get("current", 0) < 1):
            continue
        line = {"name": name, "cost": r.get("cost", "the reaction")}
        if effect == "ac_bonus":
            bonus = int(r.get("ac_bonus", 0))
            if st["nat"] == 20 or st["total"] >= st["ac"] + bonus:
                continue
            line["does"] = f"+{bonus} AC: turns this hit into a miss" + (
                ", and lasts until the start of their next turn" if r.get("until_next_turn") else "")
        elif effect == "roll_penalty":
            need = st["total"] - st["ac"] + 1
            top = _die_max(r.get("die", "1d6"))
            if st["nat"] == 20 or need > top:
                continue
            line["does"] = f"the player rolls {r.get('die', '1d6')} and subtracts it from the attack: {need} or more turns the hit"
            line["needs_roll"] = r.get("die", "1d6")
        elif effect == "disadvantage":
            if st["mode"] == "disadvantage":
                continue
            line["does"] = "the attacker rolls again and the lower die stands"
        elif effect == "halve_damage":
            line["does"] = "the damage from this hit is halved"
        elif effect == "reduce_damage":
            line["does"] = f"the player rolls {r.get('die', '1d10')} and the damage is reduced by that much"
            line["needs_roll"] = r.get("die", "1d10")
        else:
            continue
        if r.get("auto"):
            line["auto"] = True
        out.append(line)
    return out


def _die_max(expr: str) -> int:
    total = 0
    for sign, n, sides, flat in re.findall(r"([+-]?)\s*(?:(\d*)d(\d+)|(\d+))", expr.replace(" ", "")):
        v = int(n or 1) * int(sides) if sides else int(flat)
        total += -v if sign == "-" else v
    return total


def _pause(campaign: str, a: dict, t: dict, atk: dict, st: dict, options: list[dict], out: dict) -> dict:
    _put(campaign, "attack", "pending", {"attacker": a["id"], "target": t["id"], "atk": atk, "state": st,
                                          "roll": out["roll"], "used": st.get("used", [])})
    names = [o["name"] for o in options]
    out.update({"pending": True, "hit": True, "reactions_available": options,
                "instruction": (f"STOP before any damage. Tell the player: {a['name']} hits with a {st['total']}. "
                                f"They may respond with {' or '.join(names)}: say what each would do and cost. "
                                "Ask what they do. Then call resolve_attack with use_reaction set to the name "
                                "they chose (and roll set to their die, if it needs one), or empty to take "
                                "the hit. If you do not have resolve_attack, call creature_attack again with "
                                "attack_name 'RESOLVE' (take the hit), 'RESOLVE Shield', or 'RESOLVE Cutting "
                                "Words 5' (name, then their die).")})
    return out


def _finish(campaign: str, a: dict, t: dict, atk: dict, st: dict, out: dict,
            halve: bool = False, reduce: int = 0) -> dict:
    hit = st["nat"] == 20 or (st["nat"] != 1 and st["total"] >= st["ac"])
    out.update({"hit": hit, "critical": bool(hit and st.get("crit"))})
    if hit:
        _land(campaign, a, t, atk, out["critical"], out, halve=halve, reduce=reduce)
    else:
        out["target"] = _public(_entity(campaign, t["id"]))
    _log(campaign, "attack", f"{a['name']} {atk['name']} vs {t['name']}: {out['roll']} {'HIT' if hit else 'miss'}"
         + (f" (after {', '.join(st.get('used', []))})" if st.get("used") else ""))
    out["instruction"] = ("Report this result as rolled, including the total to hit when the target is the "
                          "player. Do not soften, reroll or reinterpret it.")
    return out


def resolve_attack(campaign: str, use_reaction: str = "", roll: int = 0) -> dict:
    """Finish an attack that was paused so the player could decide on a reaction. roll: the player's
    die, for reactions that need one."""
    p = _get(campaign, "attack", "pending")
    if not p:
        raise GameError("No attack is waiting on the player.")
    a, t = _entity(campaign, p["attacker"]), _entity(campaign, p["target"])
    atk, st = p["atk"], p["state"]
    out: dict[str, Any] = {"attacker": a["name"], "attack": atk["name"], "roll": p["roll"]}
    if not use_reaction:
        _put(campaign, "attack", "pending", None)
        return _finish(campaign, a, t, atk, st, out)
    m = re.match(r"^(.*?)[\s:]+(\d+)$", use_reaction.strip())       # 'Cutting Words 5'
    if m and not roll:
        use_reaction, roll = m.group(1), int(m.group(2))
    r = next((x for x in t.get("reactions", []) if x["name"].lower() == use_reaction.strip().lower()), None)
    offered = {o["name"]: o for o in _reaction_options(t, atk, st, st.get("used", []))}
    if r is None or r["name"] not in offered:
        raise GameError(f"'{use_reaction}' cannot be used on this attack. Available: "
                        f"{', '.join(offered) or 'nothing'}. Call resolve_attack with one of those, or empty.")
    if offered[r["name"]].get("needs_roll") and int(roll) < 1:
        raise GameError(f"{r['name']} needs the player's roll of {offered[r['name']]['needs_roll']}. Ask for "
                        "it, then call again with roll set.")
    _put(campaign, "attack", "pending", None)
    effect = r.get("effect", "ac_bonus")
    st.setdefault("used", []).append(r["name"])
    out["reaction"] = r["name"]
    if r.get("uses_reaction", True):
        t["reaction_used"] = True
    if r.get("resource"):
        res = t["resources"][r["resource"]]
        res["current"] -= 1
        out["spent"] = f"1 {r['resource']} ({res['current']} left)"
    elif not str(r.get("cost", "")).startswith("nothing"):
        out["spend"] = f"Now spend its cost: {r.get('cost', 'the reaction')}. Use spend_slot or use_resource."
    halve, reduce = False, 0
    if effect == "ac_bonus":
        st["ac"] += int(r.get("ac_bonus", 0))
        if r.get("until_next_turn"):
            t["ac_until_turn"] = t.get("ac_until_turn", 0) + int(r.get("ac_bonus", 0))
            out["lasts"] = f"{t['name']} keeps +{r['ac_bonus']} AC until the start of their next turn."
    elif effect == "roll_penalty":
        st["total"] -= int(roll)
        out["roll"] += f", minus {int(roll)} ({r['name']}) = {st['total']}"
    elif effect == "disadvantage":
        second = _rng.randint(1, 20)
        low = min(st["nat"], second)
        st["total"] += low - st["nat"]
        st["crit"] = st.get("crit") and low == 20
        out["roll"] += f"; rolled again for {r['name']}: {second}. The lower die, {low}, stands: {st['total']}"
        st["nat"], st["mode"] = low, "disadvantage"
    elif effect == "halve_damage":
        halve = True
    elif effect == "reduce_damage":
        reduce = int(roll)
    _put(campaign, "entity", t["id"], t)
    still_hit = st["nat"] == 20 or (st["nat"] != 1 and st["total"] >= st["ac"])
    if still_hit and not halve and not reduce:
        more = [o for o in _reaction_options(t, atk, st, st["used"]) if not o.get("auto")]
        if more:
            out["note"] = f"It still hits after {r['name']}."
            return _pause(campaign, a, t, atk, st, more, out)
    return _finish(campaign, a, t, atk, st, out, halve=halve, reduce=reduce)


def creature_attack(campaign: str, attacker: str, target: str, attack_name: str = "",
                    advantage: str = "none") -> dict:
    """The engine rolls a non-player attack and applies the damage. The Narrator only reports it."""
    if attack_name.upper().startswith("RESOLVE"):
        return resolve_attack(campaign, attack_name[7:].strip(" :"))
    attack_name = attack_name.strip()
    earlier = None
    if _get(campaign, "attack", "pending"):
        earlier = resolve_attack(campaign)
    a, t = _entity(campaign, attacker), _entity(campaign, target)
    if a["kind"] == "pc":
        raise GameError("The player rolls their own attacks. Use player_attack with the numbers they report.")
    if a.get("dead") or a["hp"] <= 0:
        raise GameError(f"{a['name']} is dead or down and cannot attack.")
    if not a["attacks"]:
        raise GameError(f"{a['name']} has no attacks on its sheet. Add them with save_character first.")
    helpless = sorted(_conds(a) & _NO_ACTIONS)
    if helpless:
        raise GameError(f"{a['name']} is {helpless[0]} and cannot act this turn.")
    atk = next((x for x in a["attacks"] if x["name"].lower() == attack_name.lower()), a["attacks"][0])
    mode, why, auto_crit, notes = _attack_mode(campaign, a, t, advantage)
    nat, detail = _d20(mode)
    tired = 2 * _exhaustion(a)
    total = nat + int(atk.get("to_hit", 0)) - tired
    cover, cover_why = _cover(campaign, a, t)
    ac = t["ac"] + cover + int(t.get("ac_until_turn", 0))
    hit = nat == 20 or (nat != 1 and total >= ac)
    crit = nat == 20 or (hit and auto_crit)
    out: dict[str, Any] = {
        "attacker": a["name"], "attack": atk["name"],
        "roll": f"{detail} + {atk.get('to_hit', 0)}" + (f" - {tired} exhaustion" if tired else "") + f" = {total}",
        "hit": hit, "critical": crit,
    }
    if cover:
        out["cover"] = f"{t['name']} has {cover_why}."
    if t.get("ac_until_turn"):
        out["warded"] = f"{t['name']} has +{t['ac_until_turn']} AC until the start of their next turn."
    if why:
        out["rolled_with"] = f"{mode if mode != 'none' else 'a straight roll (advantage and disadvantage cancel)'}: " + "; ".join(why)
    if notes:
        out["check"] = notes
    if crit and nat != 20:
        out["critical_because"] = f"{t['name']} is helpless and the attacker is within 5 ft."
    if earlier:
        out["earlier_attack_applied"] = earlier
    if t["kind"] == "pc":
        out["tell_player"] = f"{a['name']} rolls {total} to hit."
    if a["kind"] == "ally" and nat in (1, 20):
        out["worth_remembering"] = COMPANION_DICE[nat]
    st = {"nat": nat, "total": total, "ac": ac, "mode": mode, "crit": crit, "used": []}
    if hit:
        options = _reaction_options(t, atk, st, [])
        auto = next((o for o in options if o.get("auto") and not o.get("needs_roll")), None)
        if auto:                                         # a standing order from the player
            _put(campaign, "attack", "pending", {"attacker": a["id"], "target": t["id"], "atk": atk,
                                                  "state": st, "roll": out["roll"], "used": []})
            done = resolve_attack(campaign, auto["name"])
            done["standing_order"] = f"{auto['name']} was used automatically, as the player asked."
            return {**out, **done}
        if options:
            return _pause(campaign, a, t, atk, st, options, out)
    return _finish(campaign, a, t, atk, st, out)


def player_attack(campaign: str, attacker: str, target: str, attack_total: int,
                  natural_roll: int, damage: int, damage_type: str = "") -> dict:
    """The player rolled. The engine checks it against the target's AC and applies the damage."""
    a, t = _entity(campaign, attacker), _entity(campaign, target)
    crit = natural_roll == 20
    cover, cover_why = _cover(campaign, a, t)
    hit = crit or (natural_roll != 1 and attack_total >= t["ac"] + cover)
    out: dict[str, Any] = {"attacker": a["name"], "hit": hit, "critical": crit}
    if cover:
        out["cover"] = f"{t['name']} has {cover_why}."
    mode, why, auto_crit, notes = _attack_mode(campaign, a, t)
    if hit:
        out.update(apply_damage(campaign, t["id"], damage, damage_type, a["name"], crit=crit))
        if crit:
            out["note_crit"] = "Natural 20. Make sure the damage the player reported used doubled dice."
        elif auto_crit:
            out["note_crit"] = (f"{t['name']} is helpless and within 5 ft, so this hit is a critical. Ask the "
                                "player to roll the damage dice again and add that with apply_damage.")
    else:
        out["target"] = _public(t)
    if why and mode != "none":
        out["should_have_rolled_with"] = f"{mode}: " + "; ".join(why)
    if notes:
        out["check"] = notes
    return out


def saving_throw(campaign: str, who: str, ability: str, dc: int,
                 player_total: int | None = None, advantage: str = "none",
                 ends_condition: str = "") -> dict:
    """A saving throw. ends_condition: a condition on this creature that a success removes."""
    e = _entity(campaign, who)
    ab = ability.lower()[:3]

    def done(out: dict) -> dict:
        if ends_condition:
            if out["success"] and _drop_condition(e, ends_condition):
                _put(campaign, "entity", e["id"], e)
                out["ended"] = ends_condition
            elif not out["success"]:
                out["still"] = ends_condition
            out["target"] = _public(e)
        _log(campaign, "save", f"{e['name']} {ability} save DC {dc}: {out.get('total', 'fails')} "
                               f"{'success' if out['success'] else 'failure'}")
        return out

    if ab in ("str", "dex") and _conds(e) & _FAILS_STR_DEX:
        state = sorted(_conds(e) & _FAILS_STR_DEX)[0]
        return done({"who": e["name"], "dc": dc, "success": False,
                     "note": f"{e['name']} is {state} and fails this save without a roll."})
    notes = []
    if ab == "dex" and "restrained" in _conds(e):
        if advantage == "none":
            advantage = "disadvantage"
        notes.append(f"{e['name']} is restrained: disadvantage on Dexterity saves.")
    if e["kind"] == "pc":
        if player_total is None:
            raise GameError("Ask the player to roll this save, then call again with player_total."
                            + (" " + notes[0] if notes else "")
                            + (f" Exhaustion: -{2 * _exhaustion(e)} on the roll." if _exhaustion(e) else ""))
        out = {"who": e["name"], "total": player_total, "dc": dc, "success": player_total >= dc}
        if notes:
            out["check"] = notes
        return done(out)
    nat, detail = _d20(advantage)
    bonus = int(e.get("saves", {}).get(ab, 0)) - 2 * _exhaustion(e)
    total = nat + bonus
    out = {"who": e["name"], "roll": f"{detail} + {bonus} = {total}", "total": total, "dc": dc,
           "success": total >= dc}
    if notes:
        out["check"] = notes
    return done(out)


def death_save(campaign: str, pc: str, natural_roll: int) -> dict:
    e = _entity(campaign, pc)
    if e["kind"] not in ("pc", "ally") or e["hp"] > 0 or e.get("dead") or e.get("stable"):
        raise GameError(f"{e['name']} is not making death saves right now.")
    d = e.setdefault("death", {"successes": 0, "failures": 0})
    events = []
    if natural_roll == 20:
        e["hp"], e["death"] = 1, {"successes": 0, "failures": 0}
        _drop_condition(e, "unconscious")
        events.append("Natural 20: back on their feet with 1 HP.")
    elif natural_roll == 1:
        d["failures"] += 2
    elif natural_roll >= 10:
        d["successes"] += 1
    else:
        d["failures"] += 1
    if e["hp"] <= 0:
        if d["failures"] >= 3:
            e["dead"] = True
            events.append(f"Third failure: {e['name']} dies. This is final unless the fiction provides a real way back.")
        elif d["successes"] >= 3:
            e["stable"] = True
            events.append("Third success: stable at 0 HP, still unconscious.")
    _put(campaign, "entity", e["id"], e)
    _log(campaign, "death-save", f"{e['name']} rolls {natural_roll}: {e['death']} {' '.join(events)}")
    return {"pc": _public(e), "roll": natural_roll, "death_saves": e["death"], "events": events}


def start_combat(campaign: str, combatants: list[str], player_initiatives: dict[str, int]) -> dict:
    """Engine rolls initiative for everyone the player does not control."""
    pinit = {_slug(k): v for k, v in player_initiatives.items()}
    order = []
    for name in combatants:
        e = _entity(campaign, name)
        if e["id"] in pinit:
            init = pinit[e["id"]]
        elif e["kind"] == "pc":
            raise GameError(f"Ask the player for {e['name']}'s initiative roll and pass it in player_initiatives.")
        else:
            init = _rng.randint(1, 20) + int(e.get("init", 0))
        order.append({"id": e["id"], "name": e["name"], "init": init, "tiebreak": int(e.get("init", 0))})
    order.sort(key=lambda x: (-x["init"], -x["tiebreak"]))
    state = {"active": True, "round": 1, "turn": 0, "order": order}
    _put(campaign, "combat", "combat", state)
    _log(campaign, "combat", "Combat begins: " + ", ".join(f"{o['name']} {o['init']}" for o in order))
    out = {"round": 1, "order": [{"name": o["name"], "init": o["init"]} for o in order],
           "now_acting": order[0]["name"]}
    first = _turn_block(campaign, _entity(campaign, order[0]["id"]), state, {})
    first.pop("map", None)                             # the map for this fight is not laid out yet
    first.pop("draw_grid", None)
    out["first_turn"] = first
    out["next"] = ("Call set_battle_map now to lay out the fight; it returns the grid. Then run the first "
                   "turn as first_turn says" + (": show the grid and ask the player what they do."
                                                  if first.get("now_acting", {}).get("kind") == "pc" else "."))
    return out


def next_turn(campaign: str) -> dict:
    s = _get(campaign, "combat", "combat")
    if not s or not s["active"]:
        raise GameError("No combat is running. Call start_combat first.")
    leaving = _entity(campaign, s["order"][s["turn"]]["id"])
    ended = [] if leaving.get("dead") else _end_of_turn(campaign, leaving)
    for _ in range(len(s["order"]) + 1):
        s["turn"] += 1
        if s["turn"] >= len(s["order"]):
            s["turn"], s["round"] = 0, s["round"] + 1
        e = _entity(campaign, s["order"][s["turn"]]["id"])
        if e.get("dead"):
            continue
        if e["hp"] > 0 or e["kind"] == "pc" or (e["kind"] == "ally" and not e.get("stable")):
            break
    _put(campaign, "combat", "combat", s)
    if e.get("reaction_used") or e.get("ac_until_turn"):
        e["reaction_used"] = False
        e.pop("ac_until_turn", None)
        _put(campaign, "entity", e["id"], e)
    out: dict[str, Any] = {"round": s["round"], "now_acting": _public(e)}
    if ended:
        out["end_of_last_turn"] = ended
    return _turn_block(campaign, e, s, out)


def _turn_block(campaign: str, e: dict, s: dict, out: dict) -> dict:
    """What the Narrator needs to run this combatant's turn."""
    out.setdefault("now_acting", _public(e))
    if e["conditions"]:
        out["conditions_now"] = [_condition_line(e, c) for c in e["conditions"]]
    cannot = sorted(_conds(e) & _NO_ACTIONS)
    if e["kind"] == "pc" and _get(campaign, "map", "map"):
        out["map"] = {k: v for k, v in battle_map(campaign)["map"].items() if k != "svg"}
        out["draw_grid"] = ("It is the player's turn. First report every turn taken since their last one, a "
                            "line each, two for a companion. Then call map_view so the engine shows them the map (see "
                            "map.how_to_show). Then ask what they do.")
    if e["kind"] == "pc":
        notes = _turn_notes(campaign, e, s)
        if notes:
            out["tell_player_before_they_roll"] = notes
    if e["kind"] == "pc" and e["hp"] <= 0 and not e.get("stable"):
        out["instruction"] = "The player rolls a death save now. Call death_save with the natural roll."
    elif e["kind"] == "pc" and cannot and e["hp"] > 0:
        out["instruction"] = (f"The character is {cannot[0]} and cannot act. Say so, describe what they "
                              "perceive, then call next_turn. Any save to end it comes at the end of this turn.")
    elif e["kind"] == "ally" and e["hp"] <= 0:
        out["death_save"] = death_save(campaign, e["id"], _rng.randint(1, 20))
        out["now_acting"] = out["death_save"]["pc"]
        out["instruction"] = ("This companion is dying. The engine has rolled their death save: report it in "
                              "one line, exactly, then call next_turn.")
    elif e["kind"] != "pc" and cannot:
        out["instruction"] = (f"{e['name']} is {cannot[0]} and loses this turn. One line, then call next_turn.")
    elif e["kind"] == "ally":
        out["attacks_available"] = [a["name"] for a in e["attacks"]]
        out["instruction"] = ("This is a companion, and you play them as a friend at the table would. Load their "
                              "card if you have not. They act on what they want and fear, not on what is best for "
                              "the player, and they do not wait to be told. Resolve attacks with creature_attack. "
                              "Two lines of narration: what the dice did, then something only they would do or "
                              "shout.")
        out["if_their_card_suggests_nothing"] = _rng.choice(FIGHT_BUSINESS)
    else:
        out["attacks_available"] = [a["name"] for a in e["attacks"]]
        if e.get("multiattack"):
            out["routine"] = e["multiattack"]
        extras = [x["name"] for key in ("other_actions", "bonus_actions", "legendary_actions") for x in e.get(key, [])]
        if extras:
            out["also_on_its_sheet"] = extras
        out["instruction"] = ("Decide what this creature does from its own goals, then resolve attacks with "
                              "creature_attack. Enemies fight to win and target whoever it makes sense to target.")
    return out


def _turn_notes(campaign: str, pc: dict, s: dict) -> list[str]:
    """What the player needs to know before rolling this turn: how conditions change their dice."""
    notes = []
    mine = _conds(pc)
    for c in sorted(mine & _OWN_ATTACKS_DISADV):
        notes.append(f"{pc['name']} is {c}: disadvantage on attack rolls"
                     + (" and ability checks." if c in ("poisoned", "frightened") else "."))
    if "invisible" in mine:
        notes.append(f"{pc['name']} is invisible: advantage on attack rolls.")
    if _exhaustion(pc):
        notes.append(f"Exhaustion {_exhaustion(pc)}: -{2 * _exhaustion(pc)} on every d20 roll.")
    for o in s["order"]:
        t = _entity(campaign, o["id"])
        if t["id"] == pc["id"] or t.get("dead") or t["hp"] <= 0:
            continue
        mode, why, crit, extra = _attack_mode(campaign, pc, t)
        theirs = [w for w in why if w.startswith(t["name"])]
        if theirs and mode != "none":
            notes.append(f"Attacks on {t['name']} are rolled with {mode} ({'; '.join(theirs)}).")
        elif theirs:
            notes.append(f"Attacks on {t['name']}: advantage and disadvantage cancel ({'; '.join(why)}).")
        notes += [x for x in extra if x.startswith(t["name"])]
    return notes


def end_combat(campaign: str) -> dict:
    s = _get(campaign, "combat", "combat") or {"order": []}
    s["active"] = False
    _put(campaign, "combat", "combat", s)
    survivors = [_public(_entity(campaign, o["id"])) for o in s["order"]]
    advance = advance_time(campaign, 0.1, "combat")
    return {"combat_over": True, "combatants": survivors, **advance}


# ------------------------------------------------------------ battle map

def set_battle_map(campaign: str, width: int, height: int, features: list[dict],
                   positions: dict[str, list[int]]) -> dict:
    """Lay out the fight on a grid of 5 ft squares. x counts east from 0, y counts south from 0."""
    if not (3 <= width <= 30 and 3 <= height <= 30):
        raise GameError("Keep the grid between 3 and 30 squares each way.")
    m = {"width": width, "height": height, "features": features, "positions": {}}
    for name, xy in positions.items():
        e = _entity(campaign, name)
        m["positions"][e["id"]] = list(_fits(m, _square(m, xy), _span(e, m)))
    old = _get(campaign, "map", "map") or {}
    if old.get("art") and (old.get("width"), old.get("height"), old.get("features")) == (width, height, features):
        m["art"] = old["art"]                              # the same room laid out again keeps its painting
    _put(campaign, "map", "map", m)
    _share_portraits(campaign, list(m["positions"]))      # a newcomer of a kind already painted
    out = battle_map(campaign)
    if _can_paint():
        if "art" not in m:
            out["paint"] = ("This map can be painted. Call map_art with `scene`, one line on what the place "
                            "looks like, before you call map_view. If you have no map_art tool, call "
                            "open_sealed with the key: call: map_art {\"scene\": \"<the line>\"}")
        plain = _unpainted(campaign, list(m["positions"]))
        if plain:
            out["portraits"] = _portrait_offer(plain)
    return out


def _square(m: dict, xy: list[int]) -> list[int]:
    if len(xy) != 2 or not (0 <= xy[0] < m["width"] and 0 <= xy[1] < m["height"]):
        raise GameError(f"Square {xy} is off the {m['width']}x{m['height']} grid.")
    return [int(xy[0]), int(xy[1])]


def _col(x: int) -> str:
    """A column's letters, as a spreadsheet has them: A to Z, then AA to AZ, BA to BZ and on."""
    return chr(65 + x) if x < 26 else chr(64 + x // 26) + chr(65 + x % 26)


def _label(x: int, y: int) -> str:
    """Chess-style square name: column letter, then row number from 1 at the top."""
    return f"{_col(x)}{y + 1}"


# A creature bigger than Medium fills a block of squares, and the map knows all of them: it is drawn that
# size, and distance, cover and areas of effect are worked out from every square it fills. Its place on the
# map is kept as its top-left square.
_SPANS = {"large": 2, "huge": 3, "gargantuan": 4}


def _size_span(e: dict | None) -> int:
    """How many squares across a creature is by the rules: Large 2, Huge 3, Gargantuan 4, anything else 1."""
    return _SPANS.get((str((e or {}).get("size") or "").lower().split() or [""])[0], 1)


def _span(e: dict | None, m: dict) -> int:
    """The same, but never wider than the map it stands on."""
    return max(1, min(_size_span(e), m["width"], m["height"]))


def _fits(m: dict, xy: list[int], span: int) -> tuple[int, int]:
    """The top-left square of a creature `span` squares across that was put on `xy`: moved in from the east
    and south edges if part of it would otherwise hang off the map."""
    return max(0, min(int(xy[0]), m["width"] - span)), max(0, min(int(xy[1]), m["height"] - span))


def _space(campaign: str, m: dict, id: str) -> tuple[int, int, int] | None:
    """Where a token stands: x and y of its top-left square, and how many squares across it is. None if it
    is not on the map."""
    xy = m["positions"].get(id)
    if xy is None:
        return None
    span = _span(_get(campaign, "entity", id), m)
    return (*_fits(m, xy, span), span)


def _squares(sp: tuple[int, int, int]) -> list[tuple[int, int]]:
    """Every square a space covers."""
    return [(sp[0] + i, sp[1] + j) for j in range(sp[2]) for i in range(sp[2])]


def _gap(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    """Squares from one space to another, edge to edge: 0 if they overlap, 1 if they touch, corners included."""
    dx = max(b[0] - (a[0] + a[2] - 1), a[0] - (b[0] + b[2] - 1), 0)
    dy = max(b[1] - (a[1] + a[2] - 1), a[1] - (b[1] + b[2] - 1), 0)
    return max(dx, dy)


def _block(sp: tuple[int, int, int]) -> str:
    """The squares a space covers, as a range such as G1-H2."""
    return f"{_label(sp[0], sp[1])}-{_label(sp[0] + sp[2] - 1, sp[1] + sp[2] - 1)}"


def move_token(campaign: str, name: str, x: int, y: int) -> dict:
    m = _get(campaign, "map", "map")
    if m is None:
        raise GameError("No battle map yet. Call set_battle_map first.")
    e = _entity(campaign, name)
    old = m["positions"].get(e["id"])
    asked, span = _square(m, [x, y]), _span(e, m)
    at = list(_fits(m, asked, span))                       # all of a big creature stays on the map
    m["positions"][e["id"]] = at
    _put(campaign, "map", "map", m)
    feet = None if old is None else 5 * max(abs(old[0] - at[0]), abs(old[1] - at[1]))
    out: dict[str, Any] = {"moved": e["name"], "to": at, "square": _label(*at), "distance_feet": feet}
    if span > 1:
        out["fills"] = _block((at[0], at[1], span))
        if at != asked:
            out["note"] = (f"{e['name']} is {span} squares across, so its top-left square is {_label(*at)}, not "
                           f"{_label(*asked)}: that keeps all of it on the map.")
    if old is None:                                        # someone joining the fight
        _share_portraits(campaign, [e["id"]])
        if _can_paint() and _unpainted(campaign, [e["id"]]):
            out["portraits"] = _portrait_offer([e["name"]])
    return out


_FEATURE_STYLE = {  # kind: (fill, stroke, text, text-grid mark)
    "cover": ("#D3D1C7", "#5F5E5A", "#2C2C2A", "#"),
    "wall": ("#B4B2A9", "#444441", "#2C2C2A", "X"),
    "hazard": ("#FAC775", "#854F0B", "#412402", "!"),
    "exit": ("#C0DD97", "#3B6D11", "#173404", ">"),
    "other": ("#CECBF6", "#534AB7", "#26215C", "+"),
}
_TOKEN_STYLE = {"pc": ("#9FE1CB", "#085041", "#04342C"), "ally": ("#B5D4F4", "#0C447C", "#042C53"),
                "npc": ("#F1EFE8", "#444441", "#2C2C2A")}  # bystanders and unknowns; enemies are "creature"
_ENEMY_STYLE = ("#F5C4B3", "#712B13", "#4A1B0C")


def _xml(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _codes(tokens: list[dict]) -> None:
    """Give each token a short code: its initial, numbered where several share one."""
    by: dict[str, list[dict]] = {}
    for t in tokens:
        by.setdefault(t["name"][:1].upper() or "?", []).append(t)
    for letter, group in by.items():
        group.sort(key=lambda t: (t["kind"] != "pc", t["name"]))
        for n, t in enumerate(group, 1):
            t["code"] = letter if len(group) == 1 or (n == 1 and t["kind"] == "pc") else f"{letter}{n}"


_TITLES = {"maitre", "maître", "master", "mistress", "lord", "lady", "sir", "dame", "captain", "capt", "doctor",
           "dr", "father", "mother", "sister", "brother", "madame", "monsieur", "mademoiselle", "count", "countess",
           "baron", "baroness", "duke", "duchess", "prince", "princess", "king", "queen", "inspector", "professor"}


def _map_labels(tokens: list[dict]) -> None:
    """Give each token a short name to print on it, one or two lines: a person's name without a title
    ("Maitre Tissandier" -> Tissandier), and for a numbered group the word that tells them apart plus the
    letter ("Tin Swordsman A" -> Swordsman / A). A group whose names differ only by the letter keeps its
    last word ("Crypt Ghoul A" -> Ghoul / A), and a described thing loses its article ("The Bone Warden" ->
    Bone / Warden, or its last word when those are long). An entity's own map_label wins."""
    def bare(name: str) -> tuple[list[str], bool]:
        """A name's words without a leading article, and whether it had one. The article comes off first:
        "The Bone Warden" and "The Grave Colossus" share nothing but "The", and are not two of a kind."""
        ws = name.replace(",", " ").split() or ["?"]
        the = len(ws) > 1 and ws[0].lower() in ("the", "a", "an")
        return (ws[1:] if the else ws), the

    words = {id(t): bare(t["name"]) for t in tokens}
    for t in tokens:
        if t.get("map_label"):
            t["label"] = str(t["map_label"]).split("\n")[:2]
            t["line"] = " ".join(t["label"])
            continue
        ws, article = words[id(t)]
        others = [words[id(o)][0] for o in tokens if o is not t and words[id(o)][0][0].lower() == ws[0].lower()]
        if others:  # drop the words every token of this kind shares ("Tin")
            n = 0
            while n < len(ws) - 1 and all(len(o) > n and o[n].lower() == ws[n].lower() for o in others):
                n += 1
            if n and len(ws) - n == 1 and (len(ws[-1]) <= 2 or ws[-1].isdigit()):
                n -= 1  # "Crypt Ghoul A" and "B" share every word: keep the last one, Ghoul / A, not a bare letter
            ws = ws[n:]
        while len(ws) > 1 and ws[0].lower().rstrip(".") in _TITLES:
            ws = ws[1:]
        tag = ws[-1] if len(ws) > 1 and (len(ws[-1]) <= 2 or ws[-1].isdigit()) else ""
        main = ws[0] if not tag else ws[-2]
        if article and not tag:  # a thing described, not a person: "The Bone Warden" -> Bone / Warden
            if len(ws) == 2 and max(len(w) for w in ws) <= 8:
                t["label"], t["line"] = list(ws), " ".join(ws)
                continue
            main = ws[-1]
        t["line"] = main + (" " + tag if tag else "")   # on one line, as the band under a portrait shows it
        if "-" in main and not tag and len(main) > 7:  # Gros-Louis -> Gros- / Louis
            a, b = main.split("-", 1)
            t["label"] = [a + "-", b]
        elif not tag and 7 < len(main) <= 13:  # Seraphine -> Sera- / phine: whole name, bigger type
            cut = (len(main) + 1) // 2
            t["label"] = [main[:cut] + "-", main[cut:]]
        else:
            t["label"] = [main] + ([tag] if tag else [])


def _text_grid(w: int, h: int, feats: list[dict], tokens: list[dict]) -> str:
    cells = [[" . " for _ in range(w)] for _ in range(h)]
    for f in feats:
        mark = _FEATURE_STYLE.get(f.get("kind", "other"), _FEATURE_STYLE["other"])[3]
        for yy in range(f["y"], min(h, f["y"] + f.get("h", 1))):
            for xx in range(f["x"], min(w, f["x"] + f.get("w", 1))):
                cells[yy][xx] = f" {mark} "
    for t in sorted(tokens, key=lambda t: -t.get("span", 1)):     # big ones first, so a rider shows on its mount
        for yy in range(t["y"], min(h, t["y"] + t.get("span", 1))):
            for xx in range(t["x"], min(w, t["x"] + t.get("span", 1))):
                cells[yy][xx] = f"{t['code']:^3}"
    head = "    " + "".join(f"{_col(x):^3}" for x in range(w))
    return "\n".join([head] + [f"{y + 1:>3} " + "".join(row) for y, row in enumerate(cells)])


def _wrap_label(name: str, width: int, rows: int) -> list[str]:
    """Fit a feature's name into its box: whole words on up to `rows` lines, an ellipsis if it runs over."""
    lines: list[str] = []
    words = name.split()
    while words and len(lines) < rows:
        line = words.pop(0)
        while words and len(line) + 1 + len(words[0]) <= width:
            line += " " + words.pop(0)
        lines.append(line if len(line) <= width else line[: width - 1] + "…")
    if words and lines:
        lines[-1] = lines[-1][: width - 1].rstrip() + "…"
    return lines


def _svg_grid(w: int, h: int, feats: list[dict], tokens: list[dict], legend: list[str], art: str = "") -> str:
    c = max(18, min(44, 600 // w))
    left, top = (680 - w * c) // 2 + 8, 30
    lines, line = [], ""
    for item in legend:
        if len(line) + len(item) > 88:
            lines.append(line)
            line = ""
        line = f"{line}  ·  {item}" if line else item
    lines.append(line)
    height = top + h * c + 24 + 18 * len(lines)
    o = [f'<svg width="100%" viewBox="0 0 680 {height}" role="img" xmlns="http://www.w3.org/2000/svg" '
         f'font-family="sans-serif"><title>Battle grid</title><desc>{_xml("; ".join(legend))}</desc>']
    if art:
        o.append(f'<image href="{_xml(art)}" x="{left}" y="{top}" width="{w * c}" height="{h * c}" '
                 f'preserveAspectRatio="xMidYMid slice"/>')
    if art and feats:
        o.append('<g class="feats">')                    # the card hides these unless the player asks for them
    for f in feats:
        fill, stroke, ink, _ = _FEATURE_STYLE.get(f.get("kind", "other"), _FEATURE_STYLE["other"])
        fw, fh = f.get("w", 1) * c, f.get("h", 1) * c
        fx, fy = left + f["x"] * c, top + f["y"] * c
        dash = ' stroke-dasharray="5 3"' if f.get("kind") == "hazard" else ""
        label = _wrap_label(str(f.get("name", "")), max(3, fw // 6), max(1, min(3, fh // 13)))
        if art:
            # Over a painting: an outline only, so the painting shows through, in the feature's light colour
            # on a dark edge so it reads on light and dark floors alike. The name sits on a small dark tag
            # at the top of the outline, leaving the middle of the painted object clear.
            o.append(f'<rect x="{fx + 1}" y="{fy + 1}" width="{fw - 2}" height="{fh - 2}" rx="3" fill="none" '
                     f'stroke="#1F1E1C" stroke-opacity="0.6" stroke-width="3.5"{dash}/>')
            o.append(f'<rect x="{fx + 1}" y="{fy + 1}" width="{fw - 2}" height="{fh - 2}" rx="3" fill="none" '
                     f'stroke="{fill}" stroke-width="1.5"{dash}/>')
            if label:
                tw = min(fw - 4, max(len(s) for s in label) * 6.2 + 10)
                th = 12 * len(label) + 5
                tx, top_y = fx + fw / 2 - tw / 2, fy + 3
                o.append(f'<rect x="{tx:.1f}" y="{top_y}" width="{tw:.1f}" height="{th}" rx="3" fill="#1F1E1C" '
                         f'fill-opacity="0.78"/>')
                for i, text in enumerate(label):
                    o.append(f'<text x="{fx + fw / 2}" y="{top_y + 8.5 + i * 12}" font-size="11" fill="#FFFFFF" '
                             f'text-anchor="middle" dominant-baseline="central">{_xml(text)}</text>')
            continue
        o.append(f'<rect x="{fx}" y="{fy}" width="{fw}" height="{fh}" rx="3" fill="{fill}" stroke="{stroke}"'
                 f'{dash}/>')
        for i, text in enumerate(label):
            ty = fy + fh / 2 + (i - (len(label) - 1) / 2) * 12
            o.append(f'<text x="{fx + fw / 2}" y="{ty}" font-size="11" fill="{ink}" text-anchor="middle" '
                     f'dominant-baseline="central">{_xml(text)}</text>')
    if art and feats:
        o.append("</g>")
    for x in range(w + 1):
        o.append(f'<line x1="{left + x * c}" y1="{top}" x2="{left + x * c}" y2="{top + h * c}" stroke="#888780" stroke-width="0.5"/>')
    for y in range(h + 1):
        o.append(f'<line x1="{left}" y1="{top + y * c}" x2="{left + w * c}" y2="{top + y * c}" stroke="#888780" stroke-width="0.5"/>')
    for x in range(w):
        o.append(f'<text x="{left + x * c + c / 2}" y="{top - 10}" font-size="12" fill="#888780" text-anchor="middle">{_col(x)}</text>')
    for y in range(h):
        o.append(f'<text x="{left - 8}" y="{top + y * c + c / 2}" font-size="12" fill="#888780" text-anchor="end" '
                 f'dominant-baseline="central">{y + 1}</text>')
    # A token covers every square its creature fills. The big ones are drawn first, so that anything standing
    # on one of their squares (a rider, say) is drawn on top of them and not hidden.
    for k, t in enumerate(sorted(tokens, key=lambda t: -t.get("span", 1))):
        fill, stroke, ink = _TOKEN_STYLE.get(t["kind"], _ENEMY_STYLE)
        span = t.get("span", 1)
        cx, cy = left + t["x"] * c + span * c / 2, top + t["y"] * c + span * c / 2
        extra = ' stroke-dasharray="3 2"' if t["status"] in ("down and dying",) else ""
        side = span * c - 4
        larger = 2 * max(0, span - 2)                      # a little more type on a token three or four squares wide
        if t.get("art"):  # a painted portrait fills the token: a border in its side's colour, its name on a band
            x0, y0, rx = cx - side / 2, cy - side / 2, side / 4
            words = t.get("line") or " ".join(t.get("label") or [t["code"]])
            size = max(7.0, min(11.0 + larger, (side + 10) / (0.56 * max(3, len(words)))))
            wide, tall = min(side + 12, len(words) * size * 0.56 + 8), size + 4
            o.append(f'<clipPath id="tk{k}"><rect x="{x0}" y="{y0}" width="{side}" height="{side}" rx="{rx:.1f}"/>'
                     f'</clipPath><image href="{_xml(t["art"])}" x="{x0}" y="{y0}" width="{side}" height="{side}" '
                     f'preserveAspectRatio="xMidYMid slice" clip-path="url(#tk{k})"/>')
            edge = (3 if t["kind"] == "pc" else 2) + (1 if span > 1 else 0)   # a pixel more on anything large or larger
            o.append(f'<rect class="token" x="{x0}" y="{y0}" width="{side}" height="{side}" rx="{rx:.1f}" fill="none" '
                     f'stroke="{fill}" stroke-width="{edge}"{extra}/>')
            o.append(f'<rect x="{cx - wide / 2:.1f}" y="{y0 + side - tall + 3:.1f}" width="{wide:.1f}" '
                     f'height="{tall:.1f}" rx="3" fill="#1F1E1D" fill-opacity="0.85"/>')
            o.append(f'<text x="{cx}" y="{y0 + side - tall / 2 + 3:.1f}" font-size="{size:.1f}" font-weight="500" '
                     f'fill="#FAF9F5" text-anchor="middle" dominant-baseline="central">{_xml(words)}</text>')
            continue
        o.append(f'<rect class="token" x="{cx - side / 2}" y="{cy - side / 2}" width="{side}" height="{side}" '
                 f'rx="{side / 4:.1f}" fill="{fill}" stroke="{stroke}" '
                 f'stroke-width="{2.5 if t["kind"] == "pc" else 1}"{extra}/>')
        label = t.get("label") or [t["code"]]
        room = side - 5
        size = max(8.0, min(12.0 + larger, min(room / (0.52 * max(1, len(s))) for s in label),
                            side / (len(label) * 1.3)))
        fit = max(3, int(room / (0.52 * size) + 0.01))
        label = [s if len(s) <= fit else s[: fit - 1] + "." for s in label]
        for i, text in enumerate(label):
            ty = cy + (i - (len(label) - 1) / 2) * size * 1.15
            o.append(f'<text x="{cx}" y="{ty:.1f}" font-size="{size:.1f}" font-weight="500" fill="{ink}" '
                     f'text-anchor="middle" dominant-baseline="central">{_xml(text)}</text>')
    for n, text in enumerate(lines):
        o.append(f'<text x="{left}" y="{top + h * c + 24 + 18 * n}" font-size="12" fill="#888780">{_xml(text)}</text>')
    o.append("</svg>")
    return "".join(o)


MAP_CARD = ("To show the player the map, call map_view: the engine draws it for them itself, as a card in the "
            "chat. Do not draw the map yourself and do not move anything on it. Only if the player says that no "
            "map appeared, show `svg` from map_view exactly as given, with whatever you have for visuals (an "
            "inline visual or widget tool, or an artifact), or print `text_grid` in a code block if you cannot "
            "show an image; then keep doing that for the rest of the chat. Name squares to the player only by "
            "the map's labels, such as E6.")


def battle_map(campaign: str) -> dict:
    m = _get(campaign, "map", "map")
    if m is None:
        return {"map": None}
    w, h = m["width"], m["height"]
    tokens = []
    for id, xy in m["positions"].items():
        e = _get(campaign, "entity", id)
        if e is None or _status(e) == "dead":
            continue
        span = _span(e, m)
        x, y = _fits(m, xy, span)
        tokens.append({"name": e["name"], "kind": e["kind"], "x": x, "y": y, "square": _label(x, y),
                       **({"span": span, "fills": _block((x, y, span))} if span > 1 else {}),
                       "status": _status(e), "size": e.get("size", "medium"),
                       **({"map_label": e["map_label"]} if e.get("map_label") else {}),
                       **({"art": f"{_public_base()}/art/{e['token_art']['file']}"}
                          if e.get("token_art") and _public_base() else {})})
    _codes(tokens)
    _map_labels(tokens)
    pc_id = next((id for id in m["positions"] if (_get(campaign, "entity", id) or {}).get("kind") == "pc"), None)
    if pc_id:
        pc = _get(campaign, "entity", pc_id)
        here = _space(campaign, m, pc_id)
        for t in tokens:
            if t["kind"] != "pc":
                t["feet_from_you"] = 5 * _gap(here, (t["x"], t["y"], t.get("span", 1)))   # to its nearest square
                bonus, why = _cover(campaign, pc, _get(campaign, "entity", _slug(t["name"])))
                if bonus:
                    t["cover_from_you"] = why
    feats = []
    for f in m["features"]:
        f = {"kind": "other", "w": 1, "h": 1, **f}
        f["x"], f["y"] = max(0, min(w - 1, int(f.get("x", 0)))), max(0, min(h - 1, int(f.get("y", 0))))
        f["w"], f["h"] = max(1, min(w - f["x"], int(f["w"]))), max(1, min(h - f["y"], int(f["h"])))
        f["squares"] = _label(f["x"], f["y"]) + ("" if f["w"] == f["h"] == 1 else
                                                 "-" + _label(f["x"] + f["w"] - 1, f["y"] + f["h"] - 1))
        feats.append(f)
    legend = [t["name"] + (" (you)" if t["kind"] == "pc" else "")
              + ("" if t["status"] in ("unhurt", "hurt") else f", {t['status']}") for t in tokens]
    legend.append("1 square = 5 ft")
    return {"map": {"width": w, "height": h, "square_feet": 5, "features": feats, "tokens": tokens,
                    "svg": _svg_grid(w, h, feats, tokens, legend, _art_address(m)),
                    "text_grid": _text_grid(w, h, feats, tokens),
                    "how_to_show": MAP_CARD}}


ART_DIR = os.path.join(DATA_DIR, "art")        # the owner's pictures; a guest's are in a folder of their own


def _art_dir() -> str:
    """Where the pictures of whoever is asking are kept."""
    folder = _home("art")
    os.makedirs(folder, exist_ok=True)
    return folder


def art_file(name: str) -> str | None:
    """The file behind an /art/ address, whoever's picture it is, or None. The address is the permission."""
    if not re.fullmatch(r"[0-9a-f]{32}\.(png|jpg|webp)", name):
        return None
    folders = [ART_DIR, MAP_DIR]                             # MAP_DIR: a table map's finished sheets, kept apart
    if os.path.isdir(GUEST_DIR):
        folders += [os.path.join(GUEST_DIR, who, "art") for who in os.listdir(GUEST_DIR)]
    return next((f for f in (os.path.join(d, name) for d in folders) if os.path.isfile(f)), None)


# Two painters. Pro keeps every feature on its squares at its size, takes about 13 seconds and costs about
# three times as much; fast is quicker and cheaper but lets small things grow and drift. Pro is the default.
GEMINI_PRO_MODELS = ("gemini-3-pro-image", "gemini-3-pro-image-preview")
GEMINI_FAST_MODELS = ("gemini-3.1-flash-image", "gemini-3.1-flash-lite-image", "gemini-2.5-flash-image")


def _painter_models(model: str = "") -> list[str]:
    """The models to try, in order: "pro" (the default), "fast", or a model's own name first. The setting
    GEMINI_IMAGE_MODEL changes the default. The others stand behind the first choice in case it is refused."""
    wanted = (model or os.environ.get("GEMINI_IMAGE_MODEL", "") or "pro").strip()
    first = (list(GEMINI_PRO_MODELS) if wanted.lower() == "pro" else
             list(GEMINI_FAST_MODELS) if wanted.lower() == "fast" else [wanted])
    return first + [m for m in GEMINI_PRO_MODELS + GEMINI_FAST_MODELS if m not in first]


def _public_base() -> str:
    """The engine's own address on the web, or '' when it does not know it."""
    base = os.environ.get("PUBLIC_URL", "").rstrip("/")
    if not base and os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
        base = "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
    return base


def _art_address(m: dict) -> str:
    """Where the map's painting can be fetched, or '' if it has none."""
    base = _public_base()
    return f"{base}/art/{m['art']['file']}" if m.get("art") and base else ""


def _gemini_key() -> str:
    """The Gemini key from the engine's settings. GOOGLE_API_KEY is accepted too, and a name typed with a
    stray space or in lower case still counts."""
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        for k, v in os.environ.items():
            if k.strip().upper() == name and v.strip():
                return v.strip()
    return ""


PLAN_COLOURS = (("red", (220, 40, 40)), ("blue", (40, 80, 220)), ("green", (40, 160, 60)),
                ("yellow", (240, 210, 40)), ("orange", (240, 140, 30)), ("purple", (150, 60, 200)),
                ("cyan", (40, 200, 220)), ("magenta", (230, 60, 170)), ("brown", (130, 80, 40)),
                ("black", (20, 20, 20)), ("white", (255, 255, 255)), ("pink", (250, 170, 190)))


def _plan_png(m: dict) -> bytes:
    """The older floor plan (style='labels'): a plain grey floor with one flat coloured block per feature, in
    the order of PLAN_COLOURS. Written by hand so the engine needs no imaging library."""
    import struct
    import zlib
    w, h = m["width"], m["height"]
    cells = [[(200, 200, 200)] * w for _ in range(h)]
    for (_, colour), f in zip(PLAN_COLOURS, m.get("features", [])):
        for y in range(max(0, f.get("y", 0)), min(h, f.get("y", 0) + f.get("h", 1))):
            for x in range(max(0, f.get("x", 0)), min(w, f.get("x", 0) + f.get("w", 1))):
                cells[y][x] = colour
    s = max(16, min(64, 1024 // max(w, h)))                  # pixels to a square
    raw = b"".join((b"\x00" + b"".join(bytes(c) * s for c in row)) * s for row in cells)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w * s, h * s, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


# The floor plan in natural colours. Each thing is drawn in a plain version of its own colour, found from the
# words of its name, so that whatever of the plan shows through in the painting looks like the thing and not
# like a label. Which block is which is told to the painter in words, by where it stands.
_PLAN_FLOOR = (182, 177, 168)
_MATERIALS = (  # (colour, words for the material itself, words for things usually made of it)
    ((112, 78, 48), "wood wooden oak pine timber plank planks walnut mahogany ebony",
     "chair chairs seat seats stool stools bench benches pew pews table tables desk desks rostrum podium lectern "
     "pulpit bar counter crate crates barrel barrels cask casks cart carts wagon wagons carriage bed beds bunk "
     "bunks shelf shelves bookcase bookcases bookshelf cabinet cupboard wardrobe chest chests coffin coffins door "
     "doors gate gates panel panels panelling paneling wainscot stage platform bridge boat raft dock pier jetty "
     "stall stalls scaffold scaffolding fence palisade log logs ladder throne piano harpsichord organ loom rack "
     "racks stocks gallows screen easel trellis box boxes pallet hatch"),
    ((126, 122, 115), "stone marble granite slate brick bricks cobble cobbled flagstone flagstones",
     "pillar pillars column columns statue statues sarcophagus tomb tombs altar rubble boulder boulders rock rocks "
     "stair stairs staircase steps step well plinth pedestal dais fireplace hearth monument obelisk gravestone "
     "gravestones headstone headstones slab slabs ruin ruins arch cairn wall walls rampart parapet battlement "
     "buttress mausoleum sundial font"),
    ((146, 118, 62), "iron brass bronze steel gold golden silver copper metal tin",
     "candle candles candlestick candlesticks candelabra candelabrum candlestand chandelier chandeliers brazier "
     "braziers lamp lamps lantern lanterns lamppost cage cages anvil bell bells cannon cannons machine machinery "
     "clock gears pipe pipes grate grating grille cauldron kettle stove armour armor cleat chain chains hook hooks "
     "winch lever levers portcullis railing railings bars mechanism automaton orrery telescope"),
    ((58, 92, 108), "water watery",
     "pool pools river stream pond lake fountain fountains moat canal puddle puddles bath baths cistern sewer "
     "flood spring waterfall sea surf brook ford"),
    ((28, 24, 22), "",
     "pit pits hole holes chasm shaft abyss trapdoor gap crevasse crevice drop sinkhole oubliette void"),
    ((170, 78, 34), "burning",
     "fire fires flame flames lava magma forge bonfire campfire embers coals pyre inferno kiln"),
    ((118, 42, 42), "velvet silk woollen",
     "rug rugs carpet carpets curtain curtains tapestry tapestries banner banners tent tents drape drapes cushion "
     "cushions mattress bedroll awning sail canopy"),
    ((62, 88, 50), "",
     "tree trees bush bushes hedge hedges shrub shrubs vine vines garden grass undergrowth bramble brambles briar "
     "briars thorn thorns roots reeds foliage thicket ivy moss flowers orchard crops fern ferns copse mushroom "
     "mushrooms fungus"),
    ((104, 82, 56), "muddy earthen",
     "mud dirt earth mound mounds sand grave graves soil dung hay straw haystack compost burrow trench ditch heap "
     "path paths trail trails track road roads"),
    ((208, 220, 226), "icy frozen", "ice snow snowdrift frost glacier icicles"),
    ((206, 196, 170), "", "bone bones skull skulls ossuary skeleton skeletons remains carcass"),
    ((148, 176, 186), "glass crystal", "window windows mirror mirrors crystals vial vials bottles"),
    ((196, 182, 146), "", "book books scroll scrolls paper papers parchment documents ledger ledgers letters"),
    ((210, 210, 205), "", "web webs cobweb cobwebs"),
)
_PLANT, _WATER = (62, 88, 50), (58, 92, 108)
_KIND_MATERIAL = {"wall": (84, 81, 77), "cover": (112, 78, 48), "hazard": (40, 30, 26), "exit": (92, 64, 40),
                  "other": (150, 140, 120)}


def _material_of(name: str) -> tuple[int, int, int] | None:
    """The colour of whatever some words name: a material they mention ("Stone coffin"), else what the last
    thing they name is usually made of ("Lot tables"), else nothing."""
    words = re.findall(r"[a-z]+", str(name).lower())
    things = [(w, colour) for w in words for colour, _, of in _MATERIALS if w in of.split()]
    if things and things[-1][1] == _PLANT:                 # a living plant is green whatever timber it would
        return _PLANT                                      # make: "Oak tree" is a tree, "Oak table" is oak
    for colour, made, _ in _MATERIALS:
        if any(w in made.split() for w in words):
            return colour
    for w in reversed(words):                              # the thing itself is usually named last
        for colour, _, things in _MATERIALS:
            if w in things.split():
                return colour
    return None


def _material(f: dict) -> tuple[int, int, int]:
    """The colour a feature is drawn in on the natural floor plan: one its name gives, else one for its
    kind."""
    return _material_of(f.get("name", "")) or _KIND_MATERIAL.get(f.get("kind", "other"), _KIND_MATERIAL["other"])


# Plural names that still name one thing spread over its squares, not one thing to each square.
_ONE_THING = set("stairs steps ruins remains embers coals flames reeds rushes rapids shallows gallows stocks doors "
                 "gates drapes curtains bars railings rails tracks battlements ramparts waters woods grounds brambles "
                 "thorns vines roots weeds".split())


def _several(f: dict) -> bool:
    """Whether a feature is several of a thing, one to each of its squares ("Chairs (west)", "Lot tables"),
    going by its name's last word being plural."""
    words = re.findall(r"[a-z]+", re.sub(r"\(.*?\)", " ", str(f.get("name", "")).lower()))
    head = words[-1] if words else ""
    return (int(f.get("w", 1)) * int(f.get("h", 1)) > 1 and len(head) > 3 and head.endswith("s")
            and not head.endswith(("ss", "us", "is", "as")) and head not in _ONE_THING)


def _png(width: int, height: int, rows: list[bytes]) -> bytes:
    """A PNG from rows of RGB bytes, written by hand so the engine needs no imaging library."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(b"\x00" + r for r in rows), 9)) + chunk(b"IEND", b""))


def _natural_plan_png(m: dict) -> bytes:
    """The map's floor plan in natural colours: a pale floor, and each feature a block of its material's
    colour with a darker edge, set in a little from its squares so that two things side by side stay two.
    Several of a thing (rows of chairs) are drawn one to each square, so that is how they are painted."""
    w, h = m["width"], m["height"]
    s = max(16, min(64, 1024 // max(w, h)))                  # pixels to a square
    px = [bytearray(bytes(_PLAN_FLOOR) * (w * s)) for _ in range(h * s)]
    seen: dict[tuple, int] = {}                              # things of the same material get different shades of it
    for f in m.get("features", [])[:14]:
        x0, y0 = max(0, int(f.get("x", 0))), max(0, int(f.get("y", 0)))
        x1, y1 = min(w, x0 + int(f.get("w", 1))), min(h, y0 + int(f.get("h", 1)))
        if x1 <= x0 or y1 <= y0:
            continue
        inset = 0 if f.get("kind") == "wall" else max(2, s // 10)
        edge = max(1, s // 32)
        base = _material(f)
        tone = (1.0, 1.25, 0.8)[seen.get(base, 0) % 3]
        seen[base] = seen.get(base, 0) + 1
        colour = tuple(min(255, int(c * tone)) for c in base)
        dark = tuple(int(c * 0.6) for c in colour)
        pieces = ([(x, y, x + 1, y + 1) for y in range(y0, y1) for x in range(x0, x1)] if _several(f) else
                  [(x0, y0, x1, y1)])
        for a, b, c, d in pieces:
            left, top, right, bottom = a * s + inset, b * s + inset, c * s - inset, d * s - inset
            for y in range(top, bottom):
                rim = y < top + edge or y >= bottom - edge
                row = (bytes(dark) * (right - left) if rim else
                       bytes(dark) * edge + bytes(colour) * (right - left - 2 * edge) + bytes(dark) * edge)
                px[y][left * 3:right * 3] = row
    return _png(w * s, h * s, [bytes(r) for r in px])


def _plan_place(f: dict, w: int, h: int) -> str:
    """Where a feature stands on the plan, in words and in squares counted from the top left."""
    x, y, fw, fh = int(f.get("x", 0)), int(f.get("y", 0)), int(f.get("w", 1)), int(f.get("h", 1))
    shape = ("a single square" if fw == fh == 1 else
             f"a {fw}-by-{fh} strip" if max(fw, fh) >= 3 * min(fw, fh) else f"a {fw}-by-{fh} block")
    sides = [side for side, on in (("top", y == 0), ("bottom", y + fh >= h), ("left", x == 0),
                                   ("right", x + fw >= w)) if on]
    if sides:
        near = "against the " + " and ".join(sides) + (" edges" if len(sides) > 1 else " edge")
    else:
        cx, cy = (x + fw / 2) / w, (y + fh / 2) / h
        near = (("near the top" if cy < 0.34 else "near the bottom" if cy > 0.66 else "halfway down") + ", "
                + ("on the left" if cx < 0.34 else "on the right" if cx > 0.66 else "in the middle"))
    cols = f"column {x + 1}" if fw == 1 else f"columns {x + 1} to {x + fw}"
    rows = f"row {y + 1}" if fh == 1 else f"rows {y + 1} to {y + fh}"
    return f"{shape} {near} ({cols}, {rows})"


def _natural_art_prompt(campaign: str, m: dict, scene: str) -> str:
    """What to ask the painter for with the natural floor plan: keep the plan where it stands, seen
    straight down, each block the thing named for where it is."""
    notes = _get(campaign, "setting", "notes") or {}
    w, h = m["width"], m["height"]
    blocks = [f"{str(f.get('name') or f.get('kind') or 'feature')[:40]}: {_plan_place(f, w, h)}"
              + (f", one in each of its {int(f.get('w', 1)) * int(f.get('h', 1))} squares" if _several(f) else "")
              for f in m.get("features", [])[:14]]
    mood = " ".join(str(notes.get(k, "")) for k in ("setting", "tone")).strip()[:300] if isinstance(notes, dict) else ""
    return ("Restyle the attached floor plan as a hand-painted battle map for a tabletop roleplaying game. "
            "It is seen straight down from above, like an architect's floor plan, with no perspective at all: "
            "every object shows only its top. A chair is a small square seat, a table is its tabletop, a "
            "candle-stand is a small round base ringed with flames, a door is a narrow strip of planks across "
            "its doorway, a pillar is a circle, a staircase is a row of steps. Nothing is drawn from the side, "
            "nothing stands up out of the picture, and nothing reaches beyond its own block: not a base, a step, "
            "a platform, a curtain or a shadow. "
            "Keep the composition exactly as it is: every block stays where it is, at its size and shape, and "
            "nothing is moved, enlarged, added or removed. "
            f"The plan is {w} squares wide and {h} deep, counted from the top left; the squares are not drawn. "
            "Each block is one thing, painted to fill its block, and where the plan splits a block into small "
            "squares it is several of a thing, one in each small square, in neat rows: " + "; ".join(blocks) + ". "
            "The plan's flat colours only hint at what each thing is made of: paint every surface with real "
            "texture, light and shadow, and leave no flat coloured patches. The pale grey around the blocks is "
            "bare floor: paint it as the floor of the place, all of one piece, with nothing on it. Paint exactly "
            "what the plan shows and no more: every square it leaves as floor stays bare floor, even where the "
            "room would look more balanced or more symmetrical with something there. "
            f"The place: {scene.strip()[:300] or 'the room its contents suggest'}. "
            + (f"World and mood: {mood}. " if mood else "")
            + "The picture shows only the floor, from edge to edge: the walls of the place lie just outside it "
              "and are not drawn. No people, no creatures, no tokens, no grid lines, no writing, no labels, no "
              "border and no compass.")


def art_view(name: str, width: int = 1024) -> dict:
    """A painting's pixels, for a Claude that cannot see the card: the picture as a JPEG no wider than
    `width`, in base64. `name` is the file name at the end of its /art/ address."""
    import base64
    import io
    name = str(name).strip().rsplit("/", 1)[-1]
    if not re.fullmatch(r"[0-9a-f]{32}\.(png|jpg|webp)", name):
        raise GameError("Give the file name at the end of a picture's /art/ address.")
    path = os.path.join(_art_dir(), name)
    if not os.path.exists(path):
        raise GameError(f"No picture called {name} on the engine.")
    data = open(path, "rb").read()
    size = [0, 0]
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        size = list(im.size)
        if im.size[0] > width:
            im.thumbnail((int(width), int(width) * 4))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85)
        data = out.getvalue()
    except Exception:
        pass
    return {"name": name, "painted_size": size, "base64": base64.b64encode(data).decode()}


def _gemini_image(prompt: str, aspect: str, plan: bytes = b"", model: str = "", *, size: str = "",
                  before: tuple = (), patience: int = 90, tries: int = 0) -> tuple[bytes, str, str]:
    """Ask Gemini for one picture: its bytes, its type and the model that made it. The key travels in a
    header and is never part of an error. `size` asks for a larger picture ("2K", "4K"); `before` is other
    pictures, as (bytes, type), that go ahead of the plan; `patience` is the seconds to wait on each try;
    `tries` is how many painters to ask before giving up (0: all of them)."""
    import base64
    import urllib.error
    import urllib.request
    key = _gemini_key()
    if not key:
        near = sorted(k for k in os.environ if re.search("GEMINI|GOOGLE|GENAI", k, re.I))   # names only
        raise GameError("No Gemini key is set on the engine (GEMINI_API_KEY), so nothing can be painted. "
                        + (f"It can see these variables with a similar name: {', '.join(near)}." if near else
                           "It can see no variable with GEMINI or GOOGLE in its name: the variable may be on "
                           "another service, project or environment, or not yet deployed."))
    models = _painter_models(model)[:tries or None]
    parts = [{"text": prompt}]
    if plan:                                                 # the picture to restyle goes first
        parts.insert(0, {"inline_data": {"mime_type": "image/png", "data": base64.b64encode(plan).decode()}})
    for data, kind in reversed(list(before)):                # and anything it is to be compared with, before that
        parts.insert(0, {"inline_data": {"mime_type": kind, "data": base64.b64encode(data).decode()}})
    ask = {"contents": [{"parts": parts}]}
    shaped = dict(ask, generationConfig={"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": aspect}})
    bodies = [shaped, ask]
    size = str(size).strip().upper()
    if size:                                                 # a larger picture is asked for first, then the usual one
        bodies.insert(0, dict(ask, generationConfig={"responseModalities": ["IMAGE"],
                                                     "imageConfig": {"aspectRatio": aspect, "imageSize": size}}))
    said = []
    for model in models:
        for body in bodies:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=json.dumps(body).encode(), method="POST",
                headers={"x-goog-api-key": key, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=patience) as r:
                    reply = json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "ignore")
                try:
                    detail = json.loads(detail)["error"]["message"]
                except Exception:
                    pass
                said.append(f"{model}: {e.code} {str(detail)[:220]}")
                if e.code in (401, 403, 429):               # the key, the billing or the quota: no model will do
                    raise GameError("Gemini refused the request. " + said[-1])
                if e.code == 400 and body is not ask:
                    continue                                 # try this model again with fewer picture settings
                break
            except Exception as e:
                said.append(f"{model}: {type(e).__name__} {str(e)[:120]}")
                break
            found = None                                     # the finished picture comes last, after any sketches
            for cand in reply.get("candidates", []):         # the painter made while thinking it through
                for part in (cand.get("content") or {}).get("parts", []):
                    blob = part.get("inlineData") or part.get("inline_data")
                    if blob and blob.get("data") and not part.get("thought"):
                        found = blob
            if found:
                kind = found.get("mimeType") or found.get("mime_type") or "image/png"
                return base64.b64decode(found["data"]), kind, model
            said.append(f"{model}: answered without a picture")
            break
    raise GameError("Gemini did not paint the picture. " + " | ".join(said)[:700])


def _art_prompt(campaign: str, m: dict, scene: str) -> str:
    """What to ask the painter for. With a floor plan to hand over, it is asked to restyle that picture where
    it stands, which holds a layout far better than being told where things go."""
    notes = _get(campaign, "setting", "notes") or {}
    w, h, things, blocks = m["width"], m["height"], [], []
    for i, f in enumerate(m.get("features", [])[:14]):
        cx, cy = (f.get("x", 0) + f.get("w", 1) / 2) / w, (f.get("y", 0) + f.get("h", 1) / 2) / h
        where = (("top" if cy < 0.34 else "bottom" if cy > 0.66 else "middle") + " "
                 + ("left" if cx < 0.34 else "right" if cx > 0.66 else "centre"))
        what = str(f.get("name") or f.get("kind") or "feature")[:40]
        things.append(f"{what} ({where})")
        if i < len(PLAN_COLOURS):
            blocks.append(f"the {PLAN_COLOURS[i][0]} block is {what}")
    mood = " ".join(str(notes.get(k, "")) for k in ("setting", "tone")).strip()[:300] if isinstance(notes, dict) else ""
    place = (f"The place: {scene.strip()[:300] or 'the room its contents suggest'}. "
             + (f"World and mood: {mood}. " if mood else ""))
    never = ("The picture shows only the floor, from edge to edge: the walls of the place lie just outside it "
             "and are not drawn. No people, no creatures, no tokens, no grid lines, no writing, no labels, no "
             "border and no compass.")
    if blocks:
        return ("Restyle the attached picture as a hand-painted top-down battle map for a tabletop roleplaying "
                "game, seen from directly overhead, with soft light and clear shapes. Keep its composition "
                "exactly as it is: do not move, resize, rotate, add or remove anything. Each flat coloured "
                "block becomes the thing named for it, drawn inside the block's outline and filling it, no "
                "larger and no smaller: " + "; ".join(blocks) + ". The blocks' colours are only labels to tell them "
                "apart: none of those colours belongs in the painting, and each thing is painted in its own "
                "natural material and colour, in keeping with the place. Everything grey is bare floor: paint it as "
                "the floor of the place and put no objects on it. " + place + never)
    return ("A top-down battle map for a tabletop roleplaying game, seen from directly overhead, hand-painted, "
            "with soft light and clear shapes. " + place
            + f"The floor is {w * 5} feet wide and {h * 5} feet deep, in the proportions {w} by {h}. "
            + ("It holds, placed as given: " + "; ".join(things) + ". " if things else "") + never)


def _painted_today() -> tuple[int, int]:
    """How many pictures the engine has painted in the last day, and how many it may: maps, portraits and
    illustrations all count toward the one limit (GEMINI_DAILY_IMAGES). A guest has a count and a limit of
    their own, set when they were invited, and uses up none of the owner's."""
    folder, day = _art_dir(), time.time() - 86400
    made = sum(1 for f in os.listdir(folder) if os.path.getmtime(os.path.join(folder, f)) > day)
    if PLAYER.get():
        from players import picture_limit                    # imported here: that file is built on this one
        return made, picture_limit(PLAYER.get()) if room_for_guests() else 0
    return made, int(os.environ.get("GEMINI_DAILY_IMAGES", "") or 50)


def _can_paint() -> bool:
    """Whether it is worth offering a painting: there is a key, and a guest has pictures left today."""
    if not _gemini_key():
        return False
    made, limit = _painted_today() if PLAYER.get() else (0, 1)
    return made < limit


def map_art(campaign: str, scene: str = "", remove: bool = False, model: str = "", style: str = "") -> dict:
    """Have Gemini paint the place under the battle map's grid, once for the map that is set. `scene` is one
    line on what the place looks like. remove=True takes the painting away again. The painter is handed a
    floor plan in natural colours, to be seen straight down; style='labels' hands it the older plan, a
    bright colour block to each feature, which it tends to leave as tints."""
    m = _get(campaign, "map", "map")
    if not m:
        raise GameError("No battle map is set. Call set_battle_map first.")
    if remove:
        m.pop("art", None)
        _put(campaign, "map", "map", m)
        return {"painted": False, "next": "The painting is gone. Call map_view to show the plain map."}
    made, limit = _painted_today()
    if made >= limit:
        raise GameError(f"The engine has painted {made} maps in the last day, which is its limit "
                        f"(GEMINI_DAILY_IMAGES). Show the plain map with map_view.")
    shapes = {"1:1": 1.0, "5:4": 1.25, "4:3": 4 / 3, "3:2": 1.5, "16:9": 16 / 9, "21:9": 21 / 9,
              "4:5": 0.8, "3:4": 0.75, "2:3": 2 / 3, "9:16": 9 / 16}
    aspect = min(shapes, key=lambda k: abs(shapes[k] - m["width"] / m["height"]))
    began = time.time()
    natural = str(style).strip().lower() != "labels" and bool(m.get("features"))
    if natural:
        data, kind, model = _gemini_image(_natural_art_prompt(campaign, m, scene), aspect, _natural_plan_png(m), model)
    else:
        data, kind, model = _gemini_image(_art_prompt(campaign, m, scene), aspect,
                                          _plan_png(m) if m.get("features") else b"", model)
    name = secrets.token_hex(16) + "." + {"image/jpeg": "jpg", "image/webp": "webp"}.get(kind, "png")
    with open(os.path.join(_art_dir(), name), "wb") as f:
        f.write(data)
    m["art"] = {"file": name, "model": model, "scene": scene.strip()[:300], "made": int(time.time()),
                **({"style": "natural"} if natural else {})}
    _put(campaign, "map", "map", m)
    out = {"painted": True, "model": model, "seconds": round(time.time() - began, 1),
           "kilobytes": len(data) // 1024, "painted_in_the_last_day": made + 1, "daily_limit": limit,
           "next": "Call map_view to show the player the painted map."}
    if not _public_base():
        out["warning"] = "The engine does not know its own address (PUBLIC_URL), so the card cannot fetch the painting."
    return out


def _thumbnail(data: bytes, side: int = 192) -> tuple[bytes, str]:
    """A picture cut square about its middle and shrunk for a token: a few kilobytes, not most of a megabyte.
    If it cannot be read as a picture it is kept as it came."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        w, h = im.size
        s = min(w, h)
        im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s)).resize((side, side))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=82)
        return out.getvalue(), "jpg"
    except Exception:
        return data, "png"


def _same_kind(name: str) -> str:
    """What a combatant is, without the letter or number that tells it from its fellows."""
    return re.sub(r"\s+([A-Za-z]|\d+)$", "", name.strip()).lower()


def _share_portraits(campaign: str, ids: list[str]) -> None:
    """Anyone in `ids` whose token has no portrait takes the one their kind already has, so a third ghoul
    looks like the first two without another painting."""
    everyone = _all(campaign, "entity")
    have: dict[str, dict] = {}
    for x in everyone.values():
        if x.get("token_art"):
            have.setdefault(_same_kind(x["name"]), x["token_art"])
    for id in ids:
        e = everyone.get(id)
        if e and not e.get("token_art") and _same_kind(e["name"]) in have:
            e["token_art"] = dict(have[_same_kind(e["name"])])
            _put(campaign, "entity", id, e)


def _unpainted(campaign: str, ids: list[str]) -> list[str]:
    """One name for each kind of combatant in `ids` whose token has no portrait."""
    kinds: dict[str, str] = {}
    for id in ids:
        e = _get(campaign, "entity", id)
        if e and _status(e) != "dead" and not e.get("token_art"):
            kinds.setdefault(_same_kind(e["name"]), e["name"])
    return list(kinds.values())


def _portrait_offer(names: list[str]) -> dict:
    """What the Narrator is told when someone on the map has no portrait: who, and how to have them painted."""
    return {"no_portrait_yet": names,
            "how": ("These have no portrait on their token. Have them painted before you call map_view, in one "
                    "call: token_art with `looks`, a line for each on what they look like to the player's "
                    "character at this moment, for example {\"Crypt Ghoul A\": \"a gaunt grey ghoul in a torn "
                    "shroud\"}. One of each kind is named here and its fellows share the picture. Describe "
                    "only what the character can see: a disguise as it appears, not what is under it. For the "
                    "player's own character, go by their sheet and what the player has said of their looks. "
                    "Each is painted once and kept for later fights. It takes about ten seconds and can be "
                    "called alongside map_art. If you have no token_art tool, call open_sealed with the key: "
                    "call: token_art {\"looks\": {\"<name>\": \"<the line>\"}}")}


def token_art(campaign: str, name: str = "", look: str = "", remove: bool = False,
              looks: dict[str, str] | None = None, repaint: bool = False) -> dict:
    """Have Gemini paint portraits for combatants' tokens. `looks` is {name: one line on what they look
    like}; `name` and `look` do the same for one. Everything of the same kind (the same name but for a final
    letter or number) shares a picture, so each kind is painted once, and whoever already has a portrait
    keeps it unless `repaint` is set. Several are painted at the same time. remove=True goes back to the
    plain token."""
    asked = {str(k): str(v or "") for k, v in (looks or {}).items()}
    if name:
        asked.setdefault(name, look)
    if not asked:
        raise GameError("Say who to paint: `looks` as {name: one line on what they look like}, or `name` and `look`.")
    everyone = _all(campaign, "entity")
    kinds: dict[str, dict] = {}                            # one picture for each kind of combatant asked for
    missed: dict[str, str] = {}                            # who was not painted, and why
    for who, line in asked.items():
        e = everyone.get(_slug(who))
        if e is None:
            missed[who] = "no one of that name in this campaign"
            continue
        kind = _same_kind(e["name"])
        kinds.setdefault(kind, {"kind": kind, "name": e["name"], "look": line.strip()[:300],
                                "same": [x for x in everyone.values() if _same_kind(x["name"]) == kind]})
    if not kinds:
        raise GameError(f"No one called {', '.join(asked)} in campaign '{campaign}'. "
                        f"Known: {', '.join(sorted(everyone)) or 'none yet'}.")
    if remove:
        gone = []
        for k in kinds.values():
            for x in k["same"]:
                x.pop("token_art", None)
                _put(campaign, "entity", x["id"], x)
                gone.append(x["name"])
        return {"painted": False, "tokens": gone}
    kept, todo = [], []
    for k in kinds.values():
        has = next((x["token_art"] for x in k["same"] if x.get("token_art")), None)
        if has and not repaint:                            # painted once and kept: its fellows share it
            for x in k["same"]:
                if not x.get("token_art"):
                    x["token_art"] = dict(has)
                    _put(campaign, "entity", x["id"], x)
            kept += [x["name"] for x in k["same"]]
        else:
            todo.append(k)
    done, made, pictures, model, size, began = [], 0, 0, "", 0, time.time()
    if todo:
        made, limit = _painted_today()
        room = max(0, limit - made)
        for k in todo[room:]:
            missed[k["name"]] = (f"the engine has reached its limit of {limit} pictures a day "
                                 f"(GEMINI_DAILY_IMAGES): the token keeps its plain look")
        todo = todo[:room]
    if todo:
        from concurrent.futures import ThreadPoolExecutor
        notes = _get(campaign, "setting", "notes") or {}
        mood = (" ".join(str(notes.get(k, "")) for k in ("setting", "tone")).strip()[:300]
                if isinstance(notes, dict) else "")

        def ask(k: dict) -> str:
            return ("A portrait for a game token in a tabletop roleplaying game: the head and shoulders of "
                    f"{k['look'] or k['kind']}, facing the viewer and filling the frame, hand-painted "
                    "with soft light and strong, simple shapes that read well when very small, on a plain dark "
                    "background. " + (f"World and mood: {mood}. " if mood else "")
                    + "One figure only. No writing, no letters, no border, no frame and no ring.")

        # The painter is asked for all of them at once: a fight's worth of faces takes about as long as one.
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
            jobs = [(k, pool.submit(_gemini_image, ask(k), "1:1", b"", "fast")) for k in todo]
            for k, job in jobs:
                try:
                    data, _, model = job.result()
                except Exception as ex:                    # one refusal does not stop the others
                    missed[k["name"]] = (str(ex) if isinstance(ex, GameError)
                                         else f"{type(ex).__name__}: {ex}")[:240]
                    continue
                # A token three or four squares wide is shown large enough to need a bigger picture.
                small, ext = _thumbnail(data, 384 if max(_size_span(x) for x in k["same"]) > 2 else 192)
                fname = secrets.token_hex(16) + "." + ext
                with open(os.path.join(_art_dir(), fname), "wb") as f:
                    f.write(small)
                for x in k["same"]:
                    x["token_art"] = {"file": fname, "look": k["look"], "made": int(time.time())}
                    _put(campaign, "entity", x["id"], x)
                done += [x["name"] for x in k["same"]]
                pictures, size = pictures + 1, size + len(small)
    if not done and not kept:
        raise GameError("No portrait was painted. " + "; ".join(f"{who}: {why}" for who, why in missed.items()))
    out: dict[str, Any] = {"painted": bool(done), "tokens": done}
    if done:
        out.update(model=model, seconds=round(time.time() - began, 1), kilobytes=max(1, size // 1024),
                   painted_in_the_last_day=made + pictures, daily_limit=limit)
    if kept:
        out["kept_their_portrait"] = kept
        if not done:
            out["note"] = "They already have portraits, which are kept. Use repaint=true to paint someone anew."
    if missed:
        out["not_painted"] = missed
    out["next"] = "Call map_view to show the player the map."
    return out


def map_view(campaign: str) -> dict:
    """The battle map for the engine's own card in the chat. The page bound to this tool draws `svg` for the
    player; the Narrator calls it at the start of each of the player's turns. It only reads."""
    now = battle_map(campaign)["map"]
    if now is None:
        raise GameError("No battle map is set. Call set_battle_map when a fight starts.")
    return {"title": "Battle map", "svg": now["svg"], "note": "", "text_grid": now["text_grid"],
            "how_to_show": ("The engine has put this map on the player's screen, as a card in the chat. Do not "
                            "draw it again and do not describe the grid. Only if the player says no map "
                            "appeared, show `svg` exactly as given with whatever you have for visuals, or print "
                            "`text_grid` in a code block if you cannot show an image, and keep doing that for "
                            "the rest of the chat.")}


# -------------------------------------------------------------- pictures

# Besides the map and the tokens, the Narrator can have a picture painted and shown to the player: a scene,
# or a handout such as a letter or a map. It is shown on the same card in the chat as the battle map, and
# kept under its title, so that the same title shows the same picture again.
_SHAPES = {"wide": "16:9", "tall": "3:4", "square": "1:1"}
_DOCUMENTS = ("handout", "letter", "note", "document", "map", "notice", "poster", "page", "paper", "card")
_OBJECTS = ("object", "item", "prop", "thing")
PICTURE_CARD = ("The engine has put this picture on the player's screen, as a card in the chat. Do not describe "
                "it again at length and do not try to draw it yourself: carry on with the scene. Only if the "
                "player says no picture appeared, give them `link` to open.")


def _as_picture(data: bytes, mime: str, longest: int = 1600) -> tuple[bytes, str, int, int]:
    """A painting made ready to show: a JPEG no more than `longest` pixels on its longer side, with its width
    and height. If it cannot be read as a picture it is kept as it came, and its size is not known."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        if max(im.size) > longest:
            im.thumbnail((longest, longest))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88)
        return out.getvalue(), "jpg", im.size[0], im.size[1]
    except Exception:
        return data, {"image/jpeg": "jpg", "image/webp": "webp"}.get(mime, "png"), 0, 0


def _picture_prompt(campaign: str, what: str, flat: bool, words: str) -> str:
    """What to ask the painter for: a scene as the character sees it, or a thing they hold, laid flat."""
    notes = _get(campaign, "setting", "notes") or {}
    mood = (" ".join(str(notes.get(k, "")) for k in ("setting", "tone")).strip()[:300]
            if isinstance(notes, dict) else "")
    world = f"World and mood: {mood}. " if mood else ""
    if flat:
        says = (f'The writing on it reads exactly this, with this spelling and these line breaks, and nothing '
                f'else: "{words[:500]}". ' if words else "It bears no writing that was not asked for. ")
        return ("A handout for a tabletop roleplaying game: " + what + ". It is shown whole and flat, seen from "
                "straight above and filling the frame, as the real thing from that world would look, worn by "
                "use. " + says + world + "No hands, nothing else around it, no border, no caption and no watermark.")
    return ("An illustration for a tabletop roleplaying game: " + what + ". Painted by hand, with atmosphere, "
            "strong light and shadow and one clear point of focus, as the player's character sees it. " + world
            + "No writing, no captions, no speech bubbles, no border, no frame and no watermark.")


def _picture_card(rec: dict, **more: Any) -> dict:
    """What the card shows for a picture: the picture at its own shape, its caption and, for a handout with
    writing on it, the words themselves, in case the painted hand is hard to read."""
    w, h = rec.get("w") or 0, rec.get("h") or 0
    if not (w and h):
        w, h = (int(n) for n in _SHAPES.get(rec.get("shape", ""), "16:9").split(":"))
    w, h = 680, max(1, round(680 * h / w))
    link = f"{_public_base()}/art/{rec['file']}"
    svg = (f'<svg width="100%" viewBox="0 0 {w} {h}" role="img" xmlns="http://www.w3.org/2000/svg">'
           f'<title>{_xml(rec["title"])}</title><clipPath id="pic"><rect width="{w}" height="{h}" rx="10"/>'
           f'</clipPath><image href="{_xml(link)}" width="{w}" height="{h}" preserveAspectRatio="xMidYMid slice" '
           f'clip-path="url(#pic)"/></svg>')
    note = rec.get("caption", "")
    if rec.get("words"):
        note = (note + "\n\n" if note else "") + "It reads:\n" + rec["words"]
    out = {"title": rec["title"], "svg": svg, "note": note, "link": link, **more, "how_to_show": PICTURE_CARD}
    if not _public_base():
        out["warning"] = "The engine does not know its own address (PUBLIC_URL), so the card cannot fetch the picture."
    return out


def illustrate(campaign: str, title: str = "", what: str = "", kind: str = "scene", words: str = "",
               caption: str = "", shape: str = "", repaint: bool = False, model: str = "") -> dict:
    """Paint a picture for the player and show it on a card in the chat: a scene, or a handout. `title` heads
    the card and is what the picture is kept under: the same title shows the same picture again, without
    painting. `what` says what to paint. kind: scene, or handout (a document or an object, laid flat).
    `words` is the writing on a handout. shape: wide, tall or square."""
    if campaign not in _campaign_names(include_hidden=True):
        raise GameError(f"No campaign called '{campaign}'.")
    title = " ".join(str(title).split())[:80]
    if not title:
        raise GameError("Give the picture a short `title`: it heads the card, and the same title shows the same "
                        "picture again.")
    what = " ".join(str(what).split())[:700]
    rec = _get(campaign, "picture", _slug(title))
    if rec and not repaint:                                # painted once and kept
        again: dict[str, Any] = {"painted": False, "shown_again": True}
        if what and what != rec.get("what"):
            again["kept"] = ("A picture was already kept under this title and is shown again. For a different "
                             "picture use another title, or repaint=true to replace this one.")
        return _picture_card(rec, **again)
    if not what:
        kept = sorted(p["title"] for p in _all(campaign, "picture").values())
        raise GameError(f"No picture is kept as '{title}'. Say `what` to paint."
                        + (f" Kept: {', '.join(kept[:30])}." if kept else ""))
    sort = str(kind).lower()
    document, thing = any(k in sort for k in _DOCUMENTS), any(k in sort for k in _OBJECTS)
    shape = str(shape).lower().strip()
    if shape not in _SHAPES:
        shape = "tall" if document else "square" if thing else "wide"
    made, limit = _painted_today()
    if made >= limit:
        raise GameError(f"The engine has painted {made} pictures in the last day, which is its limit "
                        f"(GEMINI_DAILY_IMAGES). Tell it in words instead.")
    words = str(words).strip()[:1500] if document or thing else ""
    began = time.time()
    data, mime, used = _gemini_image(_picture_prompt(campaign, what, document or thing, words), _SHAPES[shape],
                                     b"", model)
    ready, ext, w, h = _as_picture(data, mime)
    fname = secrets.token_hex(16) + "." + ext
    with open(os.path.join(_art_dir(), fname), "wb") as f:
        f.write(ready)
    rec = {"title": title, "kind": "handout" if document or thing else "scene", "what": what, "words": words,
           "caption": " ".join(str(caption).split())[:300], "shape": shape, "file": fname, "w": w, "h": h,
           "model": used, "made": int(time.time())}
    _put(campaign, "picture", _slug(title), rec)
    return _picture_card(rec, painted=True, model=used, seconds=round(time.time() - began, 1),
                         kilobytes=max(1, len(ready) // 1024), painted_in_the_last_day=made + 1,
                         daily_limit=limit)


# ------------------------------------------------------ maps for the table

# A battle map for a human DM's own table, apart from any campaign or fight kept on this engine. Claude lays
# the place out as a floor plan: shapes on a grid of 5 ft squares. The engine draws that plan as a picture,
# hands it to the painter to restyle where it stands, and gives the painting back to Claude to check against
# the plan. Further rounds correct it, enlarge_map repaints a small painting at full size once it is right,
# and finish_map cuts it to the plan and rules exact squares over it.
MAP_DIR = os.path.join(DATA_DIR, "maps")   # records and finished sheets; only paintings count toward the day's limit
_RATIOS = {"1:1": 1.0, "5:4": 1.25, "4:3": 4 / 3, "3:2": 1.5, "16:9": 16 / 9, "21:9": 21 / 9,
           "4:5": 0.8, "3:4": 0.75, "2:3": 2 / 3, "9:16": 9 / 16}
_PLAN_VOID, _PLAN_WALL, _PLAN_PALE = (16, 15, 14), (62, 59, 56), (214, 208, 196)
_PLAN_KINDS = ("floor", "void", "wall", "door", "thing")
_PLAN_FORMS = ("rect", "circle", "oval", "poly", "line")
_PLAN_GAPS = set("arch archway opening doorway gap breach".split())    # a way through a wall with no door in it
_ART_NAME = re.compile(r"[0-9a-f]{32}\.(png|jpg|webp)")
_STEP_WAYS = {"north": "n", "up": "n", "top": "n", "n": "n", "south": "s", "down": "s", "bottom": "s", "s": "s",
              "east": "e", "right": "e", "e": "e", "west": "w", "left": "w", "w": "w"}
_STEP_WORDS = {"n": "the top of the picture", "s": "the bottom of the picture", "e": "the right", "w": "the left"}
PLAN_HELP = ("plan: {width, height (whole 5 ft squares), ground (what the open floor or ground is), base "
             "('ground', or 'void' when everything outside the rooms is solid rock), shapes: [...]}. Each "
             "shape: {name, kind, and one of rect [x, y, w, h], circle [cx, cy, r], oval [x, y, w, h], "
             "poly [[x, y], ...], line [[x, y], ...] with `wide`}. Places and sizes are in squares from the "
             "top left and need not be whole numbers. kind: floor (an area of ground; walled: 0.4 puts a wall "
             "that thick round it), void, wall, door, or thing (the default). smooth: true curves a poly or a line; "
             "steps: 'east' makes a rect one straight flight of stairs going down that way.")


def _num(v: float) -> str:
    """A count of squares for the painter: to the nearest half, without a needless '.0'."""
    v = round(float(v) * 2) / 2
    return str(int(v)) if v == int(v) else str(v)


def _so_many(v: float) -> str:
    """So many squares, in words: "1 square", "2.5 squares"."""
    return _num(v) + (" square" if _num(v) == "1" else " squares")


def _mix(a: tuple, b: tuple, t: float) -> tuple[int, int, int]:
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _smoothed(pts: list, closed: bool, rounds: int = 3) -> list:
    """A run of points with its corners cut off, again and again, until it curves: a pond's bank from six
    points, a winding path from four. An open run keeps its two ends."""
    for _ in range(rounds):
        out, n = [], len(pts)
        for i in range(n if closed else n - 1):
            (x0, y0), (x1, y1) = pts[i], pts[(i + 1) % n]
            out.append([0.75 * x0 + 0.25 * x1, 0.75 * y0 + 0.25 * y1])
            out.append([0.25 * x0 + 0.75 * x1, 0.25 * y0 + 0.75 * y1])
        pts = out if closed else [list(pts[0])] + out + [list(pts[-1])]
    return [[round(x, 3), round(y, 3)] for x, y in pts]


def _plan_check(plan: Any) -> dict:
    """A floor plan as Claude sent it, checked and put in one form, or a GameError that says what is wrong
    with it."""
    import math
    if not isinstance(plan, dict):
        raise GameError("Give the floor plan. " + PLAN_HELP)
    try:
        w, h = int(plan.get("width", 0)), int(plan.get("height", 0))
    except (TypeError, ValueError):
        raise GameError("The plan's width and height are whole numbers of squares.")
    if not (3 <= w <= 100 and 3 <= h <= 100):
        raise GameError("The plan's width and height are each between 3 and 100 squares.")
    if not 0.5 <= w / h <= 2.4:
        raise GameError("The painter makes pictures between 9:16 and 21:9, so a plan can be at most 2.4 "
                        "times as wide as it is deep, or twice as deep as it is wide.")
    base = str(plan.get("base") or "ground").strip().lower()
    if base not in ("ground", "void"):
        raise GameError("The plan's `base` is 'ground' (open ground or one floor runs under everything) or "
                        "'void' (everything not given as a floor is solid rock or lies outside).")
    raw = plan.get("shapes") or []
    if not isinstance(raw, list) or len(raw) > 150:
        raise GameError("The plan's `shapes` is a list of at most 150 shapes.")
    shapes = []
    for i, s in enumerate(raw, 1):
        if not isinstance(s, dict) or not str(s.get("name") or "").strip():
            raise GameError(f"Shape {i} needs a `name`: what it is, in a word or three.")
        name = " ".join(str(s["name"]).split())[:60]
        forms = [f for f in _PLAN_FORMS if s.get(f) is not None]
        if len(forms) != 1:
            raise GameError(f"Shape {i} ({name}) needs exactly one of rect [x, y, w, h], circle [cx, cy, r], "
                            "oval [x, y, w, h], poly [[x, y], ...] or line [[x, y], ...].")
        form = forms[0]
        try:
            if form == "circle":
                at = [float(v) for v in s[form]]
                ok = len(at) == 3 and at[2] > 0
            elif form in ("rect", "oval"):
                at = [float(v) for v in s[form]]
                ok = len(at) == 4 and at[2] > 0 and at[3] > 0
            else:
                at = [[float(a), float(b)] for a, b in s[form]]
                ok = len(at) >= (3 if form == "poly" else 2)
            flat = at if form in ("circle", "rect", "oval") else [v for pt in at for v in pt]
            ok = ok and all(math.isfinite(v) and -200 <= v <= 300 for v in flat)
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise GameError(f"Shape {i} ({name}): its {form} is not right. rect and oval are [x, y, w, h], "
                            "circle is [cx, cy, r], poly is three or more [x, y] points and line two or more, "
                            "all in squares.")
        kind = str(s.get("kind") or "thing").strip().lower()
        if kind not in _PLAN_KINDS:
            raise GameError(f"Shape {i} ({name}): kind is one of {', '.join(_PLAN_KINDS)}.")
        if s.get("smooth") and form in ("poly", "line") and len(at) <= 60:
            at = _smoothed(at, form == "poly")
        out: dict[str, Any] = {"n": i, "name": name, "kind": kind, "form": form, "at": at}
        try:
            if form == "line":
                out["wide"] = max(0.05, min(8.0, float(s.get("wide") or (0.4 if kind == "wall" else 1.0))))
            if kind == "floor" and s.get("walled"):
                out["walled"] = max(0.05, min(2.0, 0.4 if s["walled"] is True else float(s["walled"])))
        except (TypeError, ValueError):
            raise GameError(f"Shape {i} ({name}): `wide` and `walled` are numbers of squares.")
        if s.get("each") and form == "rect":
            out["each"] = True
        if s.get("steps"):
            way = _STEP_WAYS.get(str(s["steps"]).strip().lower())
            if not way or form != "rect":
                raise GameError(f"Shape {i} ({name}): `steps` is the way a straight flight goes DOWN, on a rect: "
                                "north, south, east or west (up the picture is north).")
            out["steps"] = way
        colour = s.get("colour") or s.get("color")
        if colour:
            m = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(colour).strip())
            if not m:
                raise GameError(f"Shape {i} ({name}): a colour is written like #7a5a3c.")
            out["colour"] = [int(m.group(1)[k:k + 2], 16) for k in (0, 2, 4)]
        if s.get("note"):
            out["note"] = " ".join(str(s["note"]).split())[:200]
        shapes.append(out)
    return {"width": w, "height": h, "base": base,
            "ground": " ".join(str(plan.get("ground") or "").split())[:120], "shapes": shapes}


def _plan_canvas(w: int, h: int) -> dict:
    """The picture a plan is drawn on. The painter makes only a few shapes of picture, so the plan sits in
    the middle of the one that holds it with least to spare: its name, its width and height in squares, and
    how far in the plan starts."""
    best = None
    for name, r in _RATIOS.items():
        cw, ch = (h * r, float(h)) if r >= w / h else (float(w), w / r)
        spare = cw * ch - w * h
        if best is None or spare < best[0] - 1e-9:
            best = (spare, name, cw, ch)
    _, name, cw, ch = best
    return {"ratio": name, "cw": round(cw, 4), "ch": round(ch, 4), "ox": round((cw - w) / 2, 4),
            "oy": round((ch - h) / 2, 4)}


def _shape_box(s: dict) -> tuple[float, float, float, float]:
    """The square-edged box a shape fits in: left, top, right, bottom, in squares."""
    f, a = s["form"], s["at"]
    if f in ("rect", "oval"):
        return a[0], a[1], a[0] + a[2], a[1] + a[3]
    if f == "circle":
        return a[0] - a[2], a[1] - a[2], a[0] + a[2], a[1] + a[2]
    pad = s.get("wide", 0) / 2
    xs, ys = [p[0] for p in a], [p[1] for p in a]
    return min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad


def _ground_colour(words: str) -> tuple[int, int, int]:
    """The colour of the open ground on a plan: a pale version of what it is said to be, so that whatever
    stands on it shows."""
    made = _material_of(words)
    return _mix(made, _PLAN_PALE, 0.55) if made else _PLAN_FLOOR


def _plan_colours(p: dict) -> dict[int, tuple]:
    """The colour each shape is drawn in, by its number: its own if it was given one, else a plain version
    of what its name says it is made of. Ground is drawn pale, so that a stone thing shows on a stone floor,
    and things of one material take turns at three shades of it, so that two side by side stay two."""
    ground = _ground_colour(p["ground"])
    out, seen = {}, {}
    for s in p["shapes"]:
        own = tuple(s["colour"]) if s.get("colour") else None
        made = _material_of(s["name"])
        if s["kind"] == "void":
            c = own or _PLAN_VOID
        elif s["kind"] == "floor":
            c = own or (_mix(made, _PLAN_PALE, 0.25 if made == _WATER else 0.55) if made else ground)
        elif s["kind"] == "wall":
            c = own or (_mix(made, (0, 0, 0), 0.45) if made and made != _MATERIALS[1][0] else _PLAN_WALL)
        else:
            base = own or made or (_MATERIALS[0][0] if s["kind"] == "door" else _KIND_MATERIAL["other"])
            tone = 1.0 if own else (1.0, 0.82, 1.1)[seen.get(base, 0) % 3]
            seen[base] = seen.get(base, 0) + 1
            c = tuple(min(255, int(v * tone)) for v in base)
        out[s["n"]] = c
    return out


def _is_gap(s: dict) -> bool:
    """Whether a door is only a way through a wall, with nothing in it."""
    return s["kind"] == "door" and any(w in _PLAN_GAPS for w in re.findall(r"[a-z]+", s["name"].lower()))


def _plan_picture(p: dict, long_side: int = 1536) -> tuple[bytes, dict]:
    """A checked plan drawn as a picture for the painter, and the canvas it is drawn on. Floors go down
    first, then walls, then doors, then things, each in the order given. Every shape is a flat block of its
    colour; a thing has a darker edge, and `each` draws one to a square."""
    import io
    from PIL import Image, ImageDraw
    w, h = p["width"], p["height"]
    c = _plan_canvas(w, h)
    s = max(12.0, min(96.0, long_side / max(c["cw"], c["ch"])))    # pixels to a square in the finished picture
    k = s * 2                                                      # drawn at twice the size and shrunk, for clean edges
    size = (int(round(c["cw"] * k)), int(round(c["ch"] * k)))
    ground = _ground_colour(p["ground"])
    im = Image.new("RGB", size, _PLAN_VOID if p["base"] == "void" else ground)
    colours = _plan_colours(p)

    def px(x: float, y: float) -> tuple[float, float]:
        return (c["ox"] + x) * k, (c["oy"] + y) * k

    def band(d, pts: list, wide: float, colour, square_ends: bool) -> None:
        """A strip of even width along a run of points: a wall, a path, a stream."""
        t = max(2, int(round(wide * k)))
        pts = [list(q) for q in pts]
        if square_ends and len(pts) >= 2:                          # a wall runs half its width past each end,
            for a, b in ((0, 1), (-1, -2)):                        # so that two walls meeting at a corner close it
                dx, dy = pts[a][0] - pts[b][0], pts[a][1] - pts[b][1]
                far = (dx * dx + dy * dy) ** 0.5 or 1.0
                pts[a] = [pts[a][0] + dx / far * wide / 2, pts[a][1] + dy / far * wide / 2]
        line = [px(x, y) for x, y in pts]
        d.line(line, fill=colour, width=t, joint="curve")
        if not square_ends:                                        # anything else ends rounded
            for x, y in (line[0], line[-1]):
                d.ellipse([x - t / 2, y - t / 2, x + t / 2, y + t / 2], fill=colour)

    def block(d, sh: dict, colour, dark=None, edge: int = 0, at=None) -> None:
        f, a = sh["form"], at or sh["at"]
        more = {"outline": dark, "width": edge} if dark and edge else {}
        if f == "rect":
            (x0, y0), (x1, y1) = px(a[0], a[1]), px(a[0] + a[2], a[1] + a[3])
            d.rectangle([x0, y0, x1 - 1, y1 - 1], fill=colour, **more)
        elif f == "oval":
            (x0, y0), (x1, y1) = px(a[0], a[1]), px(a[0] + a[2], a[1] + a[3])
            d.ellipse([x0, y0, x1 - 1, y1 - 1], fill=colour, **more)
        elif f == "circle":
            (x0, y0), (x1, y1) = px(a[0] - a[2], a[1] - a[2]), px(a[0] + a[2], a[1] + a[2])
            d.ellipse([x0, y0, x1 - 1, y1 - 1], fill=colour, **more)
        elif f == "poly":
            d.polygon([px(x, y) for x, y in a], fill=colour, **more)
        else:
            band(d, a, sh["wide"], colour, sh["kind"] == "wall")

    def rim(d, sh: dict, wide: float, colour) -> None:
        """A wall of even thickness along a floor's own edge, half inside it and half out."""
        f, a, t = sh["form"], sh["at"], max(2, int(round(wide * k)))
        if f == "rect":
            x0, y0, x1, y1 = a[0], a[1], a[0] + a[2], a[1] + a[3]
            for run in ([[x0, y0], [x1, y0]], [[x1, y0], [x1, y1]], [[x1, y1], [x0, y1]], [[x0, y1], [x0, y0]]):
                band(d, run, wide, colour, True)
        elif f in ("oval", "circle"):
            x0, y0, x1, y1 = _shape_box(sh)
            (a0, b0), (a1, b1) = px(x0 - wide / 2, y0 - wide / 2), px(x1 + wide / 2, y1 + wide / 2)
            d.ellipse([a0, b0, a1, b1], outline=colour, width=t)
        elif f == "poly":
            band(d, a + a[:2], wide, colour, False)

    d = ImageDraw.Draw(im)
    for sh in p["shapes"]:                                         # the ground: floors, and what is solid or outside
        if sh["kind"] in ("floor", "void"):
            block(d, sh, colours[sh["n"]])
    bare = im.copy()                                               # the floors alone, for a way through a wall
    for sh in p["shapes"]:                                         # walls: round the floors that have one, then the rest
        if sh.get("walled"):
            rim(d, sh, sh["walled"], _PLAN_WALL)
    for sh in p["shapes"]:
        if sh["kind"] == "wall":
            block(d, sh, colours[sh["n"]])
    for sh in p["shapes"]:                                         # doors, and openings where the floor shows through
        if sh["kind"] != "door":
            continue
        if _is_gap(sh):
            mask = Image.new("L", size, 0)
            block(ImageDraw.Draw(mask), sh, 255)
            im.paste(bare, (0, 0), mask)
        else:
            col = colours[sh["n"]]
            block(d, sh, col, tuple(int(v * 0.6) for v in col), max(2, int(k // 16)))
    for sh in p["shapes"]:                                         # and the things that stand in the place
        if sh["kind"] != "thing":
            continue
        col = colours[sh["n"]]
        dark, edge = tuple(int(v * 0.6) for v in col), max(2, int(k // 16))
        if sh.get("each"):
            x, y, sw, shh = sh["at"]
            inset = 0.1
            for j in range(max(1, int(round(shh)))):
                for i in range(max(1, int(round(sw)))):
                    block(d, sh, col, dark, edge, at=[x + i + inset, y + j + inset, 1 - 2 * inset, 1 - 2 * inset])
        elif sh.get("steps"):                                      # a flight: treads side by side, darker as they go down
            x, y, sw, shh = sh["at"]
            along = sw if sh["steps"] in "ew" else shh
            treads = max(3, int(round(along * 2.5)))
            for i in range(treads):
                j = i if sh["steps"] in "es" else treads - 1 - i  # the first tread drawn is the highest
                shade = tuple(min(255, int(v * (1.2 - 0.55 * i / (treads - 1)))) for v in col)
                at = ([x + j * sw / treads, y, sw / treads, shh] if sh["steps"] in "ew" else
                      [x, y + j * shh / treads, sw, shh / treads])
                block(d, sh, shade, tuple(int(v * 0.55) for v in shade), max(1, edge // 2), at=at)
            (x0, y0), (x1, y1) = px(x, y), px(x + sw, y + shh)
            d.rectangle([x0, y0, x1 - 1, y1 - 1], outline=dark, width=edge)
        else:
            block(d, sh, col, dark, edge)
    im = im.resize((size[0] // 2, size[1] // 2), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue(), dict(c, px=round(s, 2))


def _plan_where(box: tuple, w: int, h: int) -> str:
    """Where a shape lies on the plan, in words and in squares counted from the plan's top left."""
    import math
    x0, y0, x1, y1 = box
    sides = [side for side, on in (("top", y0 <= 0.35), ("bottom", y1 >= h - 0.35), ("left", x0 <= 0.35),
                                   ("right", x1 >= w - 0.35)) if on]
    if len(sides) == 4:
        return "filling the whole plan"
    if sides:
        near = "against the " + " and ".join(sides) + (" edges" if len(sides) > 1 else " edge")
    else:
        cx, cy = (x0 + x1) / 2 / w, (y0 + y1) / 2 / h
        near = (("near the top" if cy < 0.34 else "near the bottom" if cy > 0.66 else "halfway down") + ", "
                + ("on the left" if cx < 0.34 else "on the right" if cx > 0.66 else "in the middle"))
    c0, c1 = max(1, int(math.floor(x0 + 0.01)) + 1), min(w, max(1, int(math.ceil(x1 - 0.01))))
    r0, r1 = max(1, int(math.floor(y0 + 0.01)) + 1), min(h, max(1, int(math.ceil(y1 - 0.01))))
    cols = f"column {c0}" if c1 <= c0 else f"columns {c0} to {c1}"
    rows = f"row {r0}" if r1 <= r0 else f"rows {r0} to {r1}"
    return f"{near} ({cols}, {rows})"


def _plan_legend(p: dict) -> list[dict]:
    """Each shape on a plan as the painter is told of it and as Claude checks it: its number, what it is,
    its form and size in words, and where it lies."""
    w, h, out = p["width"], p["height"], []
    for s in p["shapes"]:
        x0, y0, x1, y1 = box = _shape_box(s)
        fw, fh = x1 - x0, y1 - y0
        f = s["form"]
        if f == "rect":
            form = ("a single square" if _num(fw) == _num(fh) == "1" else
                    f"a {_num(fw)}-by-{_num(fh)} strip" if max(fw, fh) >= 3 * min(fw, fh) else
                    f"a {_num(fw)}-by-{_num(fh)} block")
        elif f == "circle":
            form = f"a circle {_so_many(fw)} across"
        elif f == "oval":
            form = f"an oval {_so_many(fw)} wide and {_num(fh)} deep"
        elif f == "poly":
            form = f"an irregular shape about {_so_many(fw)} wide and {_num(fh)} deep"
        else:
            a = s["at"]
            dx, dy = abs(a[-1][0] - a[0][0]), abs(a[-1][1] - a[0][1])
            run = ("winds" if len(a) > 2 and min(fw, fh) > 2 * s["wide"] + 1 else
                   "runs left to right" if dx >= 3 * dy else "runs top to bottom" if dy >= 3 * dx else
                   "runs on a slant")
            form = f"a band {_so_many(s['wide'])} wide that {run},"
        line = f"{s['name']}: {form} {_plan_where(box, w, h)}"
        if s.get("each"):
            line += f", one in each of its {max(1, int(round(fw))) * max(1, int(round(fh)))} squares"
        if s.get("steps"):
            line += (", one straight flight of steps and nothing else, the treads side by side as the plan draws "
                     f"them, going down toward {_STEP_WORDS[s['steps']]}")
        if s.get("note"):
            line += f", {s['note']}"
        out.append({"n": s["n"], "name": s["name"], "kind": s["kind"], "line": line,
                    "squares": _label(max(0, min(w - 1, int(x0 + 0.01))), max(0, min(h - 1, int(y0 + 0.01)))) + "-"
                    + _label(max(0, min(w - 1, int(x1 - 0.01))), max(0, min(h - 1, int(y1 - 0.01))))})
    return out


def _from_above(p: dict) -> str:
    """What seeing a thing from straight above means, said with things of the kinds the plan holds: a room's
    furniture, the open air's trees and water, or both."""
    made = {_material_of(s["name"]) for s in p["shapes"]} | {_material_of(p["ground"])}
    indoors = p["base"] == "void" or any(s["kind"] in ("wall", "door", "void") or s.get("walled") for s in p["shapes"])
    outdoors = bool(made & {_PLANT, _WATER})
    said = []
    if indoors or not outdoors:
        said.append("A table is its tabletop, a chair is a small square seat, a pillar is a circle, a wall is the "
                    "flat top of the wall, a door is a narrow strip of planks across its doorway, a staircase is a "
                    "row of steps.")
    if outdoors:
        said.append("A tree is a round crown of leaves with no trunk showing, a bush is a smaller one, a boulder "
                    "is its rounded top, a fallen log lies flat, water is a flat sheet with no horizon, and a path "
                    "is bare trodden earth.")
    return " ".join(said)


def _legend_things(p: dict, legend: list[dict]) -> list[str]:
    """The things on a plan as the painter is told of them: one by one, except that four or more of the same
    name (the trees of a wood, the graves of a churchyard) are told in one line, since the plan itself shows
    where each one is."""
    shape = {s["n"]: s for s in p["shapes"]}
    groups: dict[str, list[dict]] = {}
    for e in legend:
        if e["kind"] == "thing":
            groups.setdefault(e["name"], []).append(e)
    out = []
    for name, group in groups.items():
        if len(group) < 4:
            out += [e["line"] for e in group]
            continue
        boxes = [_shape_box(shape[e["n"]]) for e in group]
        across = sorted(max(b[2] - b[0], b[3] - b[1]) for b in boxes)
        size = (f"{_num(across[0])} to {_so_many(across[-1])} across" if _num(across[0]) != _num(across[-1])
                else f"{_so_many(across[0])} across")
        form = "a circle" if all(shape[e["n"]]["form"] == "circle" for e in group) else "a shape"
        out.append(f"{name}: {len(group)} of them, each {form} {size}, every one exactly where the plan shows it "
                   "and no others")
    return out


_MAP_STYLE = ("hand-painted with visible brushwork, slightly muted natural colours and clear shapes that read "
              "well when small, like a battle map from a published adventure")
_MAP_NEVER = ("No people, no creatures, no tokens, no grid lines, no writing, no labels, no border, no compass "
              "and no scale bar.")


def _table_map_prompt(p: dict, c: dict, scene: str, style: str = "", notes: str = "") -> str:
    """What to ask the painter for with a table map's floor plan: the same request the fight map makes
    (restyle the plan where it stands, seen straight down), with walls, doors and ground of its own."""
    w, h = p["width"], p["height"]
    legend = _plan_legend(p)
    said = {k: [e["line"] for e in legend if e["kind"] == k] for k in _PLAN_KINDS}
    said["thing"] = _legend_things(p, legend)
    walls = bool(said["wall"]) or any(s.get("walled") for s in p["shapes"])
    margin = ""
    if c["ox"] > 0.01 or c["oy"] > 0.01:
        side = "left and right" if c["ox"] > 0.01 else "above and below"
        margin = (f"The plan does not fill the picture: a plain margin {_num(max(c['ox'], c['oy']))} squares "
                  f"wide lies {side} of it. Paint the margin as more of whatever it shows and put nothing in "
                  "it; squares are counted from the plan's own top left corner, not the picture's. ")
    ground = p["ground"] or "the floor of the place"
    text = ("Restyle the attached floor plan as a hand-painted battle map for a tabletop roleplaying game. "
            "It is seen straight down from above, like an architect's floor plan, with no perspective at all: "
            "every object shows only its top. " + _from_above(p) + " Nothing is drawn "
            "from the side, nothing stands up out of the picture, and nothing reaches beyond its own shape on "
            "the plan: not a base, a step, a platform, a curtain or a shadow. "
            "Keep the composition exactly as it is: every shape stays where it is, at its size and outline, "
            "and nothing is moved, turned, enlarged, added or removed. "
            f"The plan is {w} squares wide and {h} deep, counted from the top left, and each square is five "
            "feet; the squares are not drawn. " + margin)
    if said["floor"]:
        text += "These areas are kinds of ground, each painted as one surface inside its outline: " \
                + "; ".join(said["floor"]) + ". "
    if walls:
        named = sorted({s["name"] for s in p["shapes"] if s["kind"] == "wall"})
        text += ("The dark bands are walls" + (f" ({', '.join(named)[:120]})" if named else "")
                 + ", seen from above as the solid top of the wall: the same thickness all the way along, "
                 "unbroken except where the plan shows a door or an opening. ")
    if p["base"] == "void" or said["void"]:
        text += ("The near-black areas are solid rock or lie outside the place: paint them as flat darkness "
                 "with nothing in them. ")
    if said["door"]:
        text += ("Doors and openings, each exactly where the plan has it and no bigger than its strip. A door is "
                 "seen from above, edge on: a narrow strip of planks lying inside the thickness of its wall, never "
                 "a door drawn from the front and never reaching into the room: " + "; ".join(said["door"]) + ". ")
    if said["thing"]:
        rows = ("" if not any(s.get("each") for s in p["shapes"]) else
                ", and where the plan splits a block into small squares it is several of a thing, one in each "
                "small square, in neat rows")
        text += f"Each of these is one thing, painted to fill its shape{rows}: " + "; ".join(said["thing"]) + ". "
    text += ("The plan's flat colours only hint at what each thing is made of: paint every surface with real "
             "texture and leave no flat coloured patches. "
             f"Everything the plan leaves open is {ground}: paint it as one continuous surface. The small "
             "texture of the ground itself belongs there (cracks, stains, tufts, fallen leaves), but nothing "
             "stands on it that the plan does not show. Paint exactly what the plan shows and no more: every "
             "part it leaves bare stays bare, even where the place would look more balanced or more "
             "symmetrical with something there. "
             "Light the whole map evenly from straight above, bright enough to read every part of it; shadows "
             "are soft and short and lie directly under things, never to one side. "
             f"The place: {' '.join(str(scene).split())[:500] or 'the place its contents suggest'}. "
             f"Style: {' '.join(str(style).split())[:300] or _MAP_STYLE}. ")
    if str(notes).strip():
        text += " ".join(str(notes).split())[:600] + " "
    return text + _MAP_NEVER


def _map_fix_prompt(p: dict, fix: str, scene: str = "") -> str:
    """What to ask the painter for in a correcting round: the painting it made goes first, the floor plan
    second, and only what is named changes."""
    return ("The first picture is a hand-painted battle map for a tabletop roleplaying game, seen straight "
            "down from above. The second picture is the floor plan it was painted from: where the two "
            "differ in where something lies, how big it is or what shape it has, the floor plan is right. "
            "Paint the first picture again with these corrections and change nothing else: "
            + " ".join(str(fix).split())[:1500]
            + " Everything not named in the corrections stays exactly as it is in the first picture: the same "
            "style, colours, textures and light, and every other thing in the same place at the same size. "
            "The map is still seen straight down with no perspective, and nothing is added to bare ground. "
            + (f"The place: {' '.join(str(scene).split())[:300]}. " if str(scene).strip() else "")
            + _MAP_NEVER)


def _map_enlarge_prompt() -> str:
    """What to ask the painter for when a small painting that is right is to be painted again at full size:
    the same picture, thing for thing, only sharper. The painting goes first and the floor plan second.
    The painter does not copy. Told only to change nothing, it dropped scorch marks from a roof and laid a
    new surface on a road; given a list of the fine detail it might add (the grain of wood among it), it
    kept the scorch marks but put out a fire, floored the fire bowl with planks and added steam. So what
    it loses most easily is named, nothing that it might add is, and the place is not described again."""
    return ("Two pictures are attached. The first is a finished hand-painted battle map for a tabletop "
            "roleplaying game, seen from directly overhead. The second is its floor plan and only shows where "
            "things are: where the two differ, the first picture is right. Paint the first picture again at a "
            "larger size: the same painting, only sharper. Every wall, floor, door, stair, piece of furniture, "
            "object, plant, rock, path and stretch of water stays exactly where it is in the first picture, at "
            "the same size and shape, in the same colours and made of the same material. So does every fire, "
            "flame and glow, burning as it burns there. So does every mark on the ground: stains, scorch "
            "marks, cracks, rugs, tracks and shadows. Each surface stays the surface it is. The whole keeps "
            "the same hand-painted style, the same light and the same view from directly overhead. The only "
            "new paint is finer brushwork on what is already there. Add nothing, move nothing and remove "
            "nothing. " + _MAP_NEVER)


def _fence(p: dict, only: Any = None, redo: Any = None) -> list[list[float]]:
    """The patches of a map that a correcting round may change, each as left, top, right, bottom in squares:
    the [x, y, w, h] rects given in `only`, and for each shape numbered in `redo` its own box with half a
    square round it. Asking the painter to change one thing has cost another thing elsewhere, so a
    correction is fenced: only these patches are taken from what it paints."""
    w, h = p["width"], p["height"]
    boxes = []
    for r in only or []:
        try:
            x, y, rw, rh = (float(v) for v in r)
        except (TypeError, ValueError):
            raise GameError("`only` is a list of [x, y, w, h] patches, in squares from the plan's top left.")
        boxes.append((x, y, x + rw, y + rh))
    shapes = {s["n"]: s for s in p["shapes"]}
    for n in redo or []:
        try:
            x0, y0, x1, y1 = _shape_box(shapes[int(n)])
        except (KeyError, TypeError, ValueError):
            raise GameError(f"`redo` lists shapes by their numbers on the plan, 1 to {len(shapes)}: there is no {n}.")
        boxes.append((x0 - 0.5, y0 - 0.5, x1 + 0.5, y1 + 0.5))
    if len(boxes) > 12:
        raise GameError("At most 12 patches in one round.")
    out = []
    for x0, y0, x1, y1 in boxes:
        x0, y0, x1, y1 = max(0.0, x0), max(0.0, y0), min(float(w), x1), min(float(h), y1)
        if x1 - x0 < 0.25 or y1 - y0 < 0.25:
            raise GameError("A patch lies off the plan, or is less than a quarter of a square across.")
        out.append([round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3)])
    return out


def _fence_px(c: dict, size: tuple, box: list, grow: int = 0) -> tuple[int, int, int, int]:
    """A patch's box in a picture's own pixels, the picture taken to fill its canvas edge to edge."""
    sx, sy = size[0] / c["cw"], size[1] / c["ch"]
    return (int(round((c["ox"] + box[0]) * sx)) - grow, int(round((c["oy"] + box[1]) * sy)) - grow,
            int(round((c["ox"] + box[2]) * sx)) + grow, int(round((c["oy"] + box[3]) * sy)) + grow)


def _fence_reset(base, plan_png: bytes, c: dict, regions: list):
    """A painting with each fenced patch put back to the floor plan's flat colours: what the painter is
    handed in a fenced round. Restyling flat blocks where they lie is what it does best, and it is given
    nothing of the old mistake to keep."""
    import io
    from PIL import Image
    plan = Image.open(io.BytesIO(plan_png)).convert("RGB").resize(base.size, Image.LANCZOS)
    start = base.copy()
    for box in regions:
        r = _fence_px(c, base.size, box)
        start.paste(plan.crop(r), r[:2])
    return start


def _fence_merge(base, new, c: dict, regions: list):
    """The earlier painting with only its fenced patches taken from the new one, their edges faded over a
    quarter of a square so that no seam shows. Everything else is the earlier painting, pixel for pixel."""
    from PIL import Image, ImageDraw, ImageFilter
    if new.size != base.size:
        new = new.resize(base.size, Image.LANCZOS)
    soft = max(4, int(round(min(base.size[0] / c["cw"], base.size[1] / c["ch"]) / 4)))
    mask = Image.new("L", base.size, 0)
    d = ImageDraw.Draw(mask)
    for box in regions:
        d.rectangle(_fence_px(c, base.size, box, soft // 2), fill=255)
    return Image.composite(new, base, mask.filter(ImageFilter.GaussianBlur(soft / 4)))


def _map_patch_prompt(p: dict, regions: list, fix: str = "", scene: str = "", reset: bool = True) -> str:
    """What to ask the painter for in a fenced round: the painting goes first, with its patches put back to
    the plan's flat colours, and the whole plan second."""
    w, h, n = p["width"], p["height"], len(regions)
    shape = {s["n"]: s for s in p["shapes"]}

    def reaches(e: dict) -> bool:
        b = _shape_box(shape[e["n"]])
        return any(b[0] < r[2] and b[2] > r[0] and b[1] < r[3] and b[3] > r[1] for r in regions)

    there = [e["line"] for e in _plan_legend(p) if e["kind"] in ("thing", "door") and reaches(e)]
    where = "; ".join(_plan_where(tuple(r), w, h) for r in regions)
    text = ("The first picture is a hand-painted battle map for a tabletop roleplaying game, seen straight down "
            "from above. The second picture is the floor plan it was painted from. ")
    if reset:
        text += (("One patch of the map has" if n == 1 else f"{n} patches of the map have")
                 + " been cut out and replaced by the matching piece of the floor plan, in flat colours: " + where
                 + ". Paint " + ("that patch" if n == 1 else "each of those patches") + " so that it belongs to "
                 "the map: the same style, textures, colours and light as the painting around it, joined to it "
                 "without a seam. In a patch, paint exactly what its flat colours show and nothing else: each "
                 "flat block becomes the thing named for it, filling its block and no bigger, and the plain "
                 "ground colour becomes the same floor or ground the painting has beside it, with nothing "
                 "standing on it. ")
    else:
        text += ("Paint the map again, changing only " + ("this part" if n == 1 else "these parts") + " of it: "
                 + where + ". ")
    if there:
        text += "What the plan has there: " + "; ".join(there) + ". "
    if str(fix).strip():
        text += " ".join(str(fix).split())[:1500] + " "
    return (text + "Everything outside " + ("the patch" if n == 1 else "the patches") + " stays exactly as it is in "
            "the first picture, to the last detail. The map is still seen straight down with no perspective: "
            "every object shows only its top, and nothing is drawn from the side. "
            + (f"The place: {' '.join(str(scene).split())[:300]}. " if str(scene).strip() else "") + _MAP_NEVER)


def _art_name(name: str) -> str:
    """The file name of a painting, from that or from its whole /art/ address."""
    name = str(name).strip().rsplit("/", 1)[-1]
    if not _ART_NAME.fullmatch(name):
        raise GameError("Give the file name at the end of a painting's /art/ address.")
    return name


def _map_rec(name: str) -> dict:
    """What the engine kept about a table map's painting."""
    name = _art_name(name)
    path = os.path.join(MAP_DIR, name.rsplit(".", 1)[0] + ".json")
    if not os.path.exists(path):
        raise GameError(f"No table map is kept as {name}. Call map_proof with no name to list them.")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _map_file(name: str) -> str:
    """Where a table map's painting is kept, or "" if it has gone: with the art when the painter made it, and
    with the maps when the engine pieced it together from two paintings, which costs nothing and so does not
    count toward the day's limit."""
    for folder in (ART_DIR, MAP_DIR):
        path = os.path.join(folder, name)
        if os.path.exists(path):
            return path
    return ""


def _map_keep(rec: dict) -> None:
    os.makedirs(MAP_DIR, exist_ok=True)
    with open(os.path.join(MAP_DIR, rec["name"].rsplit(".", 1)[0] + ".json"), "w", encoding="utf-8") as f:
        json.dump(rec, f)


def _map_part(rec: dict, im, crop: list | None = None):
    """The plan's own part of a painting, cut out of it, or a few squares of that: the picture, and the
    squares it covers as left, top, right, bottom. The painting is taken to fill its canvas edge to edge."""
    p, c = rec["plan"], rec["canvas"]
    sx, sy = im.size[0] / c["cw"], im.size[1] / c["ch"]             # painted pixels to a square, each way
    x0, y0, x1, y1 = 0.0, 0.0, float(p["width"]), float(p["height"])
    if crop:
        try:
            cx, cy, cw, ch = (float(v) for v in crop)
        except (TypeError, ValueError):
            raise GameError("`crop` is [x, y, w, h] in squares from the plan's top left.")
        x0, y0, x1, y1 = max(x0, cx), max(y0, cy), min(x1, cx + cw), min(y1, cy + ch)
        if x1 - x0 < 0.5 or y1 - y0 < 0.5:
            raise GameError("That crop leaves nothing of the plan to look at.")
    part = im.crop((int(round((c["ox"] + x0) * sx)), int(round((c["oy"] + y0) * sy)),
                    int(round((c["ox"] + x1) * sx)), int(round((c["oy"] + y1) * sy))))
    return part, (x0, y0, x1, y1)


def _map_changes(rec: dict, before, after) -> dict:
    """Where one painting of a map differs from another painting of it, to the half square: the places,
    strongest first, each as left, top, right, bottom in squares, how many there are, and the share of the map
    that differs at all. Finer brushwork does not count: each half square is compared by its average colour,
    and has to differ by far more than the two paintings differ everywhere."""
    from PIL import Image
    p = rec["plan"]
    w, h = p["width"] * 2, p["height"] * 2
    a = _map_part(rec, before)[0].resize((w, h), Image.BOX).load()
    b = _map_part(rec, after)[0].resize((w, h), Image.BOX).load()
    far = {(x, y): sum(abs(i - j) for i, j in zip(a[x, y], b[x, y])) / 3 for y in range(h) for x in range(w)}
    usual = sorted(far.values())[len(far) // 2]
    bar = min(60.0, max(28.0, 6 * usual))                          # well clear of what repainting does to a colour
    hot = {k for k, v in far.items() if v >= bar}
    places, left = [], set(hot)
    while left:                                                    # half squares that touch are one place
        cells, stack = [], [left.pop()]
        while stack:
            cx, cy = stack.pop()
            cells.append((cx, cy))
            for n in [(cx + i, cy + j) for i in (-1, 0, 1) for j in (-1, 0, 1)]:
                if n in left:
                    left.discard(n)
                    stack.append(n)
        if len(cells) < 3 and max(far[k] for k in cells) < 2.5 * bar:   # a flicker in the corner of one square
            continue
        places.append((sum(far[k] for k in cells),
                       [min(x for x, _ in cells) / 2, min(y for _, y in cells) / 2,
                        (max(x for x, _ in cells) + 1) / 2, (max(y for _, y in cells) + 1) / 2]))
    places.sort(reverse=True)
    return {"places": [box for _, box in places[:8]], "count": len(places), "share": len(hot) / len(far)}


def _map_look(rec: dict, data: bytes, width: int = 1024, grid: bool = True, outlines: bool = True,
              crop: list | None = None) -> bytes:
    """A painting made ready for Claude to check: the plan's part of it (or a few squares of that), with the
    squares ruled and lettered and every shape of the plan outlined and numbered over the paint, so that
    anything painted off its place shows at a glance. A JPEG; it is not what the DM is given."""
    import io
    import math
    from PIL import Image, ImageDraw, ImageFont
    p = rec["plan"]
    part, (x0, y0, x1, y1) = _map_part(rec, Image.open(io.BytesIO(data)).convert("RGB"), crop)
    width = max(256, min(1600, int(width)))
    scale = width / max(part.size)
    part = part.resize((max(1, round(part.size[0] * scale)), max(1, round(part.size[1] * scale))), Image.LANCZOS)
    qx, qy = part.size[0] / (x1 - x0), part.size[1] / (y1 - y0)     # this picture's pixels to a square
    m = 20 if grid else 0                                          # room for the letters and numbers
    sheet = Image.new("RGB", (part.size[0] + m, part.size[1] + m), (28, 27, 26))
    sheet.paste(part, (m, m))
    d = ImageDraw.Draw(sheet, "RGBA")
    try:
        font = ImageFont.load_default(12)
    except TypeError:                                              # an older Pillow has one size only
        font = ImageFont.load_default()

    def at(x: float, y: float) -> tuple[float, float]:
        return m + (x - x0) * qx, m + (y - y0) * qy

    if grid:
        for gx in range(math.ceil(x0), math.floor(x1) + 1):
            x, _ = at(gx, y0)
            d.line([(x, m), (x, m + part.size[1])], fill=(0, 0, 0, 120), width=1)
            d.line([(x + 1, m), (x + 1, m + part.size[1])], fill=(255, 255, 255, 70), width=1)
        for gy in range(math.ceil(y0), math.floor(y1) + 1):
            _, y = at(x0, gy)
            d.line([(m, y), (m + part.size[0], y)], fill=(0, 0, 0, 120), width=1)
            d.line([(m, y + 1), (m + part.size[0], y + 1)], fill=(255, 255, 255, 70), width=1)
        for gx in range(math.floor(x0), math.ceil(x1)):
            if qx >= 14 or gx % 2 == 0:
                d.text((at(gx + 0.5, y0)[0], m / 2), _col(gx), fill=(235, 232, 225, 255), font=font, anchor="mm")
        for gy in range(math.floor(y0), math.ceil(y1)):
            if qy >= 14 or gy % 2 == 0:
                d.text((m / 2, at(x0, gy + 0.5)[1]), str(gy + 1), fill=(235, 232, 225, 255), font=font, anchor="mm")
    for box in rec.get("fenced") or []:                           # what a fenced round was allowed to change
        d.rectangle([*at(box[0], box[1]), *at(box[2], box[3])], outline=(255, 220, 40, 255), width=2)
    for box in rec.get("changed") or []:                          # where an enlargement left its smaller painting
        d.rectangle([*at(box[0] - 0.5, box[1] - 0.5), *at(box[2] + 0.5, box[3] + 0.5)],
                    outline=(255, 120, 30, 255), width=3)
    if outlines:
        for s in p["shapes"]:
            if s["kind"] == "void" or (s["kind"] == "floor" and not s.get("walled")):
                continue
            ink = (60, 225, 255, 235) if s["kind"] in ("wall", "floor") else (255, 60, 210, 245)
            f, a = s["form"], s["at"]
            if f == "rect":
                d.rectangle([*at(a[0], a[1]), *at(a[0] + a[2], a[1] + a[3])], outline=ink, width=2)
            elif f in ("oval", "circle"):
                bx = _shape_box(s)
                d.ellipse([*at(bx[0], bx[1]), *at(bx[2], bx[3])], outline=ink, width=2)
            elif f == "poly":
                d.line([at(x, y) for x, y in a + a[:1]], fill=ink, width=2)
            else:
                d.line([at(x, y) for x, y in a], fill=ink, width=2)
            if s["kind"] in ("thing", "door"):
                bx = _shape_box(s)
                label = str(s["n"])                                # its number sits just outside its top left corner
                wide = 7 * len(label) + 5
                tx, ty = at(bx[0], bx[1])
                tx, ty = max(m, tx - wide), max(m, ty - 14)
                d.rectangle([tx, ty, tx + wide, ty + 14], fill=(20, 20, 20, 215))
                d.text((tx + 3, ty + 1), label, fill=(255, 255, 255, 255), font=font)
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=84)
    return out.getvalue()


def _jpeg(im, quality: int = 90) -> bytes:
    import io
    out = io.BytesIO()
    im.save(out, "JPEG", quality=quality)
    return out.getvalue()


def _small(data: bytes, width: int = 1024) -> bytes:
    """A painting as it came, shrunk to a JPEG for Claude to look at."""
    import io
    from PIL import Image
    im = Image.open(io.BytesIO(data)).convert("RGB")
    if max(im.size) > width:
        im.thumbnail((width, width))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=84)
    return out.getvalue()


def paint_map(title: str = "", plan: dict | None = None, scene: str = "", style: str = "", notes: str = "",
              of: str = "", fix: str = "", size: str = "", model: str = "", prompt: str = "",
              plan_only: bool = False, only: list | None = None, redo: list | None = None,
              reset: bool = True, take: str = "") -> tuple[dict, list[bytes]]:
    """Paint a battle map for the DM's own table from a floor plan, or correct one already painted. Returns
    what was done and pictures for Claude to look at: the painting as it came, then the same with the plan's
    squares and shapes drawn over it. `of` and `fix` paint an earlier painting again with corrections, and
    `only` or `redo` fence that round to a few patches, which are first put back to the plan (reset) and
    which alone are taken from what the painter returns. `take` names another painting of the same map: the
    fenced patches are then filled with its paint and the painter is not asked at all. plan_only draws the
    plan, or the painting with its fenced patches reset, and paints nothing."""
    import io
    from PIL import Image
    earlier = _map_rec(of) if str(of).strip() else None
    if (only or redo) and not earlier:
        raise GameError("`only` and `redo` fence a correcting round: give `of`, the painting to correct.")
    if earlier and not (str(fix).strip() or str(prompt).strip() or only or redo):
        raise GameError("Say what to correct in `fix`: what is wrong and how it should be, a line to each thing. "
                        "Or fence the round with `redo` (shape numbers) or `only` ([x, y, w, h] patches).")
    if plan is None and not earlier:
        raise GameError("Give the floor plan. " + PLAN_HELP)
    p = _plan_check(plan) if plan is not None else earlier["plan"]
    picture, canvas = _plan_picture(p)
    legend = _plan_legend(p)
    regions = _fence(p, only, redo) if earlier and (only or redo) else []
    other = None
    if str(take).strip():                                      # the patches come from another painting of this map
        if not regions:
            raise GameError("`take` fills fenced patches with another painting's paint: give `of`, the painting "
                            "to patch, and `only` or `redo` for the patches.")
        other = _map_rec(take)
        if ((other["plan"]["width"], other["plan"]["height"]) != (p["width"], p["height"])
                or other["name"] == earlier["name"]):
            raise GameError("`take` names another painting of the same map: one whose plan has the same width "
                            "and height.")
        if not _map_file(other["name"]):
            raise GameError(f"The painting {other['name']} is no longer on the engine, so nothing can be taken "
                            "from it.")
    base = None
    if earlier:
        was = _map_file(earlier["name"])
        if not was:
            raise GameError(f"The painting {earlier['name']} is no longer on the engine, so it cannot be corrected.")
        base = Image.open(was).convert("RGB")
        if regions and reset and not other:                    # the patches go back to the plan's flat colours
            start = _fence_reset(base, picture, canvas, regions)
        else:
            start = base
    if earlier:
        scene, style = scene or earlier.get("scene", ""), style or earlier.get("style", "")
        title = title or earlier.get("title", "")
    title = " ".join(str(title).split())[:80] or "Untitled map"
    ask = (str(prompt).strip() or (_map_patch_prompt(p, regions, fix, scene, reset) if regions else
                                   _map_fix_prompt(p, fix, scene) if earlier else
                                   _table_map_prompt(p, canvas, scene, style, notes)))
    facts = {"title": title, "squares": [p["width"], p["height"]], "picture_shape": canvas["ratio"],
             "shapes": [f"{e['n']}. {e['name']} ({e['squares']})" for e in legend]}
    w, h = p["width"], p["height"]
    if regions:
        facts["fenced"] = [_label(min(w - 1, int(r[0] + 0.01)), min(h - 1, int(r[1] + 0.01))) + "-"
                           + _label(max(0, min(w - 1, int(r[2] - 0.01))), max(0, min(h - 1, int(r[3] - 0.01))))
                           for r in regions]
    if canvas["ox"] > 0.01 or canvas["oy"] > 0.01:
        facts["margin"] = (f"The plan is not one of the painter's picture shapes, so it sits in a "
                           f"{canvas['ratio']} picture with {_num(max(canvas['ox'], canvas['oy']))} squares "
                           "to spare on two sides; the margin is cut off when the map is finished.")
    if other:
        source = Image.open(_map_file(other["name"])).convert("RGB")
        came = _fence_merge(base, source, canvas, regions)
        data = _jpeg(came, 95)
        name = secrets.token_hex(16) + ".jpg"
        os.makedirs(MAP_DIR, exist_ok=True)
        with open(os.path.join(MAP_DIR, name), "wb") as f:     # pieced together, not painted: see _map_file
            f.write(data)
        rec = {"name": name, "title": title, "plan": p, "canvas": canvas, "asked": "", "scene": str(scene).strip()[:500],
               "style": str(style).strip()[:300], "model": "", "size": list(came.size), "made": int(time.time()),
               "of": earlier["name"], "fix": "", "fenced": regions, "took": other["name"]}
        _map_keep(rec)
        softer = max(came.size) > 1.2 * max(source.size)
        return dict(facts, painted=False, name=name, link=f"{_public_base()}/art/{name}", corrects=earlier["name"],
                    taken_from=other["name"], painted_size=list(came.size),
                    pixels_to_a_square=round(min(came.size[0] / canvas["cw"], came.size[1] / canvas["ch"]), 1),
                    next="Nothing was painted and nothing was spent. The fenced patches (yellow on the second "
                         "picture) now hold the other painting's own paint, fitted to this one, and the rest is "
                         "this painting as it was, pixel for pixel. "
                         + ("That paint comes from a smaller painting, so it is a little softer than the paint "
                            "round it. " if softer else "")
                         + "Look at each patch and its edges with map_proof (crop). When it is right, "
                         "finish_map makes the files for the table."), [_small(data), _map_look(rec, data)]
    if plan_only and regions:
        return dict(facts, painted=False, asks=ask,
                    next="This is the painting the painter would be handed, its fenced patches "
                         + ("put back to the plan" if reset else "left as they are") + ", and what it would "
                         "be asked. Nothing was painted."), [_small(_jpeg(start, 95))]
    if plan_only:
        return dict(facts, painted=False, asks=ask,
                    next="This is the plan the painter would be handed, and what it would be asked. Nothing "
                         "was painted."), [_small(picture)]
    made, limit = _painted_today()
    if made >= limit:
        raise GameError(f"The engine has painted {made} pictures in the last day, which is its limit "
                        f"(GEMINI_DAILY_IMAGES).")
    size = (str(size).strip().upper() or "2K")
    if size not in ("1K", "2K", "4K"):
        raise GameError("size is 1K, 2K or 4K.")
    began = time.time()
    before: tuple = ((_small(_jpeg(start, 95), 2048), "image/jpeg"),) if earlier else ()
    # Only the careful painter is asked, and its stand-in if it is refused: the quick ones let a plan drift.
    data, kind, used = _gemini_image(ask, canvas["ratio"], picture, model, size=size, before=before,
                                     patience=150, tries=2)
    try:
        came = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        raise GameError("The painter answered with something that is not a picture. Nothing was kept.")
    if regions:                                                # only the fenced patches are taken from it
        came = _fence_merge(base, came, canvas, regions)
        data, kind = _jpeg(came, 95), "image/jpeg"
    painted = list(came.size)
    name = secrets.token_hex(16) + "." + {"image/jpeg": "jpg", "image/webp": "webp"}.get(kind, "png")
    os.makedirs(ART_DIR, exist_ok=True)
    with open(os.path.join(ART_DIR, name), "wb") as f:
        f.write(data)
    rec = {"name": name, "title": title, "plan": p, "canvas": canvas, "asked": ask, "scene": str(scene).strip()[:500],
           "style": str(style).strip()[:300], "model": used, "size": painted, "made": int(time.time()),
           "of": earlier["name"] if earlier else "", "fix": str(fix).strip()[:1500], "fenced": regions}
    _map_keep(rec)
    drift = abs(painted[0] / painted[1] - canvas["cw"] / canvas["ch"]) / (canvas["cw"] / canvas["ch"])
    out = dict(facts, painted=True, name=name, link=f"{_public_base()}/art/{name}", model=used,
               seconds=round(time.time() - began, 1), painted_size=painted,
               pixels_to_a_square=round(min(painted[0] / canvas["cw"], painted[1] / canvas["ch"]), 1),
               painted_in_the_last_day=made + 1, daily_limit=limit,
               next=("Two pictures follow: the painting as it came, then the plan's part of it with the squares "
                     "ruled and every shape of the plan outlined and numbered. Check each shape against its "
                     "outline: place, size, form, seen from straight above, nothing added on bare ground, no "
                     "writing. Look closer with map_proof (crop). Correct with paint_map again, giving `of` "
                     "(this name) and `fix`. When it is right, finish_map makes the files for the table."))
    if earlier:
        out["corrects"] = earlier["name"]
    if regions:
        out["next"] = ("Only the fenced patches (yellow on the second picture) were taken from the painter: the "
                       "rest is the earlier painting, pixel for pixel. " + out["next"])
    if drift > 0.02:
        out["warning"] = (f"The painting came back {painted[0]} by {painted[1]}, not the shape that was asked "
                          f"for ({canvas['ratio']}), so the outlines may sit a little off the paint.")
    if out["pixels_to_a_square"] < 60 and max(painted) < 4000:
        out["next"] += (f" A square of this painting is only {int(out['pixels_to_a_square'])} pixels: once it is "
                        "right, enlarge_map paints the same map again at 4K before it is finished.")
    return out, [_small(data), _map_look(rec, data)]


def enlarge_map(name: str, size: str = "4K", plan: dict | None = None, model: str = "",
                prompt: str = "") -> tuple[dict, list[bytes]]:
    """Paint a table map again at full size once its small painting is right: the same picture, thing for
    thing, with nothing but finer brushwork added. A big plan is laid out and corrected small, where a
    painting costs about half as much and the painter keeps closer to the plan, and enlarged once at the end.
    `plan` replaces the map's plan with one of the same size, for a plan brought into line with what was
    painted. Returns what was done, where the larger painting differs from the smaller one, and pictures for
    Claude to look at: the painting as it came, then its proof with those places boxed."""
    import io
    from PIL import Image
    earlier = _map_rec(name)
    was = _map_file(earlier["name"])
    if not was:
        raise GameError(f"The painting {earlier['name']} is no longer on the engine, so it cannot be enlarged.")
    size = str(size).strip().upper() or "4K"
    if size not in ("2K", "4K"):
        raise GameError("size is 2K or 4K: the size to enlarge the painting to.")
    base = Image.open(was).convert("RGB")
    if max(base.size) >= {"2K": 2000, "4K": 4000}[size]:
        raise GameError(f"That painting is already {base.size[0]} by {base.size[1]}, so there is nothing to "
                        f"enlarge at {size}. finish_map makes the files for the table.")
    p = earlier["plan"]
    if plan is not None:
        p = _plan_check(plan)
        if (p["width"], p["height"]) != (earlier["plan"]["width"], earlier["plan"]["height"]):
            raise GameError("An enlargement keeps the map's layout: give a plan of the same width and height, "
                            "or none.")
    picture, canvas = _plan_picture(p)
    ask = str(prompt).strip() or _map_enlarge_prompt()
    made, limit = _painted_today()
    if made >= limit:
        raise GameError(f"The engine has painted {made} pictures in the last day, which is its limit "
                        f"(GEMINI_DAILY_IMAGES).")
    began = time.time()
    data, kind, used = _gemini_image(ask, canvas["ratio"], picture, model, size=size,
                                     before=((_small(_jpeg(base, 95), 2048), "image/jpeg"),), patience=150, tries=2)
    try:
        came = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        raise GameError("The painter answered with something that is not a picture. Nothing was kept.")
    painted = list(came.size)
    new = secrets.token_hex(16) + "." + {"image/jpeg": "jpg", "image/webp": "webp"}.get(kind, "png")
    os.makedirs(ART_DIR, exist_ok=True)
    with open(os.path.join(ART_DIR, new), "wb") as f:
        f.write(data)
    rec = {"name": new, "title": earlier["title"], "plan": p, "canvas": canvas, "asked": ask,
           "scene": earlier.get("scene", ""), "style": earlier.get("style", ""), "model": used, "size": painted,
           "made": int(time.time()), "of": earlier["name"], "fix": "", "fenced": [], "enlarged": True}
    seen = _map_changes(rec, base, came)
    rec["changed"] = seen["places"]
    _map_keep(rec)
    w, h = p["width"], p["height"]
    changed = []
    for x0, y0, x1, y1 in seen["places"]:                          # `only`: the place with half a square round it
        left, top = max(0.0, x0 - 0.5), max(0.0, y0 - 0.5)
        last = _label(min(w - 1, int(x1 - 0.01)), min(h - 1, int(y1 - 0.01)))
        changed.append({"squares": _label(int(x0), int(y0)) + "-" + last,
                        "only": [left, top, min(float(w), x1 + 0.5) - left, min(float(h), y1 + 0.5) - top]})
    out = {"title": rec["title"], "squares": [w, h], "picture_shape": canvas["ratio"], "painted": True, "name": new,
           "link": f"{_public_base()}/art/{new}", "enlarges": earlier["name"], "model": used,
           "seconds": round(time.time() - began, 1), "painted_size": painted, "was_size": list(base.size),
           "pixels_to_a_square": round(min(painted[0] / canvas["cw"], painted[1] / canvas["ch"]), 1),
           "painted_in_the_last_day": made + 1, "daily_limit": limit, "changed": changed}
    if changed:
        more = f" ({seen['count']} in all; the strongest are listed)" if seen["count"] > len(changed) else ""
        out["next"] = (f"Finer brushwork was asked for and nothing else, but the larger painting differs from "
                       f"the smaller one in {len(changed)} place{'s' if len(changed) != 1 else ''}{more}: `changed`, "
                       "boxed in orange on the second picture. Look at each in both paintings with map_proof "
                       "(crop: its `only`). Where a thing or a mark has gone, changed or been added, put the "
                       f"smaller painting's own paint back: paint_map with of: this name, take: {earlier['name']} "
                       "and only: the `only` of each such place, all in one call. That costs nothing and is "
                       "exact, if a little softer than the paint round it. A change that does no harm can stay. "
                       "Then finish_map makes the files for the table.")
    else:
        out["next"] = ("The larger painting differs from the smaller one nowhere beyond finer brushwork. Two "
                       "pictures follow: the painting as it came, then its proof. Look it over once, then "
                       "finish_map makes the files for the table.")
    warnings = []
    if max(painted) < 1.5 * max(base.size):
        warnings.append(f"The painter answered at {painted[0]} by {painted[1]}, hardly larger than the "
                        f"{base.size[0]} by {base.size[1]} it was given.")
    if seen["share"] > 0.08:
        warnings.append(f"The two paintings differ over {round(100 * seen['share'])}% of the map, which is far "
                        "more than finer brushwork: the painter may have drawn the map afresh. Compare them "
                        "whole before going on, and enlarge the smaller painting again if so.")
    if abs(painted[0] / painted[1] - canvas["cw"] / canvas["ch"]) / (canvas["cw"] / canvas["ch"]) > 0.02:
        warnings.append(f"The painting came back {painted[0]} by {painted[1]}, not the shape that was asked for "
                        f"({canvas['ratio']}), so the outlines may sit a little off the paint.")
    if warnings:
        out["warning"] = " ".join(warnings)
    return out, [_small(data), _map_look(rec, data)]


def map_proof(name: str = "", crop: list | None = None, grid: bool = True, outlines: bool = True,
              width: int = 1024) -> tuple[dict, list[bytes]]:
    """Look at a table map's painting again without painting anything: the plan's part of it with the squares
    ruled and the plan's shapes outlined, whole or a few squares of it (`crop` [x, y, w, h]) seen larger.
    With no name, the maps kept on the engine, newest first."""
    if not str(name).strip():
        kept = []
        if os.path.isdir(MAP_DIR):
            for f in os.listdir(MAP_DIR):
                if f.endswith(".json"):
                    try:
                        with open(os.path.join(MAP_DIR, f), encoding="utf-8") as fh:
                            r = json.load(fh)
                        kept.append({"title": r["title"], "name": r["name"], "squares": [r["plan"]["width"], r["plan"]["height"]],
                                     "made": time.strftime("%Y-%m-%d %H:%M", time.gmtime(r["made"])),
                                     **({("enlarges" if r.get("enlarged") else "corrects"): r["of"]}
                                        if r.get("of") else {}),
                                     **({"finished": True} if r.get("sheets") else {})})
                    except Exception:
                        continue
        kept.sort(key=lambda r: r["made"], reverse=True)
        return {"maps": kept[:40], "count": len(kept)}, []
    rec = _map_rec(name)
    path = _map_file(rec["name"])
    if not path:
        raise GameError(f"The painting {rec['name']} is no longer on the engine.")
    with open(path, "rb") as f:
        data = f.read()
    look = _map_look(rec, data, width, grid, outlines, crop)
    legend = _plan_legend(rec["plan"])
    if crop:                                                       # a closer look lists only what lies in it
        x0, y0, cw, ch = (float(v) for v in crop)
        x1, y1 = x0 + cw, y0 + ch
        boxes = {s["n"]: _shape_box(s) for s in rec["plan"]["shapes"]}
        legend = [e for e in legend if boxes[e["n"]][0] < x1 and boxes[e["n"]][2] > x0
                  and boxes[e["n"]][1] < y1 and boxes[e["n"]][3] > y0]
    return ({"title": rec["title"], "name": rec["name"], "link": f"{_public_base()}/art/{rec['name']}",
             "squares": [rec["plan"]["width"], rec["plan"]["height"]], "painted_size": rec.get("size"),
             "shapes": [f"{e['n']}. {e['name']} ({e['squares']})" for e in legend],
             **({"enlarges": rec["of"]} if rec.get("enlarged") else
                {"corrects": rec["of"], "taken_from": rec["took"]} if rec.get("took") else
                {"corrects": rec["of"], "fix": rec["fix"]} if rec.get("of") else {}),
             **({"cropped_to": crop} if crop else {})},
            [look])


def finish_map(name: str, px_per_square: int = 0) -> tuple[dict, list[bytes]]:
    """Make the files for the table from a painting that has been checked: the plan's part of it, sized so
    that every square is the same whole number of pixels, once clean and once with the squares ruled. Returns
    their links and the ruled one for Claude to look at."""
    import io
    from PIL import Image, ImageDraw
    rec = _map_rec(name)
    path = _map_file(rec["name"])
    if not path:
        raise GameError(f"The painting {rec['name']} is no longer on the engine.")
    p = rec["plan"]
    part, _ = _map_part(rec, Image.open(path).convert("RGB"))
    natural = min(part.size[0] / p["width"], part.size[1] / p["height"])
    try:
        px = int(px_per_square) or int(round(natural))
    except (TypeError, ValueError):
        raise GameError("px_per_square is a whole number of pixels, or 0 for the painting's own size.")
    px = max(20, min(400, px))
    clean = part.resize((p["width"] * px, p["height"] * px), Image.LANCZOS)
    ruled = clean.convert("RGBA")
    over = Image.new("RGBA", ruled.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(over)
    light = clean.convert("L").resize((1, 1), Image.BOX).getpixel((0, 0)) < 105    # a dark map takes pale lines
    ink = (255, 255, 255, 80) if light else (0, 0, 0, 105)
    thick = 1 if px < 90 else 2
    for i in range(1, p["width"]):
        d.line([(i * px, 0), (i * px, ruled.size[1])], fill=ink, width=thick)
    for j in range(1, p["height"]):
        d.line([(0, j * px), (ruled.size[0], j * px)], fill=ink, width=thick)
    ruled = Image.alpha_composite(ruled, over).convert("RGB")
    os.makedirs(MAP_DIR, exist_ok=True)
    for old in (rec.get("sheets") or {}).get("files", []):         # finishing again replaces the earlier files
        try:
            os.remove(os.path.join(MAP_DIR, old))
        except OSError:
            pass
    files = {}
    for key, im in (("clean", clean), ("with_grid", ruled)):
        files[key] = secrets.token_hex(16) + ".jpg"
        im.save(os.path.join(MAP_DIR, files[key]), "JPEG", quality=92)
    rec["sheets"] = {"files": list(files.values()), "clean": files["clean"], "with_grid": files["with_grid"],
                     "px": px, "made": int(time.time())}
    _map_keep(rec)
    base = _public_base()
    out = {"title": rec["title"], "squares": [p["width"], p["height"]], "pixels_to_a_square": px,
           "size": list(clean.size), "with_grid": f"{base}/art/{files['with_grid']}",
           "clean": f"{base}/art/{files['clean']}",
           "for_a_virtual_tabletop": (f"Use the clean file and set the grid to {px} pixels a square: the map is "
                                      f"exactly {p['width']} by {p['height']} squares, edge to edge."),
           "next": "Give the DM both links, each on a line of its own, and say which is which."}
    if px > natural * 1.25:
        out["note"] = (f"The painting has about {round(natural)} pixels to a square, so at {px} it has been "
                       "enlarged and will look soft. Paint it at size 4K for a sharper one.")
    look = ruled.copy()
    look.thumbnail((1024, 1024))
    shown = io.BytesIO()
    look.save(shown, "JPEG", quality=84)
    return out, [shown.getvalue()]


def _avg(expr: str, dice_only: bool = False) -> float:
    total = 0.0
    for sign, n, sides, flat in _TERM.findall(str(expr).replace(" ", "").lower()):
        mult = -1 if sign == "-" else 1
        if sides:
            total += mult * int(n or 1) * (int(sides) + 1) / 2
        elif not dice_only:
            total += mult * int(flat)
    return total


def _dpr(e: dict, ac: float) -> float:
    """Expected damage a round from the best attack on the sheet against a given armour class."""
    best = 0.0
    for a in e.get("attacks", []):
        try:
            p = min(0.95, max(0.05, (21 - (ac - int(a.get("to_hit", 0)))) / 20))
            best = max(best, (p * _avg(a["damage"]) + 0.05 * _avg(a["damage"], True)) * int(a.get("count", 1)))
        except (KeyError, ValueError, TypeError):
            continue
    swings = int(e.get("attacks_per_round", 1))
    total = best * swings
    extra = _once_per_turn(e)
    if extra and best > 0:
        a = max(e["attacks"], key=lambda x: int(x.get("to_hit", 0)))
        p = min(0.95, max(0.05, (21 - (ac - int(a.get("to_hit", 0)))) / 20))
        tries = swings * int(a.get("count", 1))
        total += (1 - (1 - p) ** tries) * _avg(extra)
    return total


def _once_per_turn(e: dict) -> str:
    """Extra dice a character adds to one hit a turn (Sneak Attack and the like). Taken from an attack's
    once_per_turn field, or read from the features."""
    for a in e.get("attacks", []):
        if a.get("once_per_turn"):
            return str(a["once_per_turn"])
    m = re.search(r"sneak attack\D{0,24}?(\d+d\d+)", " ".join(_strings([e.get("features"), e.get("attacks")])).lower())
    return m.group(1) if m else ""


def encounter_check(campaign: str, enemies: list[str], allies: list[str] | None = None, pc: str = "") -> dict:
    """Estimate how dangerous a fight is for the player character, from the sheets on file."""
    ents = _all(campaign, "entity")
    hero = _entity(campaign, pc) if pc else next((e for e in ents.values() if e["kind"] == "pc"), None)
    if hero is None:
        raise GameError("No player character is saved in this campaign yet.")
    if not enemies:
        raise GameError("List the enemies by name, repeating a name for each copy.")
    foes = [_entity(campaign, n) for n in enemies]
    friends = [_entity(campaign, n) for n in (allies or [])]
    foe_ac = sum(f["ac"] for f in foes) / len(foes)
    foe_hp = sum(f["max_hp"] for f in foes)
    incoming = sum(_dpr(f, hero["ac"]) for f in foes)
    outgoing = _dpr(hero, foe_ac) + sum(_dpr(a, foe_ac) for a in friends)
    rounds_to_win = foe_hp / outgoing if outgoing > 0 else 99.0
    share = 1.0 if not friends else 0.6
    # Enemies fall over the course of the fight, so on average about 60% of them are still swinging.
    loss = incoming * share * min(rounds_to_win, 20) * 0.6
    pct = loss / hero["max_hp"]
    rating = ("trivial" if pct < 0.12 else "light" if pct < 0.3 else "fair" if pct < 0.55
              else "dangerous" if pct < 0.85 else "deadly")
    advice = {
        "trivial": "The player will feel no danger. Add enemies, raise their damage, or give them terrain.",
        "light": "A skirmish. Fine as a side beat, too soft for a set piece.",
        "fair": "A fight that costs something. Right for most set pieces.",
        "dangerous": "The character could go down if it is played badly. Right for a main set piece.",
        "deadly": "The character probably loses a straight fight. Use only with a real way out or a goal "
                  "other than winning.",
    }[rating]
    swings = sum(int(f.get("attacks_per_round", 1)) for f in foes)
    out = {
        "rating": rating, "advice": advice,
        "expected_hp_lost": round(loss), "of_max_hp": hero["max_hp"], "share_of_hp": f"{round(pct * 100)}%",
        "enemy_damage_per_round_if_all_target_the_character": round(incoming, 1),
        "rounds_until_character_drops_if_focused": round(hero["max_hp"] / incoming, 1) if incoming else None,
        "party_damage_per_round": round(outgoing, 1), "rounds_to_defeat_enemies": round(rounds_to_win, 1),
        "caveat": ("Counts only the attacks written on the sheets. Spells, control effects, terrain, surprise "
                   "and enemy riders are not counted: a caster with area or control spells is stronger than "
                   "this, and enemies who grab, net or use hazards are more dangerous than this."),
    }
    if swings > 3 + 2 * len(friends):
        out["warning"] = (f"{swings} enemy attacks a round against {1 + len(friends)} on the player's side. One "
                          "character cannot answer that many; use fewer, heavier enemies.")
    if outgoing <= 0:
        out["warning"] = ("No attacks are written on the player's side's sheets, so this rating assumes they deal "
                          "no damage and is not meaningful. Add the character's attacks with save_character first.")
    return out


# ----------------------------------------------------- checks and cards

def set_check(campaign: str, who: str, skill: str, dc: int, on_failure: str, on_success: str = "") -> dict:
    """Commit the difficulty and the stakes of a player's check before they roll."""
    e = _entity(campaign, who)
    if not 1 <= dc <= 40:
        raise GameError("dc should be between 1 and 40.")
    if not on_failure.strip():
        raise GameError("Say what failure costs. If failure would change nothing, do not ask for a roll.")
    _put(campaign, "check", "pending", {"who": e["name"], "skill": skill, "dc": dc,
                                        "on_failure": on_failure, "on_success": on_success})
    return {"committed": True, "ask_player": f"Roll {skill} for {e['name']} and report the total.",
            "instruction": "Do not tell the player the difficulty. Call resolve_check with their total."}


def resolve_check(campaign: str, total: int) -> dict:
    c = _get(campaign, "check", "pending")
    if not c:
        raise GameError("No check is pending. Call set_check before the player rolls.")
    _put(campaign, "check", "pending", None)
    success = total >= c["dc"]
    margin = total - c["dc"]
    _log(campaign, "check", f"{c['who']} {c['skill']} {total} vs DC {c['dc']}: {'success' if success else 'failure'}")
    return {"who": c["who"], "skill": c["skill"], "success": success, "margin": margin,
            "result": c["on_success"] if success else c["on_failure"],
            "instruction": "This outcome was committed before the roll. Narrate it; do not soften it."}


ATTITUDES = ["hostile", "unfriendly", "wary", "neutral", "warm", "friendly", "devoted"]


def save_card(campaign: str, name: str, card: dict) -> dict:
    """A character card: want, voice, secret, signature_line, attitude, notes. Fields merge."""
    id = _slug(name)
    is_new = _get(campaign, "card", id) is None
    c = _get(campaign, "card", id, {"name": name, "attitude": "neutral", "history": []})
    c.update({k: v for k, v in card.items() if k != "history"})
    if is_new and "attitude" not in card:             # a new member starts where their faction stands
        faction = _faction_of(campaign, c)
        if faction:
            c["attitude"] = faction["attitude"]
    if c["attitude"] not in ATTITUDES:
        raise GameError(f"attitude must be one of: {', '.join(ATTITUDES)}.")
    _put(campaign, "card", id, c)
    return c


# A card was once loaded before every line a character spoke, which put a pause in front of most replies.
# It only changes through the Narrator's own calls, so one load lasts for as long as it stays in view.
CARD_REUSE = ("This card stays as shown unless you change it yourself. While you can still see it here, do "
              "not load it again this session. Load it again only if it is no longer in view.")


# What a companion's card needs before the Narrator has anybody to play. The Author writes these (see Making
# companions in author.md). A card from before they existed is finished by the Narrator, on first loading.
COMPANION_FIELDS = {
    "odd_thing": ("something strange they sincerely believe, insist on or are in the middle of, with a logic of "
                  "its own. It changes what they do in a fight, at supper and at a graveside"),
    "project": "what they are working on that has nothing to do with the adventure, in three or four steps",
    "wrong_about": "something they are sure of that is not so, or a thing they believe they are good at",
    "ties": ("what is going on right now between them and each of the others, the player character included, as "
             "a name and a line for each"),
    "when_it_is_bad": "the plain, kind, particular thing they do when a friend is hurt or it has all gone wrong",
}


def _is_companion(campaign: str, card: dict) -> bool:
    e = _get(campaign, "entity", _slug(card["name"]))
    return bool(e) and e["kind"] == "ally" and card.get("kind") != "faction"


def _companions(campaign: str) -> list[dict]:
    """The companions still alive, each with a couple of things for them to be up to this session."""
    out = []
    for e in _all(campaign, "entity").values():
        card = _get(campaign, "card", e["id"])
        if card and not e.get("dead") and _is_companion(campaign, card):
            out.append({"name": card["name"], "up_to": _draw(campaign, "companion", 2)})
    return out


def _bits(campaign: str, limit: int = 12) -> list[str]:
    """The running jokes, oldest first, as bare text: session_start has little room to spare."""
    return [e["text"] for e in _journal(campaign) if e["kind"] == "bit"][-limit:]


def get_card(campaign: str, name: str) -> dict:
    c = _get(campaign, "card", _slug(name))
    if c is None:
        known = ", ".join(v["name"] for v in _all(campaign, "card").values()) or "none yet"
        raise GameError(f"No card for '{name}'. Known: {known}. Create one with save_card before voicing them.")
    out = {**c, "instruction": "Play the want, the voice and the secret. Never state the secret outright.",
           "reuse": CARD_REUSE}
    faction = _faction_of(campaign, c)
    if faction:
        out["faction_standing"] = {"faction": faction["name"], "attitude": faction["attitude"],
                                   "wants": faction.get("want", "")}
    if c.get("kind") == "faction":
        out["members"] = [f"{x['name']} ({x['attitude']})" for x in _members(campaign, c)]
        out["instruction"] = ("A group, not a person. Its attitude is where its members start, and how its "
                              "strangers treat the character.")
    elif _is_companion(campaign, c):
        out["instruction"] = ("Play them as a friend at the table would: see Companions in the playbook. The odd "
                              "thing, the project and the ties show in every scene. The want sits underneath. Never "
                              "state the secret outright or hint that there is one.")
        if c.get("signature_line"):
            out["signature_line_note"] = "The player has heard it by now. Do not say it again."
        missing = {k: v for k, v in COMPANION_FIELDS.items() if not c.get(k)}
        if missing:
            out["unfinished"] = {
                "why": ("This companion's card lacks the parts that make them somebody. Played from this they come "
                        "out capable, wounded and dull. Before you voice them, make up what is missing so that it "
                        "fits the rest of the card and everything the player has already seen of them, and save it "
                        "with save_card. Say nothing about this to the player."),
                "missing": missing}
    mem = [_jline(e) for e in _journal(campaign) if _about(e, c["name"])][-8:]
    if mem:
        out["remembers_from_play"] = mem
    return out


def _short(text: Any, limit: int) -> str:
    """Text on one line, cut at a word if it runs past the limit."""
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    return s[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.") + "..."


CAST_NOTE = ("These are summaries. Before you write about someone, change their card or bring them back, read "
             "the whole card with get_card: voice, secret, notes and what they remember from play.")


def _card_summary(c: dict) -> dict:
    """A card in a line or two, for the Author's and Reviewer's briefs. Whole cards made a brief too large
    for a chat to take in one piece once a campaign had a couple of dozen people; get_card has the rest."""
    out = {"name": c["name"], "attitude": c["attitude"]}
    if c.get("kind") == "faction":
        out["kind"] = "faction"
    if c.get("faction"):
        out["faction"] = c["faction"]
    who = _short(c.get("role") or c.get("notes"), 140)
    if who:
        out["who"] = who
    if c.get("want"):
        out["want"] = _short(c["want"], 120)
    return out


def adjust_attitude(campaign: str, name: str, steps: int, reason: str) -> dict:
    id = _slug(name)
    c = _get(campaign, "card", id)
    if c is None:
        raise GameError(f"No card for '{name}'.")
    i = max(0, min(len(ATTITUDES) - 1, ATTITUDES.index(c["attitude"]) + steps))
    c["attitude"] = ATTITUDES[i]
    c["history"] = (c.get("history", []) + [reason])[-12:]
    _put(campaign, "card", id, c)
    _log(campaign, "attitude", f"{c['name']} is now {c['attitude']}: {reason}")
    out = {"name": c["name"], "attitude": c["attitude"], "remembers": c["history"]}
    if c.get("kind") == "faction":                    # members with no history of their own move with the group
        moved = []
        for mem in _members(campaign, c):
            if not mem.get("history"):
                j = max(0, min(len(ATTITUDES) - 1, ATTITUDES.index(mem["attitude"]) + steps))
                mem["attitude"] = ATTITUDES[j]
                _put(campaign, "card", _slug(mem["name"]), mem)
                moved.append(mem["name"])
        out["members_who_followed"] = moved
        out["note"] = "Word travels. Members the character has dealt with personally keep their own view."
    return out


# ------------------------------------------------------- time and clocks

def set_clock(campaign: str, name: str, segments: int, steps: list[str],
              hours_per_segment: float = 0, filled: int = 0) -> dict:
    """A villain plan or looming threat. Each step is what happens in the world when that segment fills."""
    if len(steps) != segments:
        raise GameError("Give exactly one step per segment: what visibly changes in the world when it fills.")
    c = {"name": name, "segments": segments, "filled": filled, "steps": steps,
         "hours_per_segment": hours_per_segment, "progress_hours": 0.0}
    _put(campaign, "clock", _slug(name), c)
    return c


def _tick(campaign: str, id: str, c: dict, n: int, reason: str) -> list[dict]:
    fired = []
    for _ in range(n):
        if c["filled"] >= c["segments"]:
            break
        fired.append({"clock": c["name"], "segment": c["filled"] + 1, "of": c["segments"],
                      "what_happens": c["steps"][c["filled"]]})
        c["filled"] += 1
    _put(campaign, "clock", id, c)
    for f in fired:
        _log(campaign, "clock", f"{f['clock']} {f['segment']}/{f['of']} ({reason}): {f['what_happens']}")
    return fired


def tick_clock(campaign: str, name: str, segments: int = 1, reason: str = "") -> dict:
    id = _slug(name)
    c = _get(campaign, "clock", id)
    if c is None:
        raise GameError(f"No clock '{name}'. Known: {', '.join(_all(campaign, 'clock')) or 'none'}.")
    fired = _tick(campaign, id, c, segments, reason)
    return {"consequences": fired, "instruction": _consequence_rule(fired)}


def _consequence_rule(fired: list[dict]) -> str:
    if not fired:
        return "No clock advanced."
    return ("These things have now happened in the world. They are not optional and cannot be undone by "
            "narration. Show their effects the next time the player could plausibly notice them.")


def advance_time(campaign: str, hours: float, reason: str) -> dict:
    """Time passing is what lets villains act. Call it for travel, rests, research and waiting."""
    m = _meta(campaign)
    m["world_hours"] += hours
    _put(campaign, "meta", "meta", m)
    fired = []
    for id, c in _all(campaign, "clock").items():
        per = c.get("hours_per_segment") or 0
        if per <= 0 or c["filled"] >= c["segments"]:
            continue
        c["progress_hours"] += hours
        n = int(c["progress_hours"] // per)
        c["progress_hours"] -= n * per
        if n:
            fired += _tick(campaign, id, c, n, reason)
        else:
            _put(campaign, "clock", id, c)
    out = {"world_hours": round(m["world_hours"], 1), "consequences": fired,
           "instruction": _consequence_rule(fired)}
    ended = _expire_timed_conditions(campaign) if hours >= 0.02 else []
    if ended:
        out["conditions_ended"] = ended
    return out


def rest(campaign: str, kind: str) -> dict:
    if kind not in ("short", "long"):
        raise GameError("kind must be short or long.")
    restored = []
    for id, e in _all(campaign, "entity").items():
        if e["kind"] not in ("pc", "ally") or e.get("dead"):
            continue
        for r in e.get("resources", {}).values():
            if kind == "long" or r.get("recharge", "long") == "short":
                r["current"] = r.get("max", 0)
        if kind == "long":
            e["hp"] = e["max_hp"]
            if "max_slots" in e:
                e["slots"] = dict(e["max_slots"])
            tired = _exhaustion(e)
            e["conditions"], e["condition_info"] = [], {}
            if tired > 1:
                e["conditions"].append(f"exhaustion {tired - 1}")
            e["stable"] = False
            e["death"] = {"successes": 0, "failures": 0}
            restored.append(e["name"])
        _put(campaign, "entity", id, e)
    out = advance_time(campaign, 8 if kind == "long" else 1, f"{kind} rest")
    out["restored"] = restored
    if kind == "short":
        out["note"] = ("Short rest: features that recharge on a short rest are restored. The player spends "
                       "hit dice and rolls them; record the result with heal.")
    return out


# ------------------------------------------------------ character library
#
# One master sheet per player character, kept apart from every campaign. A new campaign takes a rested
# copy. The master changes only when the player says so, so a death or a bad turn in one game never
# reaches the library by accident.

LIBRARY = "~library"
_PLAY_STATE = ("_from", "dead", "stable", "condition_info", "concentrating", "library")


def _fresh(sheet: dict) -> dict:
    """A copy of a sheet with everything from play wiped: full hit points, slots and resources."""
    e = json.loads(json.dumps({k: v for k, v in sheet.items() if k not in _PLAY_STATE}))
    e.update({"kind": "pc", "hp": e["max_hp"], "temp_hp": 0, "conditions": [],
              "death": {"successes": 0, "failures": 0}})
    if "max_slots" in e:
        e["slots"] = dict(e["max_slots"])
    for r in e.get("resources", {}).values():
        r["current"] = r.get("max", 0)
    return e


def _library_line(e: dict) -> dict:
    info = e.get("library", {})
    line = {"name": e["name"], "class": e.get("class", ""), "level": e.get("level", ""),
            "species": e.get("species", ""), "max_hp": e["max_hp"], "ac": e.get("ac", 10),
            "updated": info.get("updated", ""), "from_campaign": info.get("from_campaign", "")}
    if info.get("retired"):
        line["retired"] = True
    return {k: v for k, v in line.items() if v != ""}


def library_save(name: str, sheet: dict | None = None, from_campaign: str = "") -> dict:
    """Put a character in the library, or update the one there. Either pass the sheet (fields merge over
    what is stored) or name a campaign to take that campaign's current version of the character."""
    id = _slug(name)
    if not id:
        raise GameError("Name the character.")
    old = _get(LIBRARY, "character", id)
    if from_campaign:
        src = _get(from_campaign, "entity", id)
        if src is None or src.get("kind") != "pc":
            raise GameError(f"No player character called '{name}' in campaign '{from_campaign}'.")
        if src.get("dead"):
            raise GameError(f"{src['name']} died in '{from_campaign}'. The library copy is unchanged. To stop "
                            "offering this character for new games, use library_retire.")
        new = _fresh(src)
    elif sheet:
        merged = {**(old or {}), **sheet, "id": id, "name": (old or {}).get("name", name)}
        if "max_hp" not in merged:
            raise GameError("The sheet needs max_hp (and ac) at least. Pass the whole sheet the first time.")
        merged.setdefault("ac", 10)
        for key, default in (("attacks", []), ("saves", {}), ("init", 0)):
            merged.setdefault(key, default)
        for r in merged.get("resources", {}).values():
            r.setdefault("recharge", "long")
        new = _fresh(merged)
    else:
        raise GameError("Pass the character's sheet, or from_campaign to copy the version in that campaign.")
    new["library"] = {"updated": time.strftime("%Y-%m-%d", time.gmtime()),
                      "from_campaign": from_campaign or (old or {}).get("library", {}).get("from_campaign", "")}
    if old:
        _put(LIBRARY, "previous", id, old)      # one step of undo
    _put(LIBRARY, "character", id, new)
    _recognise_reactions(new)
    _put(LIBRARY, "character", id, new)
    out = {"saved_to_library": _library_line(new), "fields_on_file": sorted(k for k in new if k != "library")}
    if new.get("reactions"):
        out["reactions_the_engine_will_offer"] = [r["name"] for r in new["reactions"]]
    gaps = sheet_check(new)
    if gaps:
        out["sheet_is_missing"] = gaps
    if old and (str(old.get("level", "")), old["max_hp"]) != (str(new.get("level", "")), new["max_hp"]):
        out["changed"] = (f"Was level {old.get('level', '?')} with {old['max_hp']} hit points; now level "
                          f"{new.get('level', '?')} with {new['max_hp']}.")
    if old:
        out["undo"] = "The earlier version is kept. Call library_restore_previous to put it back."
    return out


def library_restore_previous(name: str) -> dict:
    id = _slug(name)
    prev, cur = _get(LIBRARY, "previous", id), _get(LIBRARY, "character", id)
    if not prev:
        raise GameError(f"No earlier version of '{name}' is kept.")
    _put(LIBRARY, "character", id, prev)
    _put(LIBRARY, "previous", id, cur)
    return {"restored": _library_line(prev)}


def character_library(name: str = "") -> dict:
    """List the characters in the library, or give one character's full sheet."""
    if name:
        e = _get(LIBRARY, "character", _slug(name))
        if e is None:
            known = ", ".join(c["name"] for c in _all(LIBRARY, "character").values() if c) or "none yet"
            raise GameError(f"No character called '{name}' in the library. In it: {known}.")
        playing = [c for c in _campaign_names() if (_get(c, "entity", e["id"]) or {}).get("kind") == "pc"]
        return {"character": e, "in_campaigns": playing}
    chars = [_library_line(e) for e in _all(LIBRARY, "character").values() if e]
    return {"characters": sorted(chars, key=lambda c: c["name"]),
            "note": "Each new campaign takes a fully rested copy. The library copy changes only when the "
                    "player asks, with library_save."}


def library_retire(name: str, retired: bool = True) -> dict:
    """Stop offering a character for new campaigns without deleting them. Reversible."""
    e = _get(LIBRARY, "character", _slug(name))
    if e is None:
        raise GameError(f"No character called '{name}' in the library.")
    e.setdefault("library", {})["retired"] = retired
    _put(LIBRARY, "character", e["id"], e)
    return {"character": e["name"], "retired": retired}


def _library_backfill(campaign: str) -> list[str]:
    """Any player character in this campaign who is not in the library yet is added, so nobody is lost."""
    added = []
    if campaign not in _campaign_names():       # scratch and archived campaigns do not feed the library
        return added
    for e in _all(campaign, "entity").values():
        if e.get("kind") == "pc" and not e.get("dead") and _get(LIBRARY, "character", e["id"]) is None:
            new = _fresh(e)
            new["library"] = {"updated": time.strftime("%Y-%m-%d", time.gmtime()), "from_campaign": campaign}
            _put(LIBRARY, "character", e["id"], new)
            added.append(e["name"])
    return added


def _library_drift(campaign: str) -> str | None:
    """Say so, once per level, when a character has grown past their library copy."""
    m = _meta(campaign)
    for e in _all(campaign, "entity").values():
        lib = _get(LIBRARY, "character", e["id"]) if e.get("kind") == "pc" and not e.get("dead") else None
        if not lib:
            continue
        now, was = (str(e.get("level", "")), e["max_hp"]), (str(lib.get("level", "")), lib["max_hp"])
        if now != was and m.get("library_asked") != list(now):
            m["library_asked"] = list(now)
            _put(campaign, "meta", "meta", m)
            return (f"{e['name']} is level {now[0] or '?'} with {now[1]} hit points in this campaign; the library "
                    f"copy is level {was[0] or '?'} with {was[1]}. Ask the player once whether new campaigns "
                    f"should start from this version. If yes, call library_save with name '{e['name']}' and "
                    f"from_campaign '{campaign}'.")
    return None


# ------------------------------------------------------------ lore shelf
#
# Books and notes for a published or home-made setting, kept per setting and shared by every campaign
# played in it. They live in their own file so game backups stay small.

UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
_STOP = set("a about an and are as at be but by can do does for from has have how i in is it its of on or "
            "rule rules tell that the their there this to was what when where which who whom why will with "
            "work works".split())


def _lore_db() -> tuple[sqlite3.Connection, bool]:
    """Open the shelf. The second value says whether full-text search is available."""
    con = sqlite3.connect(_home("lore.db"))
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS book (shelf TEXT, slug TEXT, data TEXT, PRIMARY KEY (shelf, slug));
        CREATE TABLE IF NOT EXISTS ticket (token TEXT PRIMARY KEY, shelf TEXT, expires REAL);
        """
    )
    try:
        # Book titles and headings are searched too, and count for more than body text.
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5("
                    "shelf UNINDEXED, book, place, text, tokenize='porter unicode61')")
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='lore'").fetchone():   # the first layout
            with con:
                con.execute("INSERT INTO passages (shelf, book, place, text) SELECT shelf, book, place, text FROM lore")
                con.execute("DROP TABLE lore")
        return con, True
    except sqlite3.OperationalError:
        con.execute("CREATE TABLE IF NOT EXISTS lore_plain (shelf TEXT, book TEXT, place TEXT, text TEXT)")
        return con, False


def _shelf_name(setting: str) -> str:
    """'Ravenloft: Barovia' and 'Ravenloft - the Mists' share the shelf 'ravenloft'."""
    head = re.split(r"\s+[—–-]\s+|[:(,.;]", setting.strip(), maxsplit=1)[0]
    return _slug(head)[:40]


def _shelf_for(name: str) -> str:
    """Accepts a campaign name or a setting name."""
    n = _get(name, "setting", "notes") if name else None
    if n and n.get("setting"):
        return n.get("shelf") or _shelf_name(n["setting"])
    shelf = _shelf_name(name or "")
    if not shelf:
        raise GameError("Name the campaign or the setting.")
    return shelf


def _tidy(text: str) -> str:
    text = text.replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)          # words split across lines
    text = re.sub(r"[ \t ]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def _chunk(parts: list[tuple[str, str]], size: int = 1600, by_section: bool = True) -> list[tuple[str, str]]:
    """Cut (place, text) parts into passages of about `size` characters, breaking at sentence ends.
    by_section starts a new passage at each new place (headings); pages of a PDF run together instead."""
    out, buf, start, last = [], "", "", ""

    def flush() -> None:
        nonlocal buf
        if buf.strip():
            out.append((start if start == last or not last else f"{start} to {last}", buf.strip()))
        buf = ""

    for place, text in parts:
        if by_section and buf and place != last:
            flush()
        for piece in re.split(r"(?<=[.!?])\s+|\n", _tidy(text)):
            piece = piece.strip()
            if not piece:
                continue
            while len(piece) > size:                      # a run with no sentence ends: cut it hard
                if buf:
                    flush()
                start = last = place
                buf = piece[:size]
                flush()
                piece = piece[size:]
            if not buf:
                start = place
            if len(buf) + len(piece) > size:
                flush()
                start = place
            buf += (" " if buf else "") + piece
            last = place
    flush()
    return out


def _store_book(shelf: str, title: str, parts: list[tuple[str, str]], extra: dict | None = None) -> dict:
    title = " ".join(title.split())[:120]
    if not title:
        raise GameError("The book needs a title.")
    by_section = not (extra or {}).get("pages")
    chunks = _chunk(parts, by_section=by_section)
    if not chunks:
        raise GameError(f"No readable text found in '{title}'.")
    slug = _slug(title)
    con, fts = _lore_db()
    table = "passages" if fts else "lore_plain"
    with con:
        con.execute(f"DELETE FROM {table} WHERE shelf=? AND book=?", (shelf, title))
        con.executemany(f"INSERT INTO {table} (shelf, book, place, text) VALUES (?,?,?,?)",
                        [(shelf, title, place, text) for place, text in chunks])
        rec = {"shelf": shelf, "title": title, "passages": len(chunks),
               "characters": sum(len(t) for _, t in chunks), "added": time.strftime("%Y-%m-%d", time.gmtime()),
               **(extra or {})}
        con.execute("INSERT OR REPLACE INTO book VALUES (?,?,?)", (shelf, slug, json.dumps(rec)))
    con.close()
    return rec


_SUBHEADS = {"actions", "traits", "bonus actions", "reactions", "legendary actions", "overview", "description",
             "notes", "tactics", "lair", "history", "appearance", "personality"}


def _sections(text: str) -> list[tuple[str, str]]:
    """Split notes on markdown-style headings so each passage can say where it came from."""
    parts, place, buf = [], "", []
    above: dict[int, str] = {}                           # the latest heading at each level
    for line in text.splitlines():
        m = re.match(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if m:
            if buf:
                parts.append((place, "\n".join(buf)))
            level, head = len(m.group(1)), m.group(2)[:80]
            above = {k: v for k, v in above.items() if k < level}
            if head.lower() in _SUBHEADS and above:      # 'Actions' means little without whose
                place = f"{above[max(above)]}: {head}"[:80]
            else:
                place = head
                above[level] = head
            buf = []
        else:
            buf.append(line)
    if buf:
        parts.append((place, "\n".join(buf)))
    return parts


def lore_add(setting: str, title: str, text: str) -> dict:
    """Put notes or a pasted chapter on a setting's shelf. A book with the same title is replaced."""
    shelf = _shelf_for(setting)
    parts = _sections(text)
    rec = _store_book(shelf, title, parts, {"contents": [p for p, _ in parts if p][:60]})
    return {"saved": rec["title"], "shelf": shelf, "passages": rec["passages"]}


def _strip_tags(html: str) -> str:
    import html as _html
    html = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    html = re.sub(r"(?i)<(br|/p|/div|/h[1-6]|/li|/tr)\b[^>]*>", "\n", html)
    return _html.unescape(re.sub(r"<[^>]+>", " ", html))


def _outline(reader: Any) -> list[str]:
    titles: list[str] = []

    def walk(items: Any, depth: int) -> None:
        for it in items:
            if isinstance(it, list):
                if depth < 2:
                    walk(it, depth + 1)
            elif getattr(it, "title", None) and len(titles) < 80:
                titles.append(("  " * depth) + str(it.title).strip()[:80])

    try:
        walk(reader.outline, 0)
    except Exception:
        pass
    return titles


def ocr_available() -> bool:
    """Whether this server can read scanned pages: it needs the tesseract program and two libraries."""
    import shutil
    if not shutil.which("tesseract"):
        return False
    try:
        import pypdfium2  # noqa: F401
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return True


def _ocr_pages(path: str, numbers: list[int], progress: Any = None) -> dict[int, str]:
    """Recognise the text on the given pages (1-based) of a PDF. Pages are drawn one at a time and read
    by a few tesseract processes side by side."""
    import concurrent.futures as cf
    import pypdfium2 as pdfium
    import pytesseract
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")       # one core per page; the pool supplies the rest
    workers = max(1, min(4, os.cpu_count() or 1))
    out: dict[int, str] = {}

    def read(img: Any) -> str:
        try:
            return pytesseract.image_to_string(img, lang="eng", config="--psm 3", timeout=180)
        except Exception:
            return ""

    pdf = pdfium.PdfDocument(path)
    try:
        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            waiting: dict[Any, int] = {}
            done = 0
            for n in numbers:
                try:
                    page = pdf[n - 1]
                    width = page.get_width()             # points; aim for about 1,800 pixels across
                    scale = max(1.5, min(3.2, 1800 / max(width, 1)))
                    img = page.render(scale=scale, grayscale=True).to_pil()
                except Exception:
                    out[n] = ""
                    continue
                waiting[pool.submit(read, img)] = n
                if len(waiting) >= workers * 2:          # do not hold many page images in memory
                    finished, _ = cf.wait(waiting, return_when=cf.FIRST_COMPLETED)
                    for f in finished:
                        out[waiting.pop(f)] = f.result()
                        done += 1
                    if progress:
                        progress(done, len(numbers))
            for f in cf.as_completed(list(waiting)):
                out[waiting[f]] = f.result()
                done += 1
                if progress:
                    progress(done, len(numbers))
    finally:
        pdf.close()
    return out


def lore_add_file(shelf: str, filename: str, path: str, progress: Any = None) -> dict:
    """Read an uploaded book (PDF, EPUB, Word, text, markdown or HTML) and put it on the shelf. Pages of
    a PDF that are only pictures of text are read by text recognition. progress(done, total) is called
    as scanned pages are read."""
    import zipfile
    stem, ext = os.path.splitext(os.path.basename(filename))
    title = re.sub(r"[_\s]+", " ", stem).strip() or "Untitled"
    ext = ext.lower()
    extra: dict[str, Any] = {"file": os.path.basename(filename)[:120]}
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise GameError("This server cannot read PDFs yet (pypdf is not installed).")
        try:
            reader = PdfReader(path)
            if reader.is_encrypted:
                reader.decrypt("")
            pages = len(reader.pages)
        except Exception as ex:
            raise GameError(f"Could not open '{filename}' as a PDF: {ex}")
        texts: dict[int, str] = {}
        for i, page in enumerate(reader.pages, 1):
            try:
                texts[i] = page.extract_text() or ""
            except Exception:
                texts[i] = ""
        blank = [i for i, t in texts.items() if len(t.strip()) < 40]
        recognised = 0
        if blank and ocr_available():
            for i, t in _ocr_pages(path, blank, progress).items():
                if len(t.strip()) >= 40:
                    texts[i] = t
                    recognised += 1
        parts = [(f"p. {i}", texts[i]) for i in sorted(texts) if len(texts[i].strip()) >= 40]
        empty = pages - len(parts)
        extra.update({"pages": pages, "pages_without_text": empty, "contents": _outline(reader)})
        if recognised:
            extra["pages_read_by_text_recognition"] = recognised
            extra["note"] = ("Read from a scan. Expect some misread words, and do not trust numbers taken "
                             "from tables or stat blocks.")
        if blank and not ocr_available():
            if not parts:
                raise GameError(f"'{filename}' is a scan with no text layer, and this server cannot read "
                                "scans yet.")
            extra["warning"] = (f"{len(blank)} of {pages} pages are scans with no text layer and were "
                                "skipped: this server cannot read scans yet.")
        elif not parts:
            raise GameError(f"No readable text found in '{filename}', even with text recognition. The scan "
                            "may be too faint or not in English.")
        elif empty > pages / 2:
            extra["warning"] = (f"Only {len(parts)} of {pages} pages gave readable text. The scan may be poor.")
    elif ext in (".txt", ".md", ".markdown"):
        with open(path, encoding="utf-8", errors="replace") as f:
            parts = _sections(f.read())
        extra["contents"] = [p for p, _ in parts if p][:60]
    elif ext in (".html", ".htm"):
        with open(path, encoding="utf-8", errors="replace") as f:
            parts = [("", _strip_tags(f.read()))]
    elif ext == ".docx":
        try:
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml").decode("utf-8", "replace")
        except Exception as ex:
            raise GameError(f"Could not open '{filename}' as a Word file: {ex}")
        xml = re.sub(r"</w:p>", "\n", xml)
        parts = [("", _strip_tags(xml))]
    elif ext == ".epub":
        parts = []
        try:
            with zipfile.ZipFile(path) as z:
                for name in sorted(n for n in z.namelist() if n.lower().endswith((".xhtml", ".html", ".htm"))):
                    raw = z.read(name).decode("utf-8", "replace")
                    head = re.search(r"(?is)<h[1-3][^>]*>(.*?)</h[1-3]>", raw)
                    place = " ".join(_strip_tags(head.group(1)).split())[:80] if head else ""
                    parts.append((place, _strip_tags(raw)))
        except Exception as ex:
            raise GameError(f"Could not open '{filename}' as an EPUB: {ex}")
        extra["contents"] = [p for p, _ in parts if p][:80]
    else:
        raise GameError(f"'{ext or filename}' is not a kind of file the shelf can read. Use PDF, EPUB, Word "
                        "(.docx), text, markdown or HTML.")
    return _store_book(shelf, title, parts, extra)


# Books are read in the background, one at a time, so a long scan does not hold a web request open.
_jobs: dict[str, dict] = {}
_job_queue: Any = None
_job_lock = threading.Lock()


def _job_public(j: dict) -> dict:
    return {k: j[k] for k in ("id", "filename", "status", "detail", "result") if j.get(k) is not None}


def _save_job(j: dict) -> None:
    side = j["path"] + ".job.json"
    if j["status"] in ("done", "failed"):
        for f in (side, j["path"]):
            if os.path.exists(f):
                os.remove(f)
        return
    with open(side, "w") as f:
        json.dump({k: j[k] for k in ("id", "shelf", "token", "filename", "path", "created", "player")}, f)


def _job_worker() -> None:
    while True:
        j = _job_queue.get()
        j["status"], j["detail"] = "reading", "Reading the book."
        last = [0.0]

        def progress(done: int, total: int, j: dict = j) -> None:
            if time.time() - last[0] > 1 or done == total:
                last[0] = time.time()
                j["detail"] = f"Recognising text on scanned pages: {done} of {total}."

        try:
            with as_player(j["player"]):                 # this thread serves everyone, a book at a time
                rec = lore_add_file(j["shelf"], j["filename"], j["path"], progress)
            j["result"] = {k: rec[k] for k in ("title", "passages", "pages", "pages_read_by_text_recognition",
                                               "warning", "note") if rec.get(k)}
            j["status"], j["detail"] = "done", ""
        except GameError as ex:
            j["status"], j["detail"] = "failed", str(ex)
        except Exception as ex:                          # a bad file must not stop the queue
            j["status"], j["detail"] = "failed", f"Could not read that file: {ex}"
        try:
            _save_job(j)
        except OSError:
            pass


def submit_book(shelf: str, filename: str, path: str, token: str = "", job_id: str = "") -> dict:
    """Queue an uploaded file to be read onto a shelf. Returns at once; book_jobs reports progress."""
    global _job_queue
    with _job_lock:
        if _job_queue is None:
            import queue
            _job_queue = queue.Queue()
            threading.Thread(target=_job_worker, daemon=True, name="book-reader").start()
        for old in [k for k, v in _jobs.items() if v["status"] in ("done", "failed")
                    and time.time() - v["created"] > 86400]:
            _jobs.pop(old)
        j = {"id": job_id or secrets.token_hex(6), "shelf": shelf, "token": token, "filename": filename,
             "path": path, "status": "queued", "detail": "Waiting its turn.", "result": None,
             "created": time.time(), "player": PLAYER.get()}
        _jobs[j["id"]] = j
    _save_job(j)
    _job_queue.put(j)
    return _job_public(j)


def book_jobs(shelf: str = "", token: str = "") -> list[dict]:
    found = [j for j in _jobs.values() if j["player"] == PLAYER.get()
             and (not shelf or j["shelf"] == shelf) and (not token or j["token"] == token)]
    return [_job_public(j) for j in sorted(found, key=lambda j: j["created"])]


def resume_jobs() -> int:
    """After a restart, pick up any upload that was still waiting or being read."""
    n = 0
    if not os.path.isdir(UPLOAD_DIR):
        return 0
    for name in sorted(os.listdir(UPLOAD_DIR)):
        full = os.path.join(UPLOAD_DIR, name)
        if name.endswith(".job.json"):
            try:
                with open(full) as f:
                    j = json.load(f)
                if os.path.exists(j["path"]) and j["id"] not in _jobs:
                    with as_player(j.get("player", "")):
                        submit_book(j["shelf"], j["filename"], j["path"], j.get("token", ""), j["id"])
                    n += 1
                elif not os.path.exists(j["path"]):
                    os.remove(full)
            except (OSError, ValueError, KeyError):
                continue
        elif not os.path.exists(full + ".job.json") and time.time() - os.path.getmtime(full) > 3600:
            os.remove(full)                              # an upload that never finished arriving
    return n


def _books(shelf: str) -> list[dict]:
    con, _ = _lore_db()
    rows = con.execute("SELECT data FROM book WHERE shelf=? AND slug NOT LIKE '~%' ORDER BY slug",
                       (shelf,)).fetchall()
    con.close()
    return [json.loads(r[0]) for r in rows]


def lore_shelf(name: str, book: str = "") -> dict:
    """What is on the shelf for a campaign's setting (or a named setting). The list is kept short; name a
    book to get its table of contents."""
    shelf = _shelf_for(name)
    books = _books(shelf)
    if book:
        hit = next((b for b in books if _slug(book) in _slug(b["title"])), None)
        if hit is None:
            raise GameError(f"No book like '{book}' on the '{shelf}' shelf.")
        return {"shelf": shelf, "book": {k: hit[k] for k in (
            "title", "pages", "passages", "added", "pages_read_by_text_recognition", "contents", "warning",
            "note") if hit.get(k)}}
    con, _ = _lore_db()
    others = sorted({r[0] for r in con.execute("SELECT DISTINCT shelf FROM book")} - {shelf})
    con.close()
    out: dict[str, Any] = {"shelf": shelf, "books": [
        {k: b[k] for k in ("title", "pages", "passages", "pages_read_by_text_recognition", "warning")
         if b.get(k)}
        for b in books], "can_read_scans": ocr_available()}
    if books:
        out["more"] = "Call lore_shelf with a book's title for its table of contents."
    busy = [j for j in book_jobs(shelf) if j["status"] in ("queued", "reading")]
    failed = [j for j in book_jobs(shelf) if j["status"] == "failed"]
    if busy:
        out["still_being_read"] = busy
    if failed:
        out["failed_uploads"] = failed
    if not books:
        out["note"] = ("Nothing on this shelf. If the player has books or notes for the setting, call "
                       "lore_upload_link and give them the link, or paste short notes with lore_add.")
    if others:
        out["other_shelves"] = others
    return out


def _shelf_summary(campaign: str) -> dict | None:
    """Short form for briefs: titles only, and how to use them."""
    try:
        books = _books(_shelf_for(campaign))
    except Exception:
        return None
    if not books:
        return None
    return {"books": [b["title"] for b in books],
            "use": ("These books are this setting's canon. Look things up with lore_search before you "
                    "describe or invent anything they might cover. Where the campaign's setting notes "
                    "differ from a book, the setting notes win. If you have no lore_search tool, call "
                    "open_sealed with the key 'search: ' followed by your words.")}


def lore_search(name: str, query: str, book: str = "", limit: int = 5) -> dict:
    """Search the setting's books. name: the campaign (or a setting). Returns the best-matching passages."""
    shelf = _shelf_for(name)
    if not _books(shelf):
        raise GameError(f"There are no books on the '{shelf}' shelf. See lore_shelf.")
    out = _search_shelf(shelf, query, book, limit)
    if out["results"]:
        out["how_to_use"] = ("Reference for you, not text for the player. Say what the character would know or "
                             "can find out, in your own words; never paste or closely paraphrase a passage. "
                             "Books hold secrets the character has not earned: keep those back. Setting notes "
                             "win over the books where they differ. If a book was written for another edition "
                             "of the game, take its story, people and places but not its numbers: build "
                             "creatures from the rules reference (monster_import) or fresh at this game's scale.")
        out["reuse"] = ("These passages will not change. While you can still see them here, build on them: do "
                        "not search the same subject again.")
    else:
        out["note"] = ("Nothing on the shelf matches. Try a name or a different word. If the books do not "
                       "cover it, decide it yourself in keeping with what they do say.")
    return out


def _search_shelf(shelf: str, query: str, book: str = "", limit: int = 5) -> dict:
    books = _books(shelf)
    title = ""
    if book:
        title = next((b["title"] for b in books if _slug(book) in _slug(b["title"])), "")
        if not title:
            raise GameError(f"No book like '{book}' here. On the shelf: {', '.join(b['title'] for b in books)}.")
    words = [w for w in re.findall(r"[^\W_]{2,}", query.replace("'", "").lower()) if w not in _STOP]
    if not words:
        raise GameError("Give a few distinctive words to search for: a name, a place, a thing.")
    limit = max(1, min(int(limit), 8))
    con, fts = _lore_db()
    if fts:
        terms = [f'"{w}"' for w in words]
        if len(words) > 1:
            terms.insert(0, '"' + " ".join(words) + '"')        # the exact phrase scores on top
        sql = "SELECT book, place, text FROM passages WHERE passages MATCH ? AND shelf=?"
        args: list[Any] = [" OR ".join(terms), shelf]
        if title:
            sql += " AND book=?"
            args.append(title)
        rows = con.execute(sql + " ORDER BY bm25(passages, 0.0, 3.0, 8.0, 1.0) LIMIT ?",
                           args + [limit * 6]).fetchall()
    else:
        sql = "SELECT book, place, text FROM lore_plain WHERE shelf=?" + (" AND book=?" if title else "")
        found = con.execute(sql, [shelf] + ([title] if title else [])).fetchall()
        scored = [(sum(r[2].lower().count(w) + 8 * r[1].lower().count(w) for w in words), r) for r in found]
        rows = [r for n, r in sorted(scored, key=lambda x: -x[0]) if n][:limit * 6]
    con.close()
    # A heading that is exactly what was asked for comes first: 'Fireball' before 'Wand of Fireballs'.
    asked = set(words)

    def exact(row: tuple) -> int:
        plain = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", row[1].lower())      # drop tags like [Condition] and prices
        head = {w for w in re.findall(r"[^\W_]{2,}", plain) if w not in _STOP}
        if not head:
            return 2
        return 0 if head == asked else 1 if head <= asked else 2

    rows = sorted(rows, key=exact)[:limit]
    return {"shelf": shelf, "query": query, "results": [
        {"book": b, "where": place, "text": text[:1700]} for b, place, text in rows]}


def lore_remove(setting: str, title: str) -> dict:
    shelf = _shelf_for(setting)
    hit = next((b for b in _books(shelf) if _slug(title) == _slug(b["title"])), None)
    if not hit:
        raise GameError(f"No book called '{title}' on the '{shelf}' shelf.")
    con, fts = _lore_db()
    with con:
        con.execute(f"DELETE FROM {'passages' if fts else 'lore_plain'} WHERE shelf=? AND book=?", (shelf, hit["title"]))
        con.execute("DELETE FROM book WHERE shelf=? AND slug=?", (shelf, _slug(hit["title"])))
    con.close()
    return {"removed": hit["title"], "shelf": shelf}


def lore_upload_link(setting: str) -> dict:
    """A private, one-hour link to a page where the player can add their own books to a setting's shelf."""
    shelf = _shelf_for(setting)
    token = (PLAYER.get() + "." if PLAYER.get() else "") + secrets.token_urlsafe(24)   # says whose shelf it opens
    con, _ = _lore_db()
    with con:
        con.execute("DELETE FROM ticket WHERE expires < ?", (time.time() - 86400,))
        con.execute("INSERT INTO ticket VALUES (?,?,?)", (token, shelf, time.time() + 3600))
    con.close()
    base = os.environ.get("PUBLIC_URL", "").rstrip("/")
    if not base and os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
        base = "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
    return {"shelf": shelf, "link": f"{base}/upload/{token}", "valid_for": "one hour",
            "tell_player": ("Give the player this link exactly. They open it in a browser and drop in their "
                            "books (PDF, EPUB, Word, text). Anyone with the link can add books for the next "
                            "hour, so it is for them only. When they say it is done, call lore_shelf to check.")}


def upload_ticket(token: str, grace: float = 0) -> str | None:
    """The shelf an upload link is good for, or None if the link is unknown or has expired. grace: extra
    seconds after expiry during which the link still shows progress but takes no new books."""
    con, _ = _lore_db()
    row = con.execute("SELECT shelf FROM ticket WHERE token=? AND expires>?",
                      (token, time.time() - grace)).fetchone()
    con.close()
    return row[0] if row else None


# ------------------------------------------------------ sealed campaign

def seal(campaign: str, key: str, content: str, tags: list[str] | None = None) -> dict:
    """Author-only. Store hidden campaign material: villains, secrets, scenes, twists."""
    _put(campaign, "sealed", _slug(key), {"key": key, "content": content, "tags": tags or []})
    return {"sealed": key, "characters": len(content)}


MISSING_TOOL = ("Claude can take a day to notice tools added to this engine. If a tool named in these "
                "instructions is not in your tool list, reach it through open_sealed with the key "
                "'call: <tool name> <arguments as JSON>', for example: call: encounter_check "
                '{"enemies": ["Raider", "Raider"]}. The campaign is filled in for you. The table-map tools '
                "(paint_map, enlarge_map, map_proof, finish_map) take no campaign: give any name for it.")


def _call_by_name(campaign: str, text: str) -> dict:
    import inspect
    from players import cancel_player, invite_player, list_players    # these two files are built on this one,
    from voices import voice_reply, voice_test                        # so they are imported here
    reachable = {f.__name__: f for f in (
        concentrate, encounter_check, resolve_attack, set_condition, saving_throw, lore_search, lore_shelf,
        lore_upload_link, lore_add, lore_remove, list_backups, archive_campaign, campaign_setup_guide,
        create_campaign, use_resource, character_library, library_save, library_retire,
        library_restore_previous, journal_note, journal_search, surprise, area, set_travel_map, travel,
        rules_lookup, monsters, monster_import, author_brief, reviewer_brief, map_art, map_view, token_art,
        illustrate, art_view, paint_map, enlarge_map, map_proof, finish_map, voice_test,
        voice_reply, invite_player, list_players, cancel_player)
        if not (PLAYER.get() and f.__name__ in OWNER_ONLY)}
    m = re.match(r"\s*(\w+)\s*(\{.*\})?\s*$", text, re.S)
    if not m or m.group(1) not in reachable:
        raise GameError("Use 'call: <tool> <JSON arguments>'. Reachable this way: " + ", ".join(sorted(reachable)) + ".")
    fn = reachable[m.group(1)]
    try:
        args = json.loads(m.group(2) or "{}")
    except ValueError as ex:
        raise GameError(f"The arguments are not valid JSON: {ex}")
    params = list(inspect.signature(fn).parameters)
    if "from_campaign" in params and args.get("from_campaign") == "this":
        args["from_campaign"] = campaign
    if params and params[0] in ("campaign", "setting") and params[0] not in args:
        args[params[0]] = campaign
    if fn in (lore_shelf, lore_search) and "name" not in args:
        args["name"] = campaign
    try:
        out = fn(**args)
    except TypeError as ex:
        raise GameError(f"Wrong arguments for {m.group(1)}: {ex}. It takes: {', '.join(params)}.")
    if fn in (paint_map, enlarge_map, map_proof, finish_map):   # these answer with facts and pictures for Claude to
        facts, pictures = out                              # look at: the server hands the pictures on as pictures
        out = dict(facts, _pictures=pictures)
    if fn is illustrate:                                   # the card belongs to the tool itself, not to this route
        out["how_to_show"] = ("Reached this way, the picture is not put on the player's screen: give the "
                              "player `link` to open, on a line of its own.")
    return out


def sealed_index(campaign: str) -> dict:
    items = _all(campaign, "sealed")
    return {"entries": [{"key": v["key"], "tags": v["tags"]} for v in items.values()]}


def open_sealed(campaign: str, key: str) -> dict:
    low = key.lower().strip()
    if low.startswith("call:"):                   # any newer tool, for chats whose tool list is out of date
        return _call_by_name(campaign, key.strip()[5:])
    if low.startswith("search:"):
        return lore_search(campaign, key.strip()[7:])
    if low == "shelf":
        return lore_shelf(campaign)
    if low == "upload link":
        return lore_upload_link(campaign)
    s = _get(campaign, "sealed", _slug(key))
    if s is None:
        raise GameError(f"No sealed entry '{key}'. Call sealed_index to see the keys.")
    return {"key": s["key"], "content": s["content"],
            "instruction": "For your eyes only. Use it to run the scene. Never quote or summarise it to the player."}


def set_setting_notes(campaign: str, setting: str, tone: str, table_rules: list[str] | None = None,
                      description: str = "") -> dict:
    """Per-campaign notes that sit on top of the playbook: the setting's name, how it should feel, house rules."""
    prev = _get(campaign, "setting", "notes") or {}
    n = {**prev, "setting": setting, "tone": tone, "table_rules": table_rules or prev.get("table_rules", []),
         "description": description or prev.get("description", ""), "saved_at": time.time(),
         "canon_version": prev.get("canon_version") if prev else 2}
    _put(campaign, "setting", "notes", n)
    return n


# Claude's apps keep a tool result in the conversation only up to 50,000 characters. A longer one is saved to
# a file instead, and whoever asked works from the first screenful or has to dig the rest out. So a brief
# longer than this many characters is sent in numbered parts, each comfortably inside that limit.
BRIEF_PART_CHARS = 36000


def _sent_size(value: Any) -> int:
    """The length of a result as a chat receives it: the server sends indented JSON."""
    return len(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def _in_parts(whole: dict, part: Any, tool: str) -> dict:
    """A brief as it is sent: whole if it is short enough, otherwise the numbered part asked for.

    Sections keep their order and fill a part until the next would not fit. A list too long for one part (a
    large cast, a long log) runs on into the next. Nothing is shortened or left out, and the secrecy rule is
    said again at the end of every part."""
    try:
        part = int(part)
    except (TypeError, ValueError):
        raise GameError("part is a number: 1 for the first part of the brief.")
    again = {k: whole[k] for k in ("secrecy",) if k in whole}
    if _sent_size(whole) <= BRIEF_PART_CHARS:
        parts = [whole]
    else:
        room = BRIEF_PART_CHARS - 1500 - _sent_size(again)     # 1,500 for the lines that number the parts

        def fits(p: dict) -> bool:
            return _sent_size(p) <= room

        parts = [{}]
        for key, value in whole.items():
            if key in again:
                continue
            if fits({**parts[-1], key: value}):
                parts[-1][key] = value
            elif fits({key: value}) or not isinstance(value, list):
                parts.append({key: value})
            else:                                               # a list too long for any one part
                for item in value:
                    if parts[-1] and not fits({**parts[-1], key: parts[-1].get(key, []) + [item]}):
                        parts.append({})
                    parts[-1].setdefault(key, []).append(item)
        parts = [p for p in parts if p]
    n = len(parts)
    if not 1 <= part <= n:
        raise GameError(f"This brief has {n} part{'' if n == 1 else 's'}. There is no part {part}.")
    if n == 1:
        return whole
    contents, seen = [], set()
    for i, p in enumerate(parts, 1):
        contents.append(f"Part {i}: " + ", ".join(k + (" (continued)" if k in seen else "") for k in p))
        seen.update(p)
    return {
        "parts": (f"This is part {part} of {n}. The brief is too long to arrive in one piece, so it comes in "
                  f"{n} parts. Read every part before you write or change anything."),
        "contents": contents,
        **parts[part - 1],
        **again,
        "next": (f"Now call {tool} again with part={part + 1}. If your {tool} takes no part number, call "
                 f'open_sealed with the key: call: {tool} {{"part": {part + 1}}}' if part < n
                 else "That was the last part. You have the whole brief now."),
    }


def author_brief(campaign: str, part: int = 1) -> dict:
    """Everything the Author needs: the procedure and the full current state of the campaign. A long brief
    comes in numbered parts; ask for the others by number."""
    _safe_snapshot("before-author")
    _library_backfill(campaign)
    m = _meta(campaign)
    ents = _all(campaign, "entity")
    return _in_parts({
        "procedure": AUTHOR,
        "if_a_tool_is_missing": MISSING_TOOL,
        "setting_notes": _get(campaign, "setting", "notes") or "None saved yet.",
        "established_in_this_setting": _established(campaign),
        "lore_shelf": _shelf_summary(campaign) or "No books on this setting's shelf.",
        "sheet_check": {e["name"]: sheet_check(e) for e in ents.values() if e["kind"] == "pc" and sheet_check(e)}
                       or "The player character's sheet is complete enough.",
        "journal_open_items": _open_items(campaign, 20),
        "travel_map": _travel(campaign) if _travel(campaign)["places"] else "None yet.",
        "party": [e for e in ents.values() if e["kind"] in ("pc", "ally")],
        "creatures_on_file": [e["name"] for e in ents.values() if e["kind"] in ("npc", "creature")],
        "cast": [_card_summary(c) for c in _all(campaign, "card").values()],
        "cast_note": CAST_NOTE,
        "clocks": list(_all(campaign, "clock").values()),
        "sealed_keys": sealed_index(campaign)["entries"],
        "sessions_played": m["session"],
        "last_session": m["last_summary"],
        "open_threads": m["open_threads"],
        "recent_events": recent_log(campaign, 60)["log"],
        "player_feedback": _feedback(campaign) or "None yet.",
        "secrecy": "Nothing you read or write here may appear in your visible replies.",
    }, part, "author_brief")


def _campaign_names(include_hidden: bool = False) -> list[str]:
    """Campaign names. Archived campaigns and scratch ones with no setting are hidden unless asked for."""
    with _db() as con:
        names = [r[0] for r in con.execute("SELECT DISTINCT campaign FROM doc ORDER BY campaign")
                 if not r[0].startswith("~")]
    if include_hidden:
        return names
    return [c for c in names
            if not _meta(c).get("archived") and (_get(c, "setting", "notes") or {}).get("setting")]


def archive_campaign(campaign: str, archived: bool = True) -> dict:
    """Hide a campaign from lists and from setup without deleting anything. Reversible."""
    if campaign not in _campaign_names(include_hidden=True):
        raise GameError(f"No campaign called '{campaign}'.")
    m = _meta(campaign)
    m["archived"] = archived
    _put(campaign, "meta", "meta", m)
    return {"campaign": campaign, "archived": archived}


def _saved_settings() -> dict[str, dict]:
    """Settings already described in any campaign, newest campaign winning, keyed by slug."""
    found = []
    for c in _campaign_names():
        n = _get(c, "setting", "notes")
        if n and n.get("setting"):
            found.append({**n, "from_campaign": c})
    # A setting saved with a description outranks a bare name; within each, the newest wins.
    found.sort(key=lambda n: (bool(n.get("description")), n.get("saved_at", 0)))
    return {_slug(n["setting"])[:40]: n for n in found}


def _established(campaign: str) -> list[dict]:
    """Common-knowledge lore written for earlier campaigns in the same setting, to keep names consistent."""
    mine = _get(campaign, "setting", "notes") or {}
    if not mine.get("setting"):
        return []
    out, size = [], 0
    for c in _campaign_names():
        n = _get(c, "setting", "notes") or {}
        # Notes saved before versions existed and edited since carry canon_version None, not a number.
        if c == campaign or (n.get("canon_version") or 0) < 2 or _slug(n.get("setting", "")) != _slug(mine["setting"]):
            continue
        for v in _all(c, "sealed").values():
            if v["key"].startswith("lore-") and size < 12000:
                out.append({"from_campaign": c, "subject": v["key"][5:], "text": v["content"]})
                size += len(v["content"])
    return out


def _latest_table_rules(saved: dict[str, dict]) -> list[str]:
    with_rules = [n for n in saved.values() if n.get("table_rules")]
    return max(with_rules, key=lambda n: n.get("saved_at", 0))["table_rules"] if with_rules else []


def _saved_characters() -> dict[str, dict]:
    """Characters a new campaign can start with: the library, then any player character found only in
    a campaign (the fullest sheet where there are several)."""
    out: dict[str, dict] = {}
    for c in _campaign_names():
        for e in _all(c, "entity").values():
            if e["kind"] == "pc" and not e.get("dead") and len(e) > len(out.get(e["id"], {})):
                out[e["id"]] = {**e, "_from": c}
    for id, e in _all(LIBRARY, "character").items():
        if not e:
            continue
        if e.get("library", {}).get("retired"):
            out.pop(id, None)
        else:
            out[id] = {**e, "_from": "the library"}
    return out


def campaign_setup_guide() -> dict:
    settings = _saved_settings()
    rules = _latest_table_rules(settings)
    return {
        "procedure": SETUP,
        "saved_settings": [{"name": n["setting"], "tone": n.get("tone", "")} for n in settings.values()
                           if n.get("description")],
        "saved_characters": [{"name": e["name"], "class": e.get("class", ""), "level": e.get("level", "")}
                             for e in _saved_characters().values()],
        "saved_table_rules": rules,
        "existing_campaigns": _campaign_names(include_hidden=True),
        "if_a_tool_is_missing": MISSING_TOOL,
    }


def create_campaign(campaign: str, setting: str, description: str = "", tone: str = "",
                    table_rules: list[str] | None = None, character: str = "", length: str = "") -> dict:
    """Set up a new campaign: its setting notes and, if a saved character is named, a rested copy of them."""
    name = _slug(campaign)
    if not name:
        raise GameError("Give the campaign a short name.")
    if name in _campaign_names(include_hidden=True):
        raise GameError(f"A campaign called '{name}' already exists. Pick another name, such as '{name}-2'.")
    saved = _saved_settings()
    base = saved.get(_slug(setting)[:40], {})
    if not description and not base:
        raise GameError(f"No saved setting called '{setting}'. Pass a description of the world, or the feel "
                        "the player wants if the Author is to invent it. Saved: "
                        + (", ".join(n["setting"] for n in saved.values()) or "none") + ".")
    if table_rules is None:
        table_rules = base.get("table_rules") or _latest_table_rules(saved)
    notes = {"setting": setting or base.get("setting", name),
             "description": description or base.get("description", ""),
             "tone": tone or base.get("tone", ""),
             "table_rules": table_rules,
             "length": length or "A short adventure of two or three sessions.",
             "saved_at": time.time(), "canon_version": 2}
    _put(name, "setting", "notes", notes)
    out: dict[str, Any] = {"campaign": name, "setting_notes": notes}
    if character:
        src = _saved_characters().get(_slug(character))
        if src is None:
            out["character"] = (f"No character called '{character}' in the library. Ask the player for the "
                                "sheet and save it with library_save. Then bring it into this campaign with "
                                f"save_character: campaign '{name}', kind pc, sheet {{\"from_library\": true}}. "
                                "Do both before running the Author.")
        else:
            e = _fresh(src)
            _put(name, "entity", e["id"], e)
            if _get(LIBRARY, "character", e["id"]) is None:      # found only in an older campaign: keep it
                _put(LIBRARY, "character", e["id"], {**_fresh(src), "library": {
                    "updated": time.strftime("%Y-%m-%d", time.gmtime()), "from_campaign": src["_from"]}})
            out["character"] = f"{e['name']} copied from {src['_from']}, fully rested."
    else:
        out["character"] = ("None yet. Save the player character's sheet with library_save, then bring it "
                            f"into this campaign with save_character: campaign '{name}', kind pc, sheet "
                            "{\"from_library\": true}. Do both before running the Author.")
    shelf = _shelf_summary(name)
    out["lore_shelf"] = shelf["books"] if shelf else (
        "No books on this setting's shelf. If the player has said they own books or notes for it, call "
        "lore_upload_link and give them the link before running the Author.")
    out["next"] = f"Call author_brief('{name}') and follow its procedure. Reveal nothing."
    return out


def list_campaigns() -> dict:
    """Every campaign saved on this engine, with enough to tell them apart."""
    out = []
    for c in _campaign_names():
        m = _meta(c)
        notes = _get(c, "setting", "notes") or {}
        pcs = [e["name"] for e in _all(c, "entity").values() if e["kind"] == "pc"]
        out.append({"campaign": c, "setting": notes.get("setting", ""), "characters": pcs,
                    "sessions_played": m["session"], "last_session": m["last_summary"][:160]})
    return {"campaigns": out}


# --------------------------------------------------------------- sessions

def session_start(campaign: str) -> dict:
    _safe_snapshot("before-session")
    m = _meta(campaign)
    records = _all(campaign, "record")
    with _db() as con:
        played = con.execute("SELECT COUNT(*) FROM log WHERE campaign=? AND ts>=?",
                             (campaign, m.get("session_started", 0))).fetchone()[0]
    # A session that was opened but never played or ended (for example during prep) is reused, not counted.
    stray = m["session"] > 0 and str(m["session"]) not in records and played == 0
    if not stray:
        m["session"] += 1
    m["session_damage"] = 0
    m["session_started"] = time.time()
    _put(campaign, "meta", "meta", m)
    ents = _all(campaign, "entity")
    ck = _get(campaign, "sealed", "common-knowledge")
    if ck and not records:
        grounding = ("Before the first scene, give the player 'where you stand' from common_knowledge: who "
                     "they are, where and why, who is with them, what everyone knows. They have not had it yet.")
    elif ck:
        grounding = "The player has been given the basics. Re-attach names to faces in the recap."
    else:
        grounding = ("No common knowledge is written for this campaign. Before the first scene, tell the "
                     "player plainly what their character would know: who they are, where and why, who is "
                     "with them. Introduce every name with a face and a role.")
    quiet = m["session"] - 1 - m["last_danger_session"]
    if m["session"] == 1:
        danger = "First session. Establish a real threat early so the stakes are felt."
    elif quiet >= 2:
        danger = (f"The player character has not been below half HP for {quiet} sessions. This session must "
                  "contain a threat that can realistically put them there or kill them. Run it through the "
                  "engine, at full strength.")
    else:
        danger = "Danger has been real recently. Keep consequences honest; vary the kind of pressure."
    return {
        "session": m["session"],
        "world_hours": round(m["world_hours"], 1),
        "last_session": m["last_summary"],
        "open_threads": m["open_threads"],
        "party": [_public(e) for e in ents.values() if e["kind"] in ("pc", "ally")],
        "clocks": [{"name": c["name"], "filled": c["filled"], "segments": c["segments"],
                    "next": c["steps"][c["filled"]] if c["filled"] < c["segments"] else "complete"}
                   for c in _all(campaign, "clock").values()],
        "sealed_keys": sealed_index(campaign)["entries"],
        "cast": [{"name": c["name"], "attitude": c["attitude"]} for c in _all(campaign, "card").values()
                 if c.get("kind") != "faction"],
        "factions": [{"name": c["name"], "attitude": c["attitude"]} for c in _all(campaign, "card").values()
                     if c.get("kind") == "faction"],
        "open_promises_debts_threats": _open_items(campaign),
        "journal": (f"{len(_journal(campaign))} entries. Record what play establishes with journal_note as "
                    "scenes end. Look things up with journal_search rather than trusting your memory of "
                    "earlier sessions."),
        "where": _where_now(campaign) or "No travel map for this campaign.",
        "rules": "The rules as written are on file: rules_lookup for spells, conditions, actions and items.",
        "playbook": PLAYBOOK,
        "grounding": grounding,
        "sheets": ("Full character sheets are on file. Call get_character for skills, saves, spells, features "
                   "and inventory instead of asking the player for them. Spend limited-use features with "
                   "use_resource and spell slots with spend_slot."),
        "common_knowledge": ck["content"] if ck else None,
        "lore_briefs": [v["key"] for v in _all(campaign, "sealed").values() if v["key"].startswith("lore-")],
        "lore_shelf": _shelf_summary(campaign) or "No books on this setting's shelf.",
        "setting_notes": _get(campaign, "setting", "notes")
        or "None saved. Ask the player what this game should feel like, then call set_setting_notes.",
        "danger_directive": danger,
        "prepared": ("A session guide is sealed under 'next-session'. Open it before the first scene."
                     if _get(campaign, "sealed", "next-session") else
                     "No session guide is prepared. Run from the sealed entries, or improvise within the playbook."),
        "narrator_notes": ("Corrections from the last review are sealed under 'narrator-notes'. Open and "
                           "follow them before the first scene."
                           if _get(campaign, "sealed", "narrator-notes") else "None yet."),
        "companions": _companions(campaign),
        "companions_note": ("Each is a friend at the table, not staff: see Companions in the playbook. up_to was "
                            "picked by the engine for this session. Use one when a scene needs it, in their own "
                            "way, or drop it for something better from their card."),
        "bits": _bits(campaign),
        "player_feedback": _feedback(campaign, 12),
        "review_status": ("The previous session was never reviewed, so consequences may be thin. Suggest "
                          "running the Reviewer after this session."
                          if m["session"] > 1 and m.get("last_reviewed", 0) < m["session"] - 1 else "Up to date."),
        "reminder": "Clocks and sealed entries are hidden from the player. Never show them.",
        "if_a_tool_is_missing": MISSING_TOOL,
    }


def session_end(campaign: str, summary: str, open_threads: list[str], record: str = "") -> dict:
    m = _meta(campaign)
    m["last_summary"], m["open_threads"] = summary, open_threads
    _put(campaign, "meta", "meta", m)
    _put(campaign, "record", str(m["session"]), {
        "session": m["session"], "summary": summary, "open_threads": open_threads,
        "record": record, "pc_damage_taken": m["session_damage"]})
    _log(campaign, "session", f"Session {m['session']} ended. PC damage taken: {m['session_damage']}. {summary}")
    out = {"session": m["session"], "pc_damage_taken": m["session_damage"], "saved": True,
           "next": ("Ask the player whether to run the Reviewer now. If yes, call reviewer_brief in this "
                    "chat and follow its procedure without revealing anything.")}
    if not any(e["session"] == m["session"] for e in _journal(campaign)):
        out["journal"] = ("Nothing was written in the journal this session. Before you finish, record with "
                          "journal_note what play established: names you invented, promises and debts, what "
                          "people saw the character do, things given or taken. One call, several notes.")
    _library_backfill(campaign)
    drift = _library_drift(campaign)
    if drift:
        out["character_library"] = drift
    return out


def add_feedback(campaign: str, text: str) -> dict:
    """The player's own words about how the game is going. Kept, and shown to the Narrator and Reviewer."""
    m = _meta(campaign)
    f = _get(campaign, "feedback", "all", [])
    f.append({"session": m["session"], "text": text.strip()})
    _put(campaign, "feedback", "all", f[-30:])
    return {"saved": True, "feedback_on_file": len(f[-30:])}


def _feedback(campaign: str, limit: int = 30) -> list[dict]:
    """What the player has said about how their games feel: this campaign's notes last, after those from their
    other campaigns. A complaint used to stay behind with the campaign it was made in, so the next one
    repeated the mistake."""
    others = []
    for c in _campaign_names(include_hidden=True):
        if c != campaign:
            when = (_get(c, "setting", "notes") or {}).get("saved_at", 0)
            others += [(when, i, c, f) for i, f in enumerate(_get(c, "feedback", "all", []))]
    others.sort(key=lambda x: x[:2])
    out = [{"said_about": c, "text": f["text"]} for _, _, c, f in others]
    out += [{"said_about": "this campaign", "session": f["session"], "text": f["text"]}
            for f in _get(campaign, "feedback", "all", [])]
    return out[-limit:]


def reviewer_brief(campaign: str, part: int = 1) -> dict:
    """Everything the Reviewer needs to judge the last session and prepare the next. A long brief comes in
    numbered parts; ask for the others by number."""
    _safe_snapshot("before-review")
    m = _meta(campaign)
    since = m.get("session_started", 0)
    with _db() as con:
        rows = con.execute("SELECT kind, text FROM log WHERE campaign=? AND ts>=? ORDER BY ts",
                           (campaign, since)).fetchall()
    records = sorted(_all(campaign, "record").values(), key=lambda r: -r["session"])[:3]
    ents = _all(campaign, "entity")
    return _in_parts({
        "procedure": REVIEWER,
        "if_a_tool_is_missing": MISSING_TOOL,
        "session": m["session"],
        "already_reviewed": m.get("last_reviewed", 0) >= m["session"],
        "session_records": records,
        "engine_log_this_session": [f"[{k}] {t}" for k, t in rows][-200:],
        "pc_damage_taken_this_session": m["session_damage"],
        "sessions_since_pc_below_half": m["session"] - m["last_danger_session"],
        "party": [e for e in ents.values() if e["kind"] in ("pc", "ally")],
        "setting_notes": _get(campaign, "setting", "notes") or "None saved.",
        "clocks": list(_all(campaign, "clock").values()),
        "cast": [_card_summary(c) for c in _all(campaign, "card").values()],
        "cast_note": CAST_NOTE,
        "sealed_keys": sealed_index(campaign)["entries"],
        "player_feedback": _feedback(campaign),
        "journal_this_session": [_jline(e) for e in _journal(campaign) if e["session"] == m["session"]],
        "journal_open_items": _open_items(campaign, 20),
        "travel_map": _travel(campaign) if _travel(campaign)["places"] else "None yet.",
        "world_hours": round(m["world_hours"], 1),
        "secrecy": "Nothing you read or write here may appear in your visible replies.",
    }, part, "reviewer_brief")


def finish_review(campaign: str) -> dict:
    m = _meta(campaign)
    m["last_reviewed"] = m["session"]
    _put(campaign, "meta", "meta", m)
    _log(campaign, "review", f"Session {m['session']} reviewed.")
    missing = [k for k in ("next-session", "narrator-notes") if not _get(campaign, "sealed", k)]
    return {"reviewed_session": m["session"],
            "warning": f"Not yet written: {', '.join(missing)}." if missing else "Next session is prepared."}


def recent_log(campaign: str, limit: int = 40) -> dict:
    with _db() as con:
        rows = con.execute(
            "SELECT kind, text FROM log WHERE campaign=? ORDER BY ts DESC LIMIT ?", (campaign, limit)
        ).fetchall()
    return {"log": [f"[{k}] {t}" for k, t in reversed(rows)]}


# ---------------------------------------------------------------- journal
#
# What has been established in play: names invented at the table, promises, debts, what someone saw.
# The Narrator adds to it as scenes end. Characters' cards pull their own entries, so people remember.

JOURNAL_KINDS = ("fact", "promise", "debt", "threat", "rumour", "bit")     # bit: a running joke
_OPEN_KINDS = ("promise", "debt", "threat")


def _journal(campaign: str) -> list[dict]:
    return _get(campaign, "journal", "all", [])


def journal_note(campaign: str, notes: list[dict]) -> dict:
    """Record things established in play. Each note: text (one plain sentence), about (names of the
    people, places or groups it concerns), kind (fact, promise, debt, threat, rumour or bit), secret (true if
    the player character does not know it), closes (the number of an open promise, debt or threat that
    this note settles)."""
    if isinstance(notes, dict):
        notes = [notes]
    if not notes:
        raise GameError("Pass at least one note.")
    j, m = _journal(campaign), _meta(campaign)
    saved, closed = [], []
    for raw in notes:
        text = " ".join(str(raw.get("text", "")).split())[:500]
        if not text:
            raise GameError("Every note needs text: one plain sentence saying what is now true.")
        kind = str(raw.get("kind", "fact")).lower()
        if kind not in JOURNAL_KINDS:
            raise GameError(f"kind must be one of: {', '.join(JOURNAL_KINDS)}.")
        about = raw.get("about") or []
        if isinstance(about, str):
            about = [about]
        n = (j[-1]["n"] + 1) if j else 1
        entry = {"n": n, "session": m["session"], "hours": round(m["world_hours"], 1), "text": text,
                 "about": [str(a).strip() for a in about if str(a).strip()][:8], "kind": kind,
                 "secret": bool(raw.get("secret", False))}
        if kind in _OPEN_KINDS:
            entry["open"] = True
        target = raw.get("closes")
        if target:
            hit = next((e for e in j if e["n"] == int(target)), None)
            if hit is None or not hit.get("open"):
                raise GameError(f"Entry {target} is not an open promise, debt or threat.")
            hit["open"], hit["outcome"] = False, text
            entry.pop("open", None)
            closed.append(hit["n"])
        j.append(entry)
        saved.append(n)
    _put(campaign, "journal", "all", j)
    out: dict[str, Any] = {"saved": saved, "entries_in_journal": len(j)}
    if closed:
        out["closed"] = closed
    still = [e for e in j if e.get("open")]
    if still:
        out["still_open"] = len(still)
    return out


def _about(entry: dict, who: str) -> bool:
    s = _slug(who)
    return any(s == _slug(a) or s in _slug(a) or _slug(a) in s for a in entry["about"] if _slug(a)) \
        or (len(s) > 2 and s.replace("-", " ") in entry["text"].lower())


def _jline(e: dict) -> dict:
    out = {"n": e["n"], "session": e["session"], "text": e["text"], "about": e["about"], "kind": e["kind"]}
    if e.get("secret"):
        out["secret"] = True
    if e.get("open"):
        out["open"] = True
    if e.get("outcome"):
        out["outcome"] = e["outcome"]
    return out


def journal_search(campaign: str, query: str = "", about: str = "", player_view: bool = False,
                   limit: int = 12) -> dict:
    """Look up what has been established in play. about: a person, place or group. query: any words.
    player_view: only what the player character knows, for answering 'what do I know about X?'."""
    j = _journal(campaign)
    found = [e for e in j if not (player_view and e.get("secret"))]
    if about:
        found = [e for e in found if _about(e, about)]
    words = [w for w in re.findall(r"[^\W_]{3,}", query.lower()) if w not in _STOP]
    if words:
        scored = [(sum(e["text"].lower().count(w) + 2 * any(w in a.lower() for a in e["about"]) for w in words), e)
                  for e in found]
        found = [e for n, e in sorted(scored, key=lambda x: (-x[0], -x[1]["n"])) if n]
    else:
        found = found[::-1]
    limit = max(1, min(int(limit), 40))
    out: dict[str, Any] = {"entries": [_jline(e) for e in found[:limit]], "matching": len(found)}
    if player_view:
        out["instruction"] = ("This is what the character has learned in play. Answer from it, plus common "
                              "knowledge. Where it runs out, say the character does not know. Do not fill the "
                              "gap from sealed material.")
    elif not found:
        out["note"] = "Nothing recorded. If it was established in play, record it now with journal_note."
    return out


def _open_items(campaign: str, limit: int = 10) -> list[dict]:
    return [_jline(e) for e in _journal(campaign) if e.get("open")][-limit:]


# ----------------------------------------------------------------- factions

def _faction_of(campaign: str, card: dict) -> dict | None:
    name = card.get("faction")
    return _get(campaign, "card", _slug(name)) if name else None


def _members(campaign: str, faction: dict) -> list[dict]:
    return [c for c in _all(campaign, "card").values()
            if c.get("faction") and _slug(c["faction"]) == _slug(faction["name"])]


# ---------------------------------------------------------- surprise tables
#
# Things the engine picks so that the Author and the Narrator do not always reach for their first idea.

SURPRISES: dict[str, list[str]] = {
    "complication": [
        "Someone the character needs is not where they should be, and left in a hurry.",
        "The obvious tool for the job is broken, missing or already in use by someone else.",
        "A third party arrives who wants the same thing for a different reason.",
        "It works, but loudly. Someone has heard.",
        "The way back is cut off: a door, a tide, a crowd, a collapse.",
        "An ally misunderstands and acts on the wrong plan.",
        "The price has gone up since it was agreed, and the seller knows why it matters.",
        "Weather, light or footing turns against whoever is winning.",
        "Something the character carries is noticed, recognised and wanted.",
        "A bystander is hurt or trapped, and only the character is close enough to help.",
        "The enemy was expecting someone. Not the character, but someone.",
        "A fire, a flood or a failing structure gives everything here a few minutes.",
        "Authority shows up early and assumes the worst about what it sees.",
        "The thing sought is here but is not what it was described as.",
        "An old debt of the character's is called in at the worst moment.",
        "Someone lies to protect a person the character has not met yet.",
        "The character's own gear or magic fails in a small, specific way that will matter again.",
        "A rival has been here first and left a message.",
        "A companion is tempted by what they find.",
        "What was meant to be guarded by one is guarded by several, or the reverse.",
        "The locals close ranks: nobody saw anything and everybody is watching.",
        "A wounded enemy begs for something reasonable.",
        "The map, key or instructions are right but out of date.",
        "Success here will be blamed on someone innocent unless the character prevents it.",
        "An animal or a child has taken the important thing somewhere awkward.",
        "Two people the character trusts give flatly opposite accounts.",
        "The safe place is not safe tonight, for a reason that has nothing to do with the character.",
        "Someone recognises the character from a story that is not quite true.",
        "The clock is shorter than anyone said.",
        "Help is offered by the last person the character wants to owe.",
    ],
    "twist": [
        "The person asking for help caused the problem and does not know it.",
        "The villain is right about one important thing.",
        "Two enemies who seem allied are each planning to betray the other, soon.",
        "The thing everyone is fighting over has already been replaced with a copy.",
        "An ally is reporting to someone else, out of love rather than greed.",
        "The victim does not want to be rescued, and has a reason.",
        "The danger is real but aimed at someone other than everyone assumes.",
        "What looks like the villain's plan is a cover for a smaller, more personal one.",
        "The legend is true except for who the monster was.",
        "A dead person is not dead, and has been busy.",
        "The character's own side did something shameful here once, and the locals remember.",
        "The lieutenant is the one with the conviction. The villain is tired.",
        "The treasure is a debt: whoever holds it owes someone dangerous.",
        "Someone thought to be a prisoner is in charge.",
        "The cure and the cause come from the same source.",
        "The enemy's weapon stops working if a particular person is harmed, and they know it.",
        "A place believed abandoned has been lived in the whole time.",
        "The message was meant for the character but written years ago.",
        "The traitor was told to betray by someone on the character's side.",
        "What the villain wants would help many people and ruin a few. The few are the ones in front of the character.",
        "The monster is guarding something, not hunting.",
        "An apparent accident was the first move of someone who has not appeared yet.",
        "The rival wants the same outcome and will not share credit.",
        "The safe route exists because someone keeps paying for it in a way nobody talks about.",
    ],
    "person": [
        "talks while working and never looks up | wants a witness to something they are about to do",
        "over-polite, counts everything twice | wants to leave this place for good and needs one more thing first",
        "laughs at the wrong moments | wants someone else blamed before the truth comes out",
        "very still, answers after a pause | wants news of a person who went the way the character came",
        "treats every stranger as a customer | wants a rival ruined, cheaply",
        "bitter about a promotion that went elsewhere | wants to be asked for their opinion",
        "keeps touching a ring, charm or scar | wants forgiveness from someone who is not here",
        "cheerful, hungry, owes money | wants a meal and one piece of luck",
        "speaks for a master who is in the next room | wants the visitor gone before the master wakes",
        "too young for the job and knows it | wants to do one thing right in front of somebody",
        "devout in a way that makes others uneasy | wants a sign, and may decide the character is it",
        "old soldier, bad knee, good memory | wants the names of the dead remembered correctly",
        "smiles with the mouth only | wants to know who sent the character",
        "collects small debts and never forgets one | wants a favour banked for later",
        "frightened and hiding it with rules | wants someone else to make the decision",
        "proud of a skill nobody here values | wants to be needed",
        "newly arrived, asks too many questions | wants to find a place to belong before winter",
        "grieving and practical about it | wants a body, a grave or a name",
        "gossip with a ledger for a mind | wants one secret in exchange for each one given",
        "drunk on a small authority | wants to be seen refusing someone important",
        "calm because the worst has already happened | wants to finish one task and stop",
        "quick hands, quicker apology | wants out from under whoever they work for",
        "honest to the point of rudeness | wants a liar exposed",
        "generous in public, careful in private | wants their good name kept clean at any cost",
    ],
    "activity": [
        "eating, and unwilling to leave the meal",
        "arguing among themselves about what to do with a captive or a find",
        "wounded from an earlier fight and trying to hide it",
        "waiting for someone, and it is not the character",
        "moving something heavy and badly placed to defend themselves",
        "searching for something they have lost",
        "asleep, with one poor sentry",
        "fleeing from something worse coming the same way",
        "building, repairing or digging",
        "performing a rite that must not be interrupted",
        "following the character already, and have been for a while",
        "trading with people the character would not expect them to know",
        "guarding a wounded or young one of their own",
        "lost, and too proud to say so",
        "setting an ambush for someone else",
        "celebrating, careless and loud",
        "carrying a message, and in a hurry",
        "burying their dead",
    ],
    "omen": [
        "birds or vermin leaving in one direction",
        "a bell, horn or drum where there should be none",
        "the same stranger seen twice in places too far apart",
        "water, milk or wine gone bad overnight",
        "a child's rhyme that names something it should not know",
        "tools laid out for a job nobody admits to planning",
        "a familiar road that is shorter or longer than it was",
        "animals refusing a threshold",
        "a fresh mark over an old warning",
        "lights where nobody lives",
        "a locked door found open, with nothing taken",
        "the smell of smoke with no fire",
    ],
    "companion": [
        "has bought something useless and is proud of the price",
        "has a theory about the last strange thing that happened, and it is wrong",
        "is losing a bet with another companion, and neither will say what the bet is",
        "has given something in the party's luggage a name, and uses it",
        "has made a friend here already and wants everyone to meet them",
        "wants to know something about the character that has nothing to do with anything",
        "has a worse plan and is fond of it",
        "is wearing something that belongs to another companion, who has not noticed yet",
        "has been keeping score of something nobody knew was being scored",
        "is teaching another companion a skill that neither of them has",
        "has cooked, and wants an honest opinion, and will not enjoy it",
        "is not speaking to another companion, over something very small",
        "has a present for someone and has chosen the wrong moment",
        "is rehearsing a conversation with somebody who is not here",
        "has picked up something the party did not need and now has to carry",
        "wants everyone to stop and look at something ordinary, and is right that it is lovely",
        "has misheard something and is acting on it",
        "is telling a story the others have heard, and they keep correcting it",
        "has noticed that someone in the party is not all right, and is being clumsy about it",
        "has volunteered another companion for something",
        "is working on their project out in the open, and needs a hand",
        "has decided to be better at one thing, starting today",
        "swears they have been here before, and has not",
        "is having an argument with an object",
        "is making a great deal of a small injury, or hiding a worse one",
        "thinks the party should have a name, a rule or a song, and has a draft",
        "is covering for another companion, badly",
        "has taken against a harmless stranger",
        "is practising being brave about the next part, out loud",
        "has eaten something they should not have",
        "has been writing it all down, and has got it wrong",
        "owes somebody here a little money, from a visit they had not mentioned",
        "admires something about the enemy, and will not let it go",
        "has had to go back for something they left behind",
        "has been trying to finish the same sentence since this morning",
        "has swapped chores with another companion, and the deal is falling apart",
        "is certain the character would look better in a hat",
        "has saved the character the good seat, the last pastry or the dry blanket, and is pretending otherwise",
    ],
}

# For a companion's turn in a fight, when nothing on their card fits the moment.
FIGHT_BUSINESS = [
    "They use something in the room that was never meant to be a weapon.",
    "They shout advice at another companion, and it is bad advice.",
    "They go to whoever is hurt worst, and complain about it all the way there.",
    "They try the stupid idea they have been saving.",
    "They talk to the enemy as if this were an ordinary conversation.",
    "They do the sensible thing and are unbearable about it.",
    "They try to finish what they were saying before the fight started.",
    "They copy what the character just did, with mixed results.",
    "They protect an object that nobody else cares about.",
    "They call out something true and no help at all.",
    "They apologise to somebody while hitting them.",
    "They notice the one odd detail that everyone else has missed, and shout it.",
    "They stay next to the person they like best, and pretend that it is tactics.",
    "They say nothing at all, which is not like them.",
]
COMPANION_DICE = {
    1: ("A companion's natural 1. Make it embarrassing and particular, not costly: the others will bring it up "
        "for weeks. Save it with journal_note, kind bit."),
    20: ("A companion's natural 20. They will never stop telling this one. Save it with journal_note, kind bit."),
}

_REACTIONS = [(4, "hostile: refuses, threatens or acts against the character"),
              (6, "unhelpful: wants them gone, gives nothing freely"),
              (8, "guarded: will deal, but wants something first"),
              (10, "helpful: gives what is asked, with a small price or condition"),
              (99, "generous: helps beyond what was asked, and expects to be remembered")]
_SYL_A = "al an ar bel bren cas dor el fen gar hal is jor kel lor mar ner or per quin ros sel tor ul ver wen yor zan".split()
_SYL_B = "a e i o u ae ia en in on ar or el".split()
_SYL_C = "bek den dra gan lis mir nor rak ren ric sa seth ta than vik wyn".split()


def _names_left(campaign: str) -> list[str]:
    entry = _get(campaign, "sealed", "names")
    if not entry:
        return []
    used = set(_get(campaign, "surprise", "names_used", []))
    names = [re.sub(r"^[-*\d.\s]+", "", ln).strip() for ln in entry["content"].splitlines()]
    return [n for n in names if n and not n.endswith(":") and n not in used]


def _draw(campaign: str, kind: str, count: int) -> list[str]:
    """Pick from a surprise table, with no repeats in a campaign until the table is used up."""
    table = SURPRISES[kind]
    used = _get(campaign, "surprise", kind, [])
    fresh = [i for i in range(len(table)) if i not in used]
    if len(fresh) < count:
        used, fresh = [], list(range(len(table)))
    picks = _rng.sample(fresh, count)
    _put(campaign, "surprise", kind, used + picks)
    return [table[i] for i in picks]


def surprise(campaign: str, kind: str, count: int = 1, about: str = "") -> dict:
    """Let the engine choose. kind: complication, twist, person, activity, omen, companion, reaction or name.
    about: for reaction, the character whose attitude applies; for name, a culture or group to draw from."""
    kind = kind.lower().strip()
    count = max(1, min(int(count), 6))
    if kind == "reaction":
        mod, who = 0, ""
        if about:
            card = _get(campaign, "card", _slug(about))
            if card:
                faction = _faction_of(campaign, card)
                mod, who = ATTITUDES.index(card["attitude"]) - 3, card["name"]
                if faction and not card.get("history"):
                    mod = ATTITUDES.index(faction["attitude"]) - 3
        dice = [_rng.randint(1, 6), _rng.randint(1, 6)]
        total = sum(dice) + mod
        result = next(text for top, text in _REACTIONS if total <= top)
        _log(campaign, "surprise", f"reaction {who}: {dice} {mod:+d} = {total}: {result}")
        return {"kind": "reaction", "roll": f"{dice[0]} + {dice[1]} {mod:+d} (attitude) = {total}", "result": result,
                "instruction": "This is how they respond at first. Play it; good play can still change it."}
    if kind == "name":
        pool = _names_left(campaign)
        if about:
            pick = [n for n in pool if about.lower() in n.lower()]
            pool = pick or pool
        chosen = _rng.sample(pool, min(count, len(pool)))
        made = []
        while len(chosen) + len(made) < count:
            made.append((_rng.choice(_SYL_A) + _rng.choice(_SYL_B) + _rng.choice(_SYL_C)).capitalize())
        used = _get(campaign, "surprise", "names_used", []) + chosen
        _put(campaign, "surprise", "names_used", used)
        out: dict[str, Any] = {"kind": "name", "names": [n.split(":", 1)[-1].strip() for n in chosen] + made}
        if made:
            out["note"] = ("The campaign's own name list is empty or used up, so some of these are generic. "
                           "Adjust them to the setting's sound.")
        return out
    if kind not in SURPRISES:
        raise GameError("kind must be one of: " + ", ".join(sorted(SURPRISES) + ["name", "reaction"]) + ".")
    results = _draw(campaign, kind, count)
    _log(campaign, "surprise", f"{kind}: " + " / ".join(results))
    how = {"complication": "Fit this to the scene and make it happen now. Do not swap it for something gentler.",
           "twist": "Build this into the adventure in the setting's own terms. It is a seed, not a script.",
           "person": "Manner | what they want right now. Give them a name from surprise('name') and a face.",
           "activity": "This is what they are doing when found. Let it shape how the meeting starts.",
           "omen": "Show it once, plainly, without explaining it.",
           "companion": "A companion is already in the middle of this when the player notices. Do it their way."}[kind]
    return {"kind": kind, "results": results, "how_to_use": how}


# ------------------------------------------------------- areas and cover

def _feature_squares(m: dict, kinds: tuple[str, ...]) -> set[tuple[int, int]]:
    out = set()
    for f in m.get("features", []):
        if f.get("kind", "other") in kinds:
            x0, y0 = int(f.get("x", 0)), int(f.get("y", 0))
            for dx in range(max(1, int(f.get("w", 1)))):
                for dy in range(max(1, int(f.get("h", 1)))):
                    out.add((x0 + dx, y0 + dy))
    return out


def _between(a: list[int], b: list[int]) -> list[tuple[int, int]]:
    """Squares a straight line passes through, not counting the two ends."""
    steps = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
    seen: list[tuple[int, int]] = []
    for i in range(1, steps):
        p = (round(a[0] + (b[0] - a[0]) * i / steps), round(a[1] + (b[1] - a[1]) * i / steps))
        if p not in seen:
            seen.append(p)
    return seen


def _cover(campaign: str, a: dict, t: dict) -> tuple[int, str]:
    """Armour class bonus the target gets from what stands between, and why. (0, '') if none or unknown.
    A creature that fills several squares attacks from, and is attacked at, whichever of them gives the
    clearest line, and it stands in other people's lines with every square it fills."""
    s, m = _get(campaign, "combat", "combat"), _get(campaign, "map", "map")
    if not s or not s.get("active") or not m:
        return 0, ""
    sa, st = _space(campaign, m, a["id"]), _space(campaign, m, t["id"])
    if sa is None or st is None or _gap(sa, st) <= 1:
        return 0, ""
    walls, crates = _feature_squares(m, ("wall",)), _feature_squares(m, ("cover",))
    others: set[tuple[int, int]] = set()                   # every square someone else is standing in
    for id in m["positions"]:
        if id not in (a["id"], t["id"]) and not (_get(campaign, "entity", id) or {}).get("dead"):
            sp = _space(campaign, m, id)
            if _gap(sp, sa) and _gap(sp, st):              # not one sharing a square with either: a rider's mount
                others.update(_squares(sp))
    best: tuple[int, str] | None = None
    for pa in _squares(sa):
        for pt in _squares(st):
            line = _between(pa, pt)
            path = set(line)
            if path & walls:
                got = (5, "a wall is in the line: three-quarters cover, +5 AC (if it blocks the line entirely, "
                          "the attack cannot be made)")
            # Cover the attacker is leaning on protects the attacker, not the target.
            elif set(line[1:] if len(line) > 1 else line) & crates or path & others:
                got = (2, "half cover, +2 AC" + (" (someone is in the line)" if path & others else ""))
            else:
                return 0, ""
            if best is None or got[0] < best[0]:
                best = got
    return best or (0, "")


def _where(m: dict, campaign: str, ref: str) -> tuple[int, int, int]:
    """The space a reference names: one square from a label like 'E6', or all the squares filled by a token
    on the map, as x and y of the top-left square and the number of squares across."""
    mm = re.fullmatch(r"\s*([A-Za-z]{1,2})\s*(\d{1,2})\s*", str(ref))
    if mm:
        col = mm.group(1).upper()
        x = ord(col[0]) - 65 if len(col) == 1 else 26 + ord(col[1]) - 65
        return (*_square(m, [x, int(mm.group(2)) - 1]), 1)
    e = _get(campaign, "entity", _slug(str(ref)))
    sp = _space(campaign, m, e["id"]) if e else None
    if sp is None:
        raise GameError(f"'{ref}' is neither a square like E6 nor someone on the map.")
    return sp


def area(campaign: str, shape: str, size_feet: int, origin: str, toward: str = "") -> dict:
    """Who is inside an area of effect. shape: sphere (radius), cube (side), cone (length) or line
    (length, 5 ft wide). origin: a square like 'E6' or a token's name; for a cone or line it is where the
    effect starts. toward: for a cone or line, the square or token it is aimed at.

    A creature is inside if any square it fills is. When the origin is a creature that fills several
    squares, a sphere or cube is centred on the middle of its space, a cone or line starts from whichever
    of its squares is nearest the target, and an emanation reaches `size_feet` out from the edge of its
    space. A cone or line aimed at such a creature is aimed at its middle."""
    import math
    m = _get(campaign, "map", "map")
    if m is None:
        raise GameError("No battle map yet. Call set_battle_map first.")
    shape = shape.lower().strip()
    from_edge = shape in ("emanation", "aura")
    if shape in ("circle", "radius", "burst", "emanation", "aura"):
        shape = "sphere"
    if shape not in ("sphere", "cube", "cone", "line"):
        raise GameError("shape must be sphere, cube, cone, line or emanation.")
    src = _where(m, campaign, origin)
    own = set(_squares(src))                               # the squares the effect comes out of
    o: tuple[float, float] = (src[0] + (src[2] - 1) / 2, src[1] + (src[2] - 1) / 2)
    start = (src[0], src[1])
    size = max(5, int(size_feet))
    dst = None
    if shape in ("cone", "line"):
        if not toward:
            raise GameError(f"A {shape} needs 'toward': the square or token it is aimed at.")
        dst = _where(m, campaign, toward)
        aim = (dst[0] + (dst[2] - 1) / 2, dst[1] + (dst[2] - 1) / 2)
        if src[0] - 0.5 <= aim[0] <= src[0] + src[2] - 0.5 and src[1] - 0.5 <= aim[1] <= src[1] + src[2] - 0.5:
            raise GameError("origin and toward are the same square.")
        start = min(own, key=lambda q: (math.hypot(q[0] - aim[0], q[1] - aim[1]), q))
        o = start
        ang = math.atan2(aim[1] - o[1], aim[0] - o[0])
    inside = set()
    for x in range(m["width"]):
        for y in range(m["height"]):
            dx, dy = (x - o[0]) * 5.0, (y - o[1]) * 5.0
            dist = math.hypot(dx, dy)
            if shape == "sphere":
                if from_edge:
                    dist = 5.0 * min(math.hypot(x - qx, y - qy) for qx, qy in own)
                ok = dist <= size + 0.01
            elif shape == "cube":
                half = size / 2
                ok = abs(dx) <= half and abs(dy) <= half if size > 5 else (x, y) in own
            elif (x, y) in own:
                ok = False
            elif shape == "cone":
                off = abs((math.atan2(dy, dx) - ang + math.pi) % (2 * math.pi) - math.pi)
                ok = dist <= size + 2.5 and off <= math.atan(0.5) + 0.12
            else:
                along = dx * math.cos(ang) + dy * math.sin(ang)
                across = abs(-dx * math.sin(ang) + dy * math.cos(ang))
                ok = 0 < along <= size + 2.5 and across <= 3.0
            if ok:
                inside.add((x, y))
    caught = []
    for id in m["positions"]:
        e = _get(campaign, "entity", id)
        if e and not e.get("dead"):
            sp = _space(campaign, m, id)
            if inside & set(_squares(sp)):                 # any square it fills
                caught.append({"name": e["name"], "kind": e["kind"], "square": _label(sp[0], sp[1]),
                               "status": _status(e)})
    hazards = sorted(_label(x, y) for x, y in inside & _feature_squares(m, ("hazard",)))
    out: dict[str, Any] = {"shape": shape, "size_feet": size, "origin": _label(*start),
                           "squares": len(inside), "inside": caught}
    if dst:
        out["toward"] = _label(dst[0], dst[1])
    if hazards:
        out["hazards_inside"] = hazards
    out["instruction"] = ("Everyone listed is in the area, friends included. Resolve each with saving_throw "
                          "and apply_damage. Walls and cover are not checked here: leave out anyone who is "
                          "plainly sheltered from the origin.")
    return out


# ------------------------------------------------------------ travel map

def _travel(campaign: str) -> dict:
    return _get(campaign, "travel", "map", {"places": {}, "routes": [], "here": ""})


def set_travel_map(campaign: str, places: list[dict] | None = None, routes: list[dict] | None = None,
                   here: str = "") -> dict:
    """Add to the map of places and the routes between them. places: [{name, note, known}]. routes:
    [{from, to, hours, kind (road, trail, river, sea, gate...), danger 0-3, note, known}]. known=false hides
    a place or route from the character until it is discovered. here: where the character is now.
    Entries merge by name, so call it again to add or reveal things."""
    t = _travel(campaign)
    for p in places or []:
        name = str(p.get("name", "")).strip()
        if not name:
            raise GameError("Every place needs a name.")
        old = t["places"].get(_slug(name), {"name": name, "known": True})
        t["places"][_slug(name)] = {**old, **{k: v for k, v in p.items() if k in ("note", "known")}, "name": old["name"]}
    for r in routes or []:
        a, b = _slug(str(r.get("from", ""))), _slug(str(r.get("to", "")))
        for end in (a, b):
            if end not in t["places"]:
                raise GameError(f"Route end '{end}' is not a place on the map. Add the place first, in this call "
                                "or an earlier one.")
        if a == b or float(r.get("hours", -1)) < 0:
            raise GameError("A route needs two different ends and hours of zero or more.")
        new = {"a": a, "b": b, "hours": float(r["hours"]), "kind": str(r.get("kind", "road")),
               "danger": max(0, min(3, int(r.get("danger", 0)))), "note": str(r.get("note", "")),
               "known": bool(r.get("known", True))}
        t["routes"] = [x for x in t["routes"] if {x["a"], x["b"]} != {a, b} or x["kind"] != new["kind"]] + [new]
    if here:
        if _slug(here) not in t["places"]:
            raise GameError(f"'{here}' is not a place on the map.")
        t["here"] = _slug(here)
    _put(campaign, "travel", "map", t)
    return {"places": len(t["places"]), "routes": len(t["routes"]),
            "here": t["places"][t["here"]]["name"] if t["here"] else "not set"}


def _routes_from(t: dict, place: str, known_only: bool = True) -> list[dict]:
    out = []
    for r in t["routes"]:
        if place in (r["a"], r["b"]) and (r["known"] or not known_only):
            other = r["b"] if r["a"] == place else r["a"]
            if known_only and not t["places"][other].get("known", True):
                continue
            line = {"to": t["places"][other]["name"], "hours": r["hours"], "kind": r["kind"]}
            if r["note"]:
                line["note"] = r["note"]
            out.append(line)
    return sorted(out, key=lambda x: x["hours"])


def _where_now(campaign: str) -> dict | None:
    t = _travel(campaign)
    if not t["here"]:
        return None
    p = t["places"][t["here"]]
    return {"here": p["name"], "note": p.get("note", ""), "known_routes": _routes_from(t, t["here"]),
            "use": "Move between these places with travel, which passes the time and lets the world act."}


def travel(campaign: str, to: str, use_hidden_routes: bool = False) -> dict:
    """Go from where the character is to another place on the travel map, by the quickest known way.
    Time passes for each leg, clocks may advance, and the road may interrupt."""
    t = _travel(campaign)
    if not t["here"]:
        raise GameError("The travel map does not say where the character is. Call set_travel_map with 'here'.")
    goal = _slug(to)
    if goal not in t["places"]:
        raise GameError(f"'{to}' is not on the travel map. Known: "
                        + ", ".join(p["name"] for p in t["places"].values() if p.get("known", True)) + ".")
    if goal == t["here"]:
        raise GameError("The character is already there.")
    usable = [r for r in t["routes"] if r["known"] or use_hidden_routes]
    best: dict[str, tuple[float, list[dict]]] = {t["here"]: (0.0, [])}
    frontier = [t["here"]]
    while frontier:
        frontier.sort(key=lambda p: best[p][0])
        cur = frontier.pop(0)
        for r in usable:
            if cur in (r["a"], r["b"]):
                nxt = r["b"] if r["a"] == cur else r["a"]
                cost = best[cur][0] + r["hours"]
                if nxt not in best or cost < best[nxt][0]:
                    best[nxt] = (cost, best[cur][1] + [{**r, "_to": nxt}])
                    frontier.append(nxt)
    if goal not in best:
        raise GameError(f"No known way from {t['places'][t['here']]['name']} to {t['places'][goal]['name']}. "
                        "Routes from here: " + (", ".join(f"{r['to']} ({r['hours']} h)" for r in
                                                          _routes_from(t, t["here"])) or "none known") + ".")
    legs, fired, ended, event = [], [], [], None
    for r in best[goal][1]:
        adv = advance_time(campaign, r["hours"], f"travel to {t['places'][r['_to']]['name']}")
        fired += adv["consequences"]
        ended += adv.get("conditions_ended", [])
        t["here"] = r["_to"]
        t["places"][r["_to"]]["known"] = True
        legs.append({"to": t["places"][r["_to"]]["name"], "hours": r["hours"], "kind": r["kind"]})
        if r["danger"] and _rng.randint(1, 6) <= r["danger"]:
            what = surprise(campaign, _rng.choice(["complication", "activity", "omen"]))["results"][0]
            event = {"on_the_way_to": t["places"][r["_to"]]["name"], "seed": what,
                     "instruction": ("Something happens on this leg. Use the seed, in this place's terms. If "
                                     "it is a fight, the character meets it tired from the road, not rested.")}
            break
    _put(campaign, "travel", "map", t)
    here = t["places"][t["here"]]
    out: dict[str, Any] = {"legs": legs, "hours": round(sum(x["hours"] for x in legs), 1), "now_at": here["name"],
                           "arrived": t["here"] == goal, "world_hours": round(_meta(campaign)["world_hours"], 1),
                           "consequences": fired, "instruction": _consequence_rule(fired)}
    if here.get("note"):
        out["place_note"] = here["note"]
    if event:
        out["event"] = event
        if t["here"] != goal:
            out["journey_interrupted"] = f"Call travel again to go on to {t['places'][goal]['name']}."
    if ended:
        out["conditions_ended"] = ended
    out["onward"] = _routes_from(t, t["here"])
    _log(campaign, "travel", " -> ".join(x["to"] for x in legs) + f" ({out['hours']} h)")
    return out


# ------------------------------------------------- rules shelf and monsters

SRD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "srd")
RULES_SHELF = "rules"
_SRD_VERSION = "srd-5.2.1-a"
_monsters: list[dict] | None = None


def rules_ready() -> bool:
    """Make sure the bundled rules reference is on the rules shelf. Cheap after the first time."""
    con, _ = _lore_db()
    row = con.execute("SELECT data FROM book WHERE shelf=? AND slug=?", (RULES_SHELF, "~version")).fetchone()
    con.close()
    if row and json.loads(row[0]).get("version") == _SRD_VERSION:
        return True
    try:
        with open(os.path.join(SRD_DIR, "books.json")) as f:
            books = json.load(f)
    except OSError:
        return False
    for filename, title in books.items():
        with open(os.path.join(SRD_DIR, filename), encoding="utf-8") as f:
            parts = _sections(f.read())
        _store_book(RULES_SHELF, f"SRD {title}", parts, {"contents": [], "source": "SRD 5.2.1, CC BY 4.0"})
    con, _ = _lore_db()
    with con:
        con.execute("INSERT OR REPLACE INTO book VALUES (?,?,?)",
                    (RULES_SHELF, "~version", json.dumps({"version": _SRD_VERSION})))
    con.close()
    return True


def rules_lookup(query: str, book: str = "", limit: int = 4) -> dict:
    """Look up the rules as written: a spell, a condition, an action, a magic item, a class feature,
    how something works. book narrows it: spells, glossary, playing, equipment, magic items, classes,
    feats, monsters, toolbox."""
    if not rules_ready():
        raise GameError("The rules reference is not installed on this server.")
    out = _search_shelf(RULES_SHELF, query, book, limit)
    if out["results"]:
        out["how_to_use"] = ("These are the rules as written (2024 rules reference). Apply them as they stand. "
                             "You may tell the player what a rule says in a sentence or two. The table rules "
                             "in the campaign's setting notes win where they differ.")
    else:
        out["note"] = ("No match in the rules reference, which covers the free core rules only. Try the "
                       "thing's exact name. If it is not there, rule on it yourself, briefly and consistently.")
    return out


def _all_monsters() -> list[dict]:
    global _monsters
    if _monsters is None:
        import gzip
        try:
            with gzip.open(os.path.join(SRD_DIR, "monsters.json.gz"), "rt", encoding="utf-8") as f:
                _monsters = json.load(f)
        except OSError:
            raise GameError("The monster reference is not installed on this server.")
    return _monsters


def _mod(score: int) -> int:
    return (int(score) - 10) // 2


def monsters(query: str = "", cr_min: float = 0, cr_max: float = 30, type: str = "", limit: int = 40) -> dict:
    """Browse the monster reference. query: part of a name. type: beast, undead, fiend and so on.
    Returns name, challenge rating, type, hit points and armour class, weakest first."""
    q, ty = query.lower().strip(), type.lower().strip()
    found = [m for m in _all_monsters()
             if (not q or q in m["name"].lower()) and (not ty or ty in m["type"].lower())
             and float(cr_min) <= float(m["challenge_rating"]) <= float(cr_max)]
    found.sort(key=lambda m: (float(m["challenge_rating"]), m["name"]))
    limit = max(1, min(int(limit), 80))
    return {"matching": len(found),
            "monsters": [{"name": m["name"], "cr": m["challenge_rating"], "type": m["type"], "size": m["size"],
                          "hp": m["hit_points"], "ac": m["armor_class"][0]["value"]} for m in found[:limit]],
            "next": "Bring one into a campaign with monster_import, then rate the fight with encounter_check."}


def _monster_sheet(m: dict) -> dict:
    abil = {k[:3]: m[k] for k in ("strength", "dexterity", "constitution", "intelligence", "wisdom", "charisma")}
    saves = {k: _mod(v) for k, v in abil.items()}
    skills = {}
    for p in m.get("proficiencies", []):
        label = str(p.get("proficiency", ""))
        if label.startswith("Saving Throw:"):
            saves[label.split(":")[1].strip().lower()[:3]] = int(p["value"])
        elif label.startswith("Skill:"):
            skills[label.split(":")[1].strip().lower()] = int(p["value"])
    attacks, other, per_round, routine = [], [], 1, ""
    for a in m.get("actions", []):
        if a["name"] == "Multiattack":
            routine = a.get("desc", "")
            counts = [x.get("count", 1) for x in a.get("actions", [])] \
                + [(a.get("action_options") or {}).get("choose", 0)]
            per_round = sum(int(c) if str(c).isdigit() else 1 for c in counts)   # 'Number of Heads' reads as 1
            continue
        dice = [d for d in a.get("damage", []) if d.get("damage_dice")]
        flat = re.search(r"Hit:\s*(\d+)\s+(\w+) damage", a.get("desc", ""))
        if "attack_bonus" in a and not dice and flat:    # tiny beasts: 'Hit: 1 Piercing damage'
            dice = [{"damage_dice": flat.group(1), "damage_type": flat.group(2)}]
        if "attack_bonus" in a and dice:
            rider = a.get("desc", "")
            cut = re.search(r"damage\.\s*(.+)$", rider, re.S)
            extra = (cut.group(1).strip() if cut else "")
            if len(dice) > 1:
                extra = ("Damage includes " + ", ".join(f"{d['damage_dice']} {str(d.get('damage_type', '')).lower()}"
                                                         for d in dice[1:]) + ". " + extra).strip()
            reach = re.search(r"(reach \d+ ft\.|range [\d/]+ ft\.)", rider)
            atk = {"name": a["name"], "to_hit": int(a["attack_bonus"]),
                   "damage": "+".join(d["damage_dice"].replace(" ", "") for d in dice).replace("+-", "-"),
                   "type": str(dice[0].get("damage_type", "")).lower()}
            if reach:
                atk["reach"] = reach.group(1).rstrip(".")
            if extra:
                atk["rider"] = extra[:400]
            attacks.append(atk)
        else:
            other.append({"name": a["name"], "text": a.get("desc", "")[:600]})
    sheet: dict[str, Any] = {
        "max_hp": m["hit_points"], "ac": m["armor_class"][0]["value"], "init": _mod(abil["dex"]),
        "abilities": abil, "saves": saves, "attacks": attacks, "attacks_per_round": max(1, per_round),
        "size": m["size"].lower(), "creature_type": m["type"], "cr": m["challenge_rating"],
        "speed": m.get("speed", {}), "senses": m.get("senses", {}), "languages": m.get("languages", ""),
        "resist": [str(x).lower() for x in m.get("damage_resistances", [])],
        "immune": [str(x).lower() for x in m.get("damage_immunities", [])],
        "vulnerable": [str(x).lower() for x in m.get("damage_vulnerabilities", [])],
        "condition_immunities": [str(x).lower() for x in m.get("condition_immunities", [])],
        "source": f"{m['name']}, SRD 5.2.1",
    }
    if skills:
        sheet["skills"] = skills
    if routine:
        sheet["multiattack"] = routine
    if other:
        sheet["other_actions"] = other
    for key, label in (("special_abilities", "traits"), ("bonus_actions", "bonus_actions"),
                       ("reactions", "monster_reactions"), ("legendary_actions", "legendary_actions")):
        items = [{"name": x["name"], "text": x.get("desc", "")[:600]} for x in m.get(key, [])]
        if items:
            sheet[label] = items
    return sheet


def monster_import(campaign: str, monster: str, names: list[str] | None = None, kind: str = "creature") -> dict:
    """Bring a monster from the rules reference into a campaign as a ready stat sheet. names: what to
    call each copy (default: one copy under the monster's own name). kind: creature (enemy), ally or npc."""
    pool = _all_monsters()
    q = monster.lower().strip()
    hit = next((m for m in pool if m["name"].lower() == q), None)
    if hit is None:
        close = [m["name"] for m in pool if q and q in m["name"].lower()]
        if len(close) == 1:
            hit = next(m for m in pool if m["name"] == close[0])
        else:
            raise GameError(f"No monster called '{monster}' in the rules reference."
                            + (f" Close: {', '.join(close[:12])}." if close else " Browse with monsters."))
    if kind not in ("creature", "ally", "npc"):
        raise GameError("kind must be creature, ally or npc.")
    sheet = _monster_sheet(hit)
    saved = []
    for name in (names or [hit["name"]]):
        upsert_entity(campaign, name, kind, json.loads(json.dumps(sheet)))
        saved.append(name)
    out: dict[str, Any] = {"imported": hit["name"], "as": saved, "cr": hit["challenge_rating"],
                           "hp": sheet["max_hp"], "ac": sheet["ac"],
                           "attacks": [f"{a['name']} +{a['to_hit']} {a['damage']} {a['type']}" for a in attacks_of(sheet)],
                           "attacks_per_round": sheet["attacks_per_round"]}
    if sheet.get("other_actions"):
        out["other_actions"] = [x["name"] for x in sheet["other_actions"]]
        out["note"] = ("Actions that are not attack rolls (breath, spells, auras) are on the sheet as text. "
                       "Resolve them with saving_throw, apply_damage and area.")
    return out


def attacks_of(sheet: dict) -> list[dict]:
    return sheet.get("attacks", [])
