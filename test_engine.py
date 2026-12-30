"""Quick checks that the rules behave. Run with: python test_engine.py"""
import os
import re
import time
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp()
import engine as g  # noqa: E402

C = "test"

g.upsert_entity(C, "Vilik", "pc", {"max_hp": 40, "ac": 15, "max_slots": {"1": 2}})
g.upsert_entity(C, "Ghoul", "creature", {
    "max_hp": 22, "ac": 12, "init": 2, "saves": {"con": 0}, "immune": ["poison"],
    "attacks": [{"name": "Claws", "to_hit": 4, "damage": "2d4+2", "type": "slashing"}]})

# dice
for _ in range(200):
    r = g.roll_expr("2d6+3")
    assert 5 <= r["total"] <= 15
    assert 4 <= g.roll_expr("1d4+1d6+2")["total"] <= 12
assert 4 <= g.roll_expr("2d6", crit=True)["total"] <= 24
try:
    g.roll_expr("banana")
    raise AssertionError("bad dice accepted")
except g.GameError:
    pass

# session and danger directive
s = g.session_start(C)
assert s["session"] == 1 and len(s["party"]) == 1

# combat: engine rolls for the ghoul, player supplies their own
order = g.start_combat(C, ["Vilik", "Ghoul"], {"Vilik": 14})
assert len(order["order"]) == 2
hits = 0
for _ in range(60):
    g.heal(C, "Vilik", 100)
    out = g.creature_attack(C, "Ghoul", "Vilik", "Claws")
    if out["hit"]:
        hits += 1
        assert out["damage_dealt"] >= 4 and out["target"]["hp"] < 40
assert 10 < hits < 55, hits  # needs 11+ on the die: about half

# player attack vs hidden AC, immunity, kill
assert not g.player_attack(C, "Vilik", "Ghoul", 11, 7, 9)["hit"]
assert g.player_attack(C, "Vilik", "Ghoul", 12, 8, 9)["hit"]
assert g.apply_damage(C, "Ghoul", 30, "poison")["damage_dealt"] == 0
k = g.apply_damage(C, "Ghoul", 50, "slashing")
assert k["target"]["status"] == "dead"
try:
    g.creature_attack(C, "Ghoul", "Vilik")
    raise AssertionError("dead creature attacked")
except g.GameError:
    pass

# dropping, death saves, death
g.heal(C, "Vilik", 100)
d = g.apply_damage(C, "Vilik", 45, "necrotic")
assert d["target"]["hp"] == 0 and "unconscious" in d["target"]["conditions"]
assert g.death_save(C, "Vilik", 5)["death_saves"]["failures"] == 1
assert g.apply_damage(C, "Vilik", 3, "slashing")["events"]
final = g.death_save(C, "Vilik", 1)
assert final["pc"]["status"] == "dead"

# massive damage kills outright
g.upsert_entity(C, "Mara", "pc", {"max_hp": 10, "ac": 12})
assert g.apply_damage(C, "Mara", 25)["target"]["status"] == "dead"

# slots
g.upsert_entity(C, "Tam", "pc", {"max_hp": 20, "ac": 12, "max_slots": {"1": 1}})
g.spend_slot(C, "Tam", 1)
try:
    g.spend_slot(C, "Tam", 1)
    raise AssertionError("spent a slot that was not there")
except g.GameError:
    pass

# clocks advance with time, and a long rest costs something
g.set_clock(C, "The Ritual", 3, ["Livestock found drained", "A child goes missing", "The ritual completes"],
            hours_per_segment=6)
assert g.advance_time(C, 5, "travel")["consequences"] == []
r = g.rest(C, "long")
assert len(r["consequences"]) == 2 and "Tam" in r["restored"]
assert g.tick_clock(C, "The Ritual", 1, "failed to stop the cult")["consequences"][0]["segment"] == 3

# sealed notes
g.seal(C, "villain", "Father Aldous wants the bell silenced.", ["act1"])
assert g.sealed_index(C)["entries"][0]["key"] == "villain"
assert "Aldous" in g.open_sealed(C, "villain")["content"]

# danger directive kicks in after quiet sessions
g.session_end(C, "Test", [])
C2 = "quiet"
g.upsert_entity(C2, "Vilik", "pc", {"max_hp": 40, "ac": 15})
for _ in range(3):
    g.session_start(C2)
    g.session_end(C2, "Nothing happened.", [])
assert "must" in g.session_start(C2)["danger_directive"]

# battle map: positions are stored, moves measured, and the grid comes back on the player's turn
C3 = "map"
g.upsert_entity(C3, "Vilik", "pc", {"max_hp": 40, "ac": 15})
g.upsert_entity(C3, "Wolf", "creature", {"max_hp": 11, "ac": 13,
                "attacks": [{"name": "Bite", "to_hit": 4, "damage": "2d4+2"}]})
m = g.set_battle_map(C3, 12, 10, [{"name": "Boulder", "kind": "cover", "x": 7, "y": 4, "w": 2, "h": 1}],
                     {"Vilik": [5, 7], "Wolf": [2, 6]})
assert len(m["map"]["tokens"]) == 2
mv = g.move_token(C3, "Wolf", 4, 7)
assert mv["distance_feet"] == 10 and mv["square"] == "E8"
bm = g.battle_map(C3)["map"]
assert bm["svg"].startswith("<svg") and bm["svg"].endswith("</svg>") and ">Vilik<" in bm["svg"] and ">Wolf<" in bm["svg"]
assert bm["text_grid"].splitlines()[0].split()[:3] == ["A", "B", "C"]
assert [t["square"] for t in bm["tokens"] if t["name"] == "Vilik"] == ["F8"]
assert bm["features"][0]["squares"] == "H5-I5"
import xml.dom.minidom
xml.dom.minidom.parseString(bm["svg"])
try:
    g.move_token(C3, "Wolf", 40, 7)
    raise AssertionError("moved off the grid")
except g.GameError:
    pass
g.start_combat(C3, ["Vilik", "Wolf"], {"Vilik": 25})
t = g.next_turn(C3)
assert t["now_acting"]["name"] == "Wolf" and "map" not in t
t = g.next_turn(C3)
assert t["now_acting"]["name"] == "Vilik" and t["map"]["tokens"] and "draw_grid" in t
# the player's turn says where everything is and sends the Narrator to map_view; the drawing is not in it
assert "svg" not in t["map"] and t["map"]["text_grid"] and "map_view" in t["draw_grid"]
assert "map_view" in t["map"]["how_to_show"]

# skill checks: stakes are committed before the roll and come back unchanged
C4 = "story"
g.upsert_entity(C4, "Vilik", "pc", {"max_hp": 40, "ac": 15})
try:
    g.resolve_check(C4, 15)
    raise AssertionError("resolved a check that was never set")
except g.GameError:
    pass
try:
    g.set_check(C4, "Vilik", "Persuasion", 15, "")
    raise AssertionError("accepted a check with no cost of failure")
except g.GameError:
    pass
g.set_check(C4, "Vilik", "Persuasion", 15, "The guard calls the captain.", "The guard looks away.")
r = g.resolve_check(C4, 14)
assert not r["success"] and r["margin"] == -1 and "captain" in r["result"]
g.set_check(C4, "Vilik", "Stealth", 12, "Seen.", "Unseen.")
assert g.resolve_check(C4, 12)["success"]

# character cards: wants, secrets and attitudes that remember why they changed
g.save_card(C4, "Mother Hesk", {"want": "Her son back from the mine", "voice": "Dry, exact, never raises it",
                                 "secret": "She sold the map", "attitude": "wary"})
assert g.get_card(C4, "mother hesk")["secret"] == "She sold the map"
assert "do not load it again" in g.get_card(C4, "Mother Hesk")["reuse"]         # one load lasts while in view
a = g.adjust_attitude(C4, "Mother Hesk", 2, "Vilik brought word of her son")
assert a["attitude"] == "warm" and len(a["remembers"]) == 1
assert g.adjust_attitude(C4, "Mother Hesk", -9, "Vilik lied to her")["attitude"] == "hostile"
start = g.session_start(C4)
assert start["cast"][0]["name"] == "Mother Hesk" and "Narrator's playbook" in start["playbook"]
rules = " ".join(start["playbook"].split())                                     # lookups are made once, not per reply
assert "Load each card once a session" in rules and "One search per subject is enough" in rules

# setting notes are per campaign and come back at session start
assert "None saved" in g.session_start("fresh")["setting_notes"]
g.set_setting_notes("fresh", "Ravenloft", "Gothic dread that builds slowly.", ["2e fear and horror checks"])
assert g.session_start("fresh")["setting_notes"]["setting"] == "Ravenloft"

# the Author gets the procedure and the campaign state; a session guide is flagged at session start
b = g.author_brief(C4)
assert "Author's procedure" in b["procedure"]
# the brief carries each card in summary; the whole card, secret included, is one get_card away
assert b["cast"][0] == {"name": "Mother Hesk", "attitude": "hostile", "want": "Her son back from the mine"}
assert "get_card" in b["cast_note"] and g.get_card(C4, "Mother Hesk")["secret"] == "She sold the map"
assert "No session guide" in g.session_start(C4)["prepared"]
g.seal(C4, "next-session", "Open on the bridge.", ["session-1"])
assert "next-session" in g.session_start(C4)["prepared"]

# the Reviewer: session records, player feedback, the log since the session began, and review status
C5 = "review"
g.upsert_entity(C5, "Vilik", "pc", {"max_hp": 40, "ac": 15})
g.session_start(C5)
g.apply_damage(C5, "Vilik", 7, "slashing", "a knife")
g.add_feedback(C5, "The harbour scene dragged.")
e = g.session_end(C5, "Vilik reached the harbour.", ["Who sent the knife?"], "Scene 1: ... Scene 2: ...")
assert "Reviewer" in e["next"]
rb = g.reviewer_brief(C5)
assert "Reviewer's procedure" in rb["procedure"] and not rb["already_reviewed"]
assert rb["session_records"][0]["record"].startswith("Scene 1") and rb["pc_damage_taken_this_session"] == 7
assert any("knife" in line for line in rb["engine_log_this_session"])
assert rb["player_feedback"][0]["text"] == "The harbour scene dragged."
assert "Not yet written" in g.finish_review(C5)["warning"]
g.seal(C5, "next-session", "Open at the customs house.")
g.seal(C5, "narrator-notes", "Make the harbourmaster bargain.")
assert g.finish_review(C5)["warning"] == "Next session is prepared."
s2 = g.session_start(C5)
assert s2["review_status"] == "Up to date." and "narrator-notes" in s2["narrator_notes"]
assert [f["text"] for f in s2["player_feedback"]] == ["The harbour scene dragged."]
g.session_end(C5, "More happened.", [])
assert "never reviewed" in g.session_start(C5)["review_status"]

# grounding: the primer is delivered once, then recalled; a campaign without one still orients the player
assert "No common knowledge" in g.session_start("bare")["grounding"]
C6 = "ground"
g.seal(C6, "common-knowledge", "You are Vilik, a gate trader. Hesk is your quartermaster.")
first = g.session_start(C6)
assert "where you stand" in first["grounding"] and "Hesk" in first["common_knowledge"]
g.session_end(C6, "x", [])
assert "has been given the basics" in g.session_start(C6)["grounding"]
assert "Grounding the player" in first["playbook"] and "common-knowledge" in g.author_brief(C6)["procedure"]

# lore briefs are listed at session start so the Narrator knows what is prepared
g.seal(C6, "lore-the-gates", "The gates are stone arches opened by command words.")
ls = g.session_start(C6)
assert ls["lore_briefs"] == ["lore-the-gates"] and "## Lore" in ls["playbook"]
assert "lore briefs" in g.author_brief(C6)["procedure"] and "Lore balance" in g.reviewer_brief(C6)["procedure"]

# full sheet: extra fields are kept, resources are spent and come back on the right rest
C7 = "sheet"
g.upsert_entity(C7, "Vilik", "pc", {
    "max_hp": 73, "ac": 16, "skills": {"persuasion": 11}, "max_slots": {"1": 4},
    "resources": {"Bardic Inspiration": {"max": 5, "recharge": "short"},
                  "Luck Points": {"max": 3, "recharge": "long"}}})
assert g.get_entity(C7, "Vilik")["skills"]["persuasion"] == 11
assert g.use_resource(C7, "Vilik", "bardic inspiration", 2)["left"] == 3
g.use_resource(C7, "Vilik", "Luck Points", 3)
try:
    g.use_resource(C7, "Vilik", "Luck Points")
    raise AssertionError("spent a luck point that was not there")
except g.GameError:
    pass
g.rest(C7, "short")
v = g.get_entity(C7, "Vilik")["resources"]
assert v["Bardic Inspiration"]["current"] == 5 and v["Luck Points"]["current"] == 0
g.rest(C7, "long")
assert g.get_entity(C7, "Vilik")["resources"]["Luck Points"]["current"] == 3
g.upsert_entity(C7, "Vilik", "pc", {"level": 8})
assert g.get_entity(C7, "Vilik")["resources"]["Bardic Inspiration"]["current"] == 5
assert C7 not in [c["campaign"] for c in g.list_campaigns()["campaigns"]]  # no setting yet: hidden
assert "resources" in g.session_start(C7)["party"][0]

# starting a new campaign: saved settings, characters and table rules are reused
g.set_setting_notes(C7, "Aldenshire", "Pulpy and fast.", ["I roll my own dice."], "Shards linked by gates.")
g.apply_damage(C7, "Vilik", 30)
g.use_resource(C7, "Vilik", "Luck Points", 2)
names = [c["campaign"] for c in g.list_campaigns()["campaigns"]]
assert C7 in names and "review" not in names
guide = g.campaign_setup_guide()
assert "review" in guide["existing_campaigns"]
assert "Starting a new campaign" in guide["procedure"]
assert any(x["name"] == "Aldenshire" for x in guide["saved_settings"])
assert any(x["name"] == "Vilik" for x in guide["saved_characters"])
assert guide["saved_table_rules"] == ["I roll my own dice."]
nc = g.create_campaign("Aldenshire 2", "aldenshire", character="vilik")
assert nc["campaign"] == "aldenshire-2" and nc["setting_notes"]["description"] == "Shards linked by gates."
assert nc["setting_notes"]["table_rules"] == ["I roll my own dice."]
copy = g.get_entity("aldenshire-2", "Vilik")
assert copy["hp"] == 73 and copy["resources"]["Luck Points"]["current"] == 3 and copy["skills"]["persuasion"] == 11
assert g.get_entity(C7, "Vilik")["hp"] == 43
try:
    g.create_campaign("aldenshire-2", "aldenshire")
    raise AssertionError("created a campaign over an existing one")
except g.GameError:
    pass
try:
    g.create_campaign("mystery", "Nowhere")
    raise AssertionError("created a campaign with no setting described")
except g.GameError:
    pass
inv = g.create_campaign("dunes", "The Glass Dunes", description="Invent one: desert survival horror.",
                        tone="Harsh and desperate.")
assert inv["setting_notes"]["table_rules"] == ["I roll my own dice."] and "None yet" in inv["character"]
assert "invent the world" in g.author_brief("dunes")["procedure"]

# a session opened during prep and never played is not counted, and the briefing is still owed
C8 = "stray"
g.upsert_entity(C8, "Vilik", "pc", {"max_hp": 40, "ac": 15})
assert g.session_start(C8)["session"] == 1
g.seal(C8, "common-knowledge", "You are Vilik.")
again = g.session_start(C8)
assert again["session"] == 1 and "where you stand" in again["grounding"]
g.apply_damage(C8, "Vilik", 5)
g.session_end(C8, "Played.", [])
later = g.session_start(C8)
assert later["session"] == 2 and "has been given the basics" in later["grounding"]
g.apply_damage(C8, "Vilik", 5)
assert g.session_start(C8)["session"] == 3

# an attack that Shield would turn is paused for the player; other hits land as before
C9 = "react"
g.upsert_entity(C9, "Vilik", "pc", {"max_hp": 73, "ac": 16, "reactions": [{"name": "Shield", "ac_bonus": 5}]})
g.upsert_entity(C9, "Raider", "creature", {"max_hp": 20, "ac": 12,
                "attacks": [{"name": "Bolt", "to_hit": 5, "damage": "1d6+2"}]})
def new_turn(c, who):
    e = g.get_entity(c, who)
    e["reaction_used"] = False
    e.pop("ac_until_turn", None)
    g._put(c, "entity", e["id"], e)


seen = {"pending": 0, "miss": 0, "hit": 0}
for _ in range(300):
    new_turn(C9, "Vilik")
    r = g.creature_attack(C9, "Raider", "Vilik", "Bolt")
    assert "rolls" in r["tell_player"]
    if r.get("pending"):
        seen["pending"] += 1
        hp = g.get_entity(C9, "Vilik")["hp"]
        total = int(r["roll"].split("=")[1])
        assert 16 <= total < 21 and hp == g.get_entity(C9, "Vilik")["hp"]
        if seen["pending"] % 2:
            done = g.resolve_attack(C9, "Shield")
            assert not done["hit"] and g.get_entity(C9, "Vilik")["hp"] == hp
        else:
            done = g.creature_attack(C9, "Raider", "Vilik", "RESOLVE")
            assert done["hit"] and g.get_entity(C9, "Vilik")["hp"] < hp
    elif r["hit"]:
        seen["hit"] += 1
    else:
        seen["miss"] += 1
    g.heal(C9, "Vilik", 100)
assert seen["pending"] > 30 and seen["miss"] > 80 and seen["hit"] > 20, seen
new_turn(C9, "Vilik")
first = g.creature_attack(C9, "Raider", "Vilik", "Bolt")
while not first.get("pending"):
    g.heal(C9, "Vilik", 100)
    first = g.creature_attack(C9, "Raider", "Vilik", "Bolt")
nxt = g.creature_attack(C9, "Raider", "Vilik", "Bolt")
assert nxt["earlier_attack_applied"]["hit"]
if nxt.get("pending"):
    g.resolve_attack(C9)
try:
    g.resolve_attack(C9)
    raise AssertionError("resolved an attack that was not pending")
except g.GameError:
    pass

# reactions are recognised on any sheet, by name, and each kind does its own thing
CR = "react2"
bard = g.upsert_entity(CR, "Sella", "pc", {
    "max_hp": 200, "ac": 15, "proficiency_bonus": 3, "level": 6, "abilities": {"dex": 16},
    "features": ["Cutting Words: reaction, subtract a Bardic Inspiration die", "Lucky: 3 Luck Points",
                 {"name": "Uncanny Dodge", "text": "halve an attack's damage"}, "Shield Master: not a reaction here"],
    "spells": {"1": ["Shield (once per long rest free)", "Shield of Faith", "Healing Word"]},
    "resources": {"Bardic Inspiration (d8)": {"max": 2, "recharge": "short"}, "Luck Points": {"max": 1}}})
kinds = {r["name"]: r for r in bard["reactions"]}
assert sorted(kinds) == ["Cutting Words", "Lucky", "Shield", "Uncanny Dodge"]
assert kinds["Cutting Words"]["die"] == "1d8" and kinds["Cutting Words"]["resource"] == "Bardic Inspiration (d8)"
assert kinds["Lucky"]["uses_reaction"] is False and kinds["Shield"]["until_next_turn"]
assert "reactions" not in g.upsert_entity(CR, "Plain", "pc", {"max_hp": 10, "features": ["Second Wind"]})
g.upsert_entity(CR, "Archer", "creature", {"max_hp": 20, "ac": 12, "attacks": [
    {"name": "Bow", "to_hit": 6, "damage": "2d6+4", "reach": "range 80/320 ft"}]})


def until_pending(want=None):
    for _ in range(400):
        new_turn(CR, "Sella")
        r = g.creature_attack(CR, "Archer", "Sella", "Bow")
        if r.get("pending") and (want is None or want in [o["name"] for o in r["reactions_available"]]):
            return r
        if r.get("pending"):
            g.resolve_attack(CR)
        g.heal(CR, "Sella", 500)
    raise AssertionError(f"never offered {want}")


r = until_pending("Cutting Words")
names = [o["name"] for o in r["reactions_available"]]
assert "Uncanny Dodge" in names and "Lucky" in names and "damage_roll" not in r
total = int(r["roll"].split("=")[-1])
try:
    g.resolve_attack(CR, "Cutting Words")                                  # needs the player's die
    raise AssertionError("Cutting Words accepted without a roll")
except g.GameError:
    pass
hp = g.get_entity(CR, "Sella")["hp"]
done = g.resolve_attack(CR, "Cutting Words", roll=total - 15 + 1)          # exactly enough
assert not done["hit"] and "1 left" in done["spent"] and g.get_entity(CR, "Sella")["hp"] == hp
assert g.get_entity(CR, "Sella")["reaction_used"]
r = g.creature_attack(CR, "Archer", "Sella", "Bow")                        # same round: the reaction is gone
while not r["hit"]:
    r = g.creature_attack(CR, "Archer", "Sella", "Bow")
assert r.get("pending") and [o["name"] for o in r["reactions_available"]] == ["Lucky"]    # Lucky costs no reaction
done = g.resolve_attack(CR, "Lucky")
assert "lower die" in done["roll"] and "0 left" in done["spent"] and not done.get("pending")
g.heal(CR, "Sella", 500)
r = until_pending("Uncanny Dodge")                                         # Lucky is spent: not offered again
assert "Lucky" not in [o["name"] for o in r["reactions_available"]]
hp = g.get_entity(CR, "Sella")["hp"]
done = g.creature_attack(CR, "Archer", "Sella", "RESOLVE Uncanny Dodge")
assert done["hit"] and "halved" in done["damage_roll"]
lost = hp - g.get_entity(CR, "Sella")["hp"]
low, high = (4, 14) if done["critical"] else (3, 8)                        # 2d6+4 is 6 to 16, halved; a critical
assert low <= lost <= high, (lost, done["critical"])                       # hit doubles the dice: 8 to 28, halved
r = until_pending("Shield")
g.resolve_attack(CR, "Shield")
assert g.get_entity(CR, "Sella")["ac_until_turn"] == 5
for _ in range(60):                                                        # the ward holds for the rest of the round
    r = g.creature_attack(CR, "Archer", "Sella", "Bow")
    assert "warded" in r
    if r["hit"]:
        assert int(r["roll"].split("=")[-1]) >= 20 or "natural 20" in r["roll"].lower() or r["critical"] or r.get("pending") is None
    g.heal(CR, "Sella", 500)
e = g.get_entity(CR, "Sella")
for x in e["reactions"]:
    if x["name"] == "Uncanny Dodge":
        x["auto"] = True                                                   # a standing order from the player
g._put(CR, "entity", e["id"], e)
for _ in range(200):
    new_turn(CR, "Sella")
    r = g.creature_attack(CR, "Archer", "Sella", "Bow")
    if r["hit"] and not r.get("pending"):
        assert "halved" in r["damage_roll"] and "standing_order" in r
        break
    if r.get("pending"):
        g.resolve_attack(CR)
    g.heal(CR, "Sella", 500)
else:
    raise AssertionError("the standing order never fired")
g.set_condition(CR, "Sella", "stunned", True)                              # no reactions while unable to act
new_turn(CR, "Sella")
for _ in range(40):
    assert not g.creature_attack(CR, "Archer", "Sella", "Bow").get("pending")
    g.heal(CR, "Sella", 500)

# sheet check: any character saved is told what is missing
gaps = " ".join(g.sheet_check(g.get_entity(CR, "Plain")))
assert "attacks" in gaps and "saves" in gaps and "notes" in gaps and "max_slots" not in gaps
full = {"max_hp": 30, "ac": 14, "class": "Rogue", "level": 4, "proficiency_bonus": 2,
        "abilities": {a: 10 for a in ("str", "dex", "con", "int", "wis", "cha")},
        "saves": {a: 0 for a in ("str", "dex", "con", "int", "wis", "cha")}, "skills": {"stealth": 6},
        "attacks": [{"name": "Shortsword", "to_hit": 5, "damage": "1d6+3", "type": "piercing"}],
        "features": ["Sneak Attack 2d6", "Uncanny Dodge"],
        "notes": "A former customs clerk who wants her name cleared, looks after a younger brother, and owes the Guild."}
saved = g.library_save("Tess", full)
assert "sheet_is_missing" not in saved and saved["reactions_the_engine_will_offer"] == ["Uncanny Dodge"]
assert "spellcasting" in " ".join(g.library_save("Wiz", {"max_hp": 9, "spells": {"1": ["Shield"]}})["sheet_is_missing"])
for gone in ("tess", "wiz"):                                               # leave the library as later checks expect
    g._put(g.LIBRARY, "character", gone, None)
    g._put(g.LIBRARY, "previous", gone, None)

# things the rehearsal found
RH = "rehearse"
rogue = {"max_hp": 31, "ac": 15, "level": 4, "features": ["Sneak Attack: 2d6 extra damage once per turn", "Uncanny Dodge"],
         "attacks": [{"name": "Shortsword", "to_hit": 6, "damage": "1d6+4", "type": "piercing"}]}
g.library_save("Rhea", rogue)
plain = g.upsert_entity(RH, "Plainblade", "pc", {**rogue, "features": []})
copied = g.upsert_entity(RH, "Rhea", "pc", {"from_library": True})          # no second copy of the sheet needed
assert copied["attacks"][0]["name"] == "Shortsword" and copied["hp"] == 31 and "library" not in copied
assert g._dpr(copied, 12) > g._dpr(plain, 12) + 4                            # Sneak Attack counts in fight ratings
assert not any("resources" in x for x in g.sheet_check(copied))             # 'once per turn' is not a limited use
try:
    g.upsert_entity(RH, "Nobody", "pc", {"from_library": True})
    raise AssertionError("copied a character who is not in the library")
except g.GameError:
    pass
g.monster_import(RH, "Ghoul")
sc = g.start_combat(RH, ["Rhea", "Ghoul"], {"Rhea": 1})                      # the ghoul goes first and is briefed
assert sc["first_turn"]["routine"].startswith("The ghoul makes two Bite") and "set_battle_map" in sc["next"]
sc = g.start_combat(RH, ["Rhea", "Ghoul"], {"Rhea": 40})
assert sc["first_turn"]["now_acting"]["kind"] == "pc" and "map" not in sc["first_turn"]
g.set_battle_map(RH, 8, 6, [{"name": "gap in the jetty", "kind": "hazard", "x": 3, "y": 1, "w": 1, "h": 1},
                             {"name": "grain sacks", "kind": "cover", "x": 5, "y": 2, "w": 1, "h": 2}],
                 {"Rhea": [1, 1], "Ghoul": [2, 1]})
svg = g.battle_map(RH)["map"]["svg"]
assert ">grain<" in svg and ">sacks<" in svg and ">jetty<" in svg            # labels wrap on whole words
assert svg.rstrip("</svg>").rsplit("<text", 1)[1].count("1 square = 5 ft") == 1   # and the legend is still the legend
assert g._wrap_label("gap in the jetty", 7, 3) == ["gap in", "the", "jetty"] and g._wrap_label("portcullis", 6, 1) == ["portc…"]
for _ in range(60):
    r = g.creature_attack(RH, "Ghoul", "Rhea", "Bite")
    if r.get("pending"):
        done = g.resolve_attack(RH, "Uncanny Dodge")
        assert "spend" not in done and "halved" in done["damage_roll"]
        break
    g.heal(RH, "Rhea", 100)
else:
    raise AssertionError("no hit to dodge")
g.end_combat(RH)
g._put(g.LIBRARY, "character", "rhea", None)

# canon: a new campaign in a saved setting sees the lore written for earlier ones
g.create_campaign("canon-a", "Glasswater", description="Canals. Gates open by spoken word.", tone="Wet.")
g.seal("canon-a", "lore-the-metal", "The metal is called sunbrass.")
g.seal("canon-a", "villain", "Secret.")
g.create_campaign("canon-b", "glasswater")
est = g.author_brief("canon-b")["established_in_this_setting"]
assert [e["subject"] for e in est] == ["the-metal"] and "sunbrass" in est[0]["text"]
assert g.author_brief("canon-b")["setting_notes"]["description"].startswith("Canals")
assert "binding" in g.author_brief("canon-b")["procedure"]
assert g.author_brief(C7)["established_in_this_setting"] == []
# notes saved before canon versions existed, then edited, carry no version: the brief still works,
# and that campaign's lore is not offered as canon
g._put("canon-old", "setting", "notes", {"setting": "Glasswater", "tone": "Wet.", "saved_at": 1})
g.set_setting_notes("canon-old", "Glasswater", "Wetter.")
g.seal("canon-old", "lore-the-old-name", "An older name for the metal.")
est = g.author_brief("canon-b")["established_in_this_setting"]
assert [e["subject"] for e in est] == ["the-metal"]
g.archive_campaign("canon-old")

# encounter check: weak enemies rate low, heavy ones high, and a crowd is flagged
CE = "enc"
g.upsert_entity(CE, "Vilik", "pc", {"max_hp": 73, "ac": 16, "attacks": [
    {"name": "Eldritch Blast", "to_hit": 8, "damage": "1d10+5", "count": 2}]})
g.upsert_entity(CE, "Raider", "creature", {"max_hp": 11, "ac": 13,
                "attacks": [{"name": "Bolt", "to_hit": 4, "damage": "1d6+2"}]})
g.upsert_entity(CE, "Brute", "creature", {"max_hp": 85, "ac": 15, "attacks_per_round": 2,
                "attacks": [{"name": "Maul", "to_hit": 8, "damage": "2d10+5"}]})
g.upsert_entity(CE, "Hamund", "ally", {"max_hp": 40, "ac": 16,
                "attacks": [{"name": "Crossbow", "to_hit": 6, "damage": "1d10+3"}]})
weak = g.encounter_check(CE, ["Raider", "Raider"])
assert weak["rating"] in ("trivial", "light"), weak
hard = g.encounter_check(CE, ["Brute", "Raider", "Raider"])
assert hard["rating"] in ("dangerous", "deadly") and hard["expected_hp_lost"] > weak["expected_hp_lost"], hard
eased = g.encounter_check(CE, ["Brute", "Raider", "Raider"], ["Hamund"])
assert eased["expected_hp_lost"] < hard["expected_hp_lost"]
assert "warning" in g.encounter_check(CE, ["Raider"] * 6)
assert abs(g._avg("2d6+3") - 10) < 1e-9 and abs(g._avg("2d6+3", True) - 7) < 1e-9

# concentration: damage calls for the player's save; creatures roll their own
g.concentrate(CE, "Vilik", "Hypnotic Pattern")
ev = g.apply_damage(CE, "Vilik", 30)["events"]
assert any("Constitution save, DC 15" in x for x in ev), ev
assert g.concentrate(CE, "Vilik", "")["ended"] == "Hypnotic Pattern"
assert not g.apply_damage(CE, "Vilik", 5)["events"]
g.concentrate(CE, "Brute", "Hold Person")
outcomes = set()
for _ in range(60):
    g.concentrate(CE, "Brute", "Hold Person")
    ev = g.apply_damage(CE, "Brute", 1)["events"]
    outcomes.add("loses" if any("loses" in x for x in ev) else "holds")
    g.heal(CE, "Brute", 100)
assert outcomes == {"loses", "holds"}

# backups: a snapshot restores one campaign and leaves the others alone
g.set_setting_notes(CE, "Enc", "test")
b = g.snapshot("test", 0)
assert b and g.list_backups()["backups"][0]["backup"] == b
g.apply_damage(CE, "Vilik", 20)
hp_now = g.get_entity(CE, "Vilik")["hp"]
g.apply_damage(C9, "Vilik", 7)
other = g.get_entity(C9, "Vilik")["hp"]
time_gap = __import__("time"); time_gap.sleep(1.1)
r = g.restore_campaign(CE, b)
assert g.get_entity(CE, "Vilik")["hp"] > hp_now and g.get_entity(C9, "Vilik")["hp"] == other
assert r["undo"]
for bad in ("../engine.db", "nope.db"):
    try:
        g.restore_campaign(CE, bad)
        raise AssertionError("restored from a bad backup name")
    except g.GameError:
        pass
assert g.snapshot("again") is None  # too soon after the last one

# archive hides a campaign without deleting it
assert CE in [c["campaign"] for c in g.list_campaigns()["campaigns"]]
g.archive_campaign(CE)
assert CE not in [c["campaign"] for c in g.list_campaigns()["campaigns"]]
assert g.get_entity(CE, "Vilik")["max_hp"] == 73
g.archive_campaign(CE, False)
assert CE in [c["campaign"] for c in g.list_campaigns()["campaigns"]]

# conditions: effects on the engine's own rolls, durations, repeated saves
CC = "conds"
g.upsert_entity(CC, "Vilik", "pc", {"max_hp": 60, "ac": 15})
g.upsert_entity(CC, "Tamsin", "ally", {"max_hp": 12, "ac": 13, "saves": {"wis": 2},
                                       "attacks": [{"name": "Bow", "to_hit": 5, "damage": "1d8+3", "type": "piercing"}]})
g.upsert_entity(CC, "Brute", "creature", {"max_hp": 400, "ac": 12, "saves": {"wis": -5, "con": 30},
                                           "attacks": [{"name": "Maul", "to_hit": 5, "damage": "1d4", "type": "bludgeoning"}]})
c = g.set_condition(CC, "Brute", "Poisoned", True, rounds=2)
assert c["rounds_left"] == 2 and "Disadvantage" in c["rule"]
out = g.creature_attack(CC, "Brute", "Vilik")
assert "disadvantage" in out["rolled_with"] and "Brute is poisoned" in out["rolled_with"]
g.set_condition(CC, "Vilik", "restrained", True)
out = g.creature_attack(CC, "Brute", "Vilik")
assert out["rolled_with"].startswith("a straight roll")       # advantage and disadvantage cancel
g.set_condition(CC, "Vilik", "restrained", False)
assert g.get_entity(CC, "Vilik")["conditions"] == []
c = g.set_condition(CC, "Vilik", "frightened, save wis 14", True, source="Brute")   # duration in the name
assert c["condition"] == "frightened" and "DC 14" in c["ends_on"]
assert g.set_condition(CC, "Tamsin", "blinded for 1 round", True)["rounds_left"] == 1
g.set_condition(CC, "Brute", "stunned", True, save_ability="con", save_dc=5)
try:
    g.creature_attack(CC, "Brute", "Vilik")
    raise AssertionError("a stunned creature attacked")
except g.GameError:
    pass
assert not g.saving_throw(CC, "Brute", "dex", 1)["success"]       # stunned: fails without a roll
g.start_combat(CC, ["Vilik", "Brute", "Tamsin"], {"Vilik": 30})
g.set_battle_map(CC, 8, 6, [], {"Vilik": [1, 1], "Brute": [2, 1], "Tamsin": [6, 4]})
t = g.next_turn(CC)                                                # Vilik's turn ends: asked for the save
assert any("ends_condition 'frightened'" in x for x in t["end_of_last_turn"])
assert not g.saving_throw(CC, "Vilik", "wis", 14, player_total=9, ends_condition="frightened")["success"]
r = g.saving_throw(CC, "Vilik", "wis", 14, player_total=15, ends_condition="frightened")
assert r["ended"] == "frightened" and r["target"]["conditions"] == []
order = [o["name"] for o in g._get(CC, "combat", "combat")["order"]]
seen = {}
for _ in range(2):
    seen[t["now_acting"]["name"]] = t
    t = g.next_turn(CC)
assert "loses this turn" in seen["Brute"]["instruction"] and "companion" in seen["Tamsin"]["instruction"]
assert t["now_acting"]["name"] == "Vilik" and t["round"] == 2
b = g.get_entity(CC, "Brute")
assert "stunned" not in b["conditions"]                            # +30 to the save: shaken off
assert b["condition_info"]["poisoned"]["rounds"] == 1              # one of two rounds used
assert "blinded" not in g.get_entity(CC, "Tamsin")["conditions"]   # one round, gone
g.set_condition(CC, "Brute", "prone", True)
g.set_condition(CC, "Vilik", "poisoned", True, rounds=5)
for _ in range(3):
    t = g.next_turn(CC)
notes = " ".join(t["tell_player_before_they_roll"])
assert "Vilik is poisoned" in notes and "Brute" in notes and "cancel" in notes
g.move_token(CC, "Brute", 7, 5)
out = g.player_attack(CC, "Vilik", "Brute", 20, 12, 5)
assert "disadvantage" in out["should_have_rolled_with"]            # prone and far, and poisoned

# companions go down, roll death saves on their own turns, and can be lost or saved
d = g.apply_damage(CC, "Tamsin", 12, "slashing")
assert d["target"]["status"] == "down and dying" and not g.get_entity(CC, "Tamsin").get("dead")
g.set_condition(CC, "Brute", "prone", False)
g.move_token(CC, "Brute", 6, 5)
hit = None
for _ in range(80):                                                # helpless and adjacent: any hit is a critical
    g.heal(CC, "Tamsin", 1); g.apply_damage(CC, "Tamsin", 1)
    out = g.creature_attack(CC, "Brute", "Tamsin")
    if out["hit"]:
        hit = out
        break
assert hit and hit["critical"] and "advantage" in hit["rolled_with"]
assert g.get_entity(CC, "Tamsin")["death"]["failures"] == 2        # a critical on the downed: two failures
g.heal(CC, "Tamsin", 5)
assert g.get_entity(CC, "Tamsin")["conditions"] == [] and g.get_entity(CC, "Tamsin")["death"]["failures"] == 0
g.apply_damage(CC, "Tamsin", 5)
fate = None
for _ in range(40):
    t = g.next_turn(CC)
    if t["now_acting"]["name"] == "Tamsin" and "death_save" in t:
        fate = t
    e = g.get_entity(CC, "Tamsin")
    if e.get("dead") or e.get("stable") or e["hp"] > 0:
        break
e = g.get_entity(CC, "Tamsin")
assert fate and (e.get("dead") or e.get("stable") or e["hp"] == 1)
end = g.end_combat(CC)
assert any("poisoned" in x for x in end.get("conditions_ended", []))   # round-counted conditions end with the fight
g.set_condition(CC, "Vilik", "exhaustion 3", True)
g.rest(CC, "long")
assert g.get_entity(CC, "Vilik")["conditions"] == ["exhaustion 2"]

# lore shelf: books per setting, shared by every campaign in it
g.set_setting_notes(CC, "Ravenloft: the Mists", "gothic horror")
assert g._shelf_for(CC) == "ravenloft" and g._shelf_for("Ravenloft - Barovia") == "ravenloft"
assert "No books" in g.session_start(CC)["lore_shelf"]
notes = """# Barovia
The village of Barovia lies under the castle. Its burgomaster died three days ago and lies unburied.

# The Vistani
The Vistani travel in painted wagons and can leave through the mists at will. Madam Eva reads fortunes
from the Tarokka deck at the Tser Pool encampment.
""" + "\n".join(f"Filler sentence number {i} about nothing in particular." for i in range(200))
r = g.lore_add("Ravenloft", "House Notes", notes)
assert r["shelf"] == "ravenloft" and r["passages"] >= 3
hits = g.lore_search(CC, "Who is Madam Eva and what is the Tarokka deck?")
assert hits["results"][0]["where"] == "The Vistani" and "fortunes" in hits["results"][0]["text"]
assert "do not search the same subject again" in hits["reuse"]                  # a subject is looked up once
assert g.open_sealed(CC, "search: burgomaster")["results"][0]["where"] == "Barovia"
assert g.lore_search(CC, "zeppelin")["results"] == [] 
assert g.session_start(CC)["lore_shelf"]["books"] == ["House Notes"]
assert g.author_brief(CC)["lore_shelf"]["books"] == ["House Notes"]
import pathlib, zipfile
tmp = pathlib.Path(os.environ["DATA_DIR"])
(tmp / "Van_Richtens_Guide.md").write_text("# Darklords\nEach domain is the prison of its darklord, who cannot leave.")
rec = g.lore_add_file("ravenloft", "Van_Richtens_Guide.md", str(tmp / "Van_Richtens_Guide.md"))
assert rec["title"] == "Van Richtens Guide" and rec["contents"] == ["Darklords"]
listing = g.lore_shelf("ravenloft")
assert "contents" not in str(listing["books"]) and "more" in listing            # the list stays short
assert g.lore_shelf("ravenloft", "van richtens")["book"]["contents"] == ["Darklords"]
with zipfile.ZipFile(tmp / "gaz.docx", "w") as z:
    z.writestr("word/document.xml", "<w:document><w:p><w:r><w:t>Krezk has an abbey of Saint Markovia.</w:t></w:r></w:p></w:document>")
g.lore_add_file("ravenloft", "gaz.docx", str(tmp / "gaz.docx"))
assert g.lore_search("ravenloft", "abbey", book="gaz")["results"][0]["book"] == "gaz"
try:
    from pypdf import PdfWriter
    w = PdfWriter(); w.add_blank_page(width=200, height=200)
    with open(tmp / "scan.pdf", "wb") as f:
        w.write(f)
    try:
        g.lore_add_file("ravenloft", "scan.pdf", str(tmp / "scan.pdf"))
        raise AssertionError("a PDF with no text was accepted")
    except g.GameError:
        pass
except ImportError:
    pass
# books are read in a background queue; a scanned page is read by text recognition where the server can
(tmp / "queued.md").write_text("# Harbour\nThe harbour chain is raised at dusk.")
job = g.submit_book("ravenloft", "Queued Notes.md", str(tmp / "queued.md"), token="tkn")
for _ in range(100):
    state = g.book_jobs(token="tkn")[0]
    if state["status"] in ("done", "failed"):
        break
    time.sleep(0.05)
assert state["status"] == "done" and state["result"]["title"] == "Queued Notes" and not (tmp / "queued.md").exists()
assert g.lore_search("ravenloft", "harbour chain")["results"][0]["book"] == "Queued Notes"
bad = g.submit_book("ravenloft", "nope.pdf", str(tmp / "missing.pdf"), token="tkn2")
for _ in range(100):
    state = g.book_jobs(token="tkn2")[0]
    if state["status"] in ("done", "failed"):
        break
    time.sleep(0.05)
assert state["status"] == "failed" and any(j["id"] == bad["id"] for j in g.lore_shelf("ravenloft")["failed_uploads"])
g.lore_remove("Ravenloft", "Queued Notes")
g._jobs.clear()
try:
    from reportlab.pdfgen import canvas as _canvas
    from PIL import Image, ImageDraw, ImageFont
    can_test_scan = g.ocr_available()
except ImportError:
    can_test_scan = False
if can_test_scan:
    img = Image.new("L", (1700, 500), 255)
    font = ImageFont.load_default(size=44)
    ImageDraw.Draw(img).text((60, 60), "The lighthouse keeper of Graben Island\nhas not been seen since the thaw.", font=font, fill=0)
    img.save(tmp / "scan.png")
    c = _canvas.Canvas(str(tmp / "Island Notes.pdf"), pagesize=(612, 180))
    c.drawImage(str(tmp / "scan.png"), 0, 0, width=612, height=180)
    c.save()
    rec = g.lore_add_file("ravenloft", "Island Notes.pdf", str(tmp / "Island Notes.pdf"))
    assert rec["pages_read_by_text_recognition"] == 1 and "scan" in rec["note"]
    assert "lighthouse" in g.lore_search("ravenloft", "Graben Island keeper")["results"][0]["text"].lower()
    g.lore_remove("Ravenloft", "Island Notes")
assert len(g.lore_shelf(CC)["books"]) == 3
g.lore_remove("Ravenloft", "gaz")
assert len(g.lore_shelf(CC)["books"]) == 2 and g.lore_search(CC, "abbey")["results"] == []
link = g.lore_upload_link(CC)
token = link["link"].rsplit("/", 1)[1]
assert link["shelf"] == "ravenloft" and g.upload_ticket(token) == "ravenloft" and g.upload_ticket("nope") is None
assert "~lore" not in g._campaign_names(include_hidden=True)


# character library: one master sheet per character, apart from every campaign
lib = g.character_library()["characters"]
assert [c["name"] for c in lib] == ["Vilik"] and lib[0]["from_campaign"] == C7    # backfilled at campaign creation
master = g.character_library("Vilik")["character"]
assert master["hp"] == 73 and master["level"] == 8 and master["resources"]["Luck Points"]["current"] == 3
g.library_save("Mira", {"max_hp": 31, "ac": 14, "class": "Rogue", "level": 4, "max_slots": {"1": 2},
                        "resources": {"Second Wind": {"max": 1}}})
assert len(g.character_library()["characters"]) == 2
assert any(x["name"] == "Mira" for x in g.campaign_setup_guide()["saved_characters"])
g.create_campaign("lib-test", "aldenshire", character="Mira")
mira = g.get_entity("lib-test", "Mira")
assert mira["kind"] == "pc" and mira["hp"] == 31 and mira["slots"] == {"1": 2} and "library" not in mira
g.apply_damage("lib-test", "Mira", 20)
g.set_condition("lib-test", "Mira", "poisoned", True)
g.upsert_entity("lib-test", "Mira", "pc", {"level": 5, "max_hp": 38})
assert g.character_library("Mira")["character"]["max_hp"] == 31                    # play does not touch the master
g.session_start("lib-test")
end = g.session_end("lib-test", "s", [])
assert "library_save" in end["character_library"] and "level 5" in end["character_library"]
g.session_start("lib-test")
assert "character_library" not in g.session_end("lib-test", "s", [])              # asked once per level
up = g.library_save("Mira", from_campaign="lib-test")
assert "now level 5 with 38" in up["changed"]
m2 = g.character_library("Mira")
assert m2["character"]["hp"] == 38 and m2["character"]["conditions"] == [] and "lib-test" in m2["in_campaigns"]
assert g.library_restore_previous("Mira")["restored"]["level"] == 4
g.library_save("Mira", {"level": 6})                                              # a partial update merges
assert g.character_library("Mira")["character"]["class"] == "Rogue"
g.apply_damage("lib-test", "Mira", 500)
try:
    g.library_save("Mira", from_campaign="lib-test")
    raise AssertionError("a dead character was copied to the library")
except g.GameError:
    pass
g.library_retire("Mira")
assert not any(x["name"] == "Mira" for x in g.campaign_setup_guide()["saved_characters"])
assert "retired" in [c for c in g.character_library()["characters"] if c["name"] == "Mira"][0]
assert "~library" not in g._campaign_names(include_hidden=True)
assert g.open_sealed(CC, 'call: character_library {}')["characters"]
assert "changed" not in g.open_sealed(C7, 'call: library_save {"name": "Vilik", "from_campaign": "this"}')

# journal: what play establishes, who it concerns, what is still owed
CJ = "journal"
g.set_setting_notes(CJ, "Testland", "test")
g.upsert_entity(CJ, "Vilik", "pc", {"max_hp": 60, "ac": 15})
g.session_start(CJ)
r = g.journal_note(CJ, [
    {"text": "The ferryman Odd Harl saw Vilik take the ledger from the customs house.", "about": ["Odd Harl", "customs house"]},
    {"text": "Vilik promised Sister Maren he would bring her brother's ring back from the marsh.", "about": ["Sister Maren"], "kind": "promise"},
    {"text": "Odd Harl is paid by the Salt Guild to report strangers.", "about": ["Odd Harl", "Salt Guild"], "secret": True},
])
assert r["saved"] == [1, 2, 3] and r["still_open"] == 1
assert [e["n"] for e in g.journal_search(CJ, about="Odd Harl")["entries"]] == [3, 1]
pv = g.journal_search(CJ, about="odd harl", player_view=True)
assert [e["n"] for e in pv["entries"]] == [1] and "does not know" in pv["instruction"]
assert g.journal_search(CJ, query="ring marsh")["entries"][0]["n"] == 2
assert g.session_start(CJ)["open_promises_debts_threats"][0]["n"] == 2
g.save_card(CJ, "Odd Harl", {"want": "to be left alone"})
assert len(g.get_card(CJ, "Odd Harl")["remembers_from_play"]) == 2          # people remember
g.journal_note(CJ, {"text": "Vilik returned the ring to Sister Maren.", "about": ["Sister Maren"], "closes": 2})
assert g.session_start(CJ)["open_promises_debts_threats"] == []
assert g.journal_search(CJ, about="Sister Maren")["entries"][1]["outcome"].startswith("Vilik returned")
for bad in ([{"text": ""}], [{"text": "x", "kind": "gossip"}], [{"text": "x", "closes": 99}]):
    try:
        g.journal_note(CJ, bad)
        raise AssertionError("bad journal note accepted")
    except g.GameError:
        pass
assert "journal" not in g.session_end(CJ, "s", [])                          # this session has entries
g.session_start(CJ)
assert "journal_note" in g.session_end(CJ, "s", [])["journal"]              # an empty session is nudged
assert len(g.reviewer_brief(CJ)["journal_this_session"]) == 0 and "journal_open_items" in g.author_brief(CJ)

# factions: a group's standing is where its members start, and moves those with no history of their own
g.save_card(CJ, "Salt Guild", {"kind": "faction", "want": "the river trade, all of it", "attitude": "wary"})
g.save_card(CJ, "Weigher Pell", {"faction": "Salt Guild", "want": "a quiet shift"})
g.save_card(CJ, "Factor Brisa", {"faction": "Salt Guild", "want": "Pell's job", "attitude": "warm"})
assert g.get_card(CJ, "Weigher Pell")["attitude"] == "wary"
assert g.get_card(CJ, "Weigher Pell")["faction_standing"]["faction"] == "Salt Guild"
g.adjust_attitude(CJ, "Factor Brisa", 1, "Vilik tipped her off about the audit.")
moved = g.adjust_attitude(CJ, "Salt Guild", -2, "Vilik burned the tally house.")
assert moved["attitude"] == "hostile" and moved["members_who_followed"] == ["Weigher Pell"]
assert g.get_card(CJ, "Weigher Pell")["attitude"] == "hostile" and g.get_card(CJ, "Factor Brisa")["attitude"] == "friendly"
start = g.session_start(CJ)
assert [f["name"] for f in start["factions"]] == ["Salt Guild"] and "Salt Guild" not in [c["name"] for c in start["cast"]]
assert len(g.get_card(CJ, "Salt Guild")["members"]) == 2

# the Author's and Reviewer's briefs stay small however much is written on a card: a line or two each,
# with groups and their members marked, and nothing lost from the card itself
g.save_card(CJ, "Weigher Pell", {"role": "Night weigher at the salt stairs. " + "Counts every sack twice. " * 40,
                                  "notes": "n" * 3000, "voice": "v" * 500, "secret": "He shorts the scale"})
for brief in (g.author_brief(CJ), g.reviewer_brief(CJ)):
    cast = {c["name"]: c for c in brief["cast"]}
    pell = cast["Weigher Pell"]
    assert cast["Salt Guild"]["kind"] == "faction" and pell["faction"] == "Salt Guild"
    assert pell["attitude"] == "hostile" and pell["want"] == "a quiet shift"
    assert pell["who"].startswith("Night weigher") and pell["who"].endswith("...") and len(pell["who"]) <= 143
    assert not {"secret", "voice", "notes", "history"} & set(pell)
    assert cast["Odd Harl"] == {"name": "Odd Harl", "attitude": "neutral", "want": "to be left alone"}
    assert len(str(brief["cast"])) < 1000 and "get_card" in brief["cast_note"]
full = g.get_card(CJ, "Weigher Pell")
assert full["secret"] == "He shorts the scale" and len(full["notes"]) == 3000 and len(full["voice"]) == 500

# a brief too long for a chat to take whole comes in numbered parts instead: every part inside the limit,
# nothing lost, nothing said twice but the secrecy rule, and a list too long for one part runs on into the next
CP = "parts"
g.set_setting_notes(CP, "Testland", "test")
g.upsert_entity(CP, "Vilik", "pc", {"max_hp": 60, "ac": 15})
for i in range(150):
    g.save_card(CP, f"Townsman {i:03d}", {"role": "Keeps the toll gate on the east road and knows every cart. " * 3,
                                           "want": "to be paid what the guild owes for three winters of night watches"})
for brief, tool in ((g.author_brief, "author_brief"), (g.reviewer_brief, "reviewer_brief")):
    g.BRIEF_PART_CHARS, limit = 10 ** 9, g.BRIEF_PART_CHARS
    whole = brief(CP)                                                       # the brief as it would be unsplit
    g.BRIEF_PART_CHARS = limit
    assert "parts" not in whole and g._sent_size(whole) > limit
    parts = [brief(CP)]
    parts += [brief(CP, i) for i in range(2, len(parts[0]["contents"]) + 1)]
    assert len(parts) >= 2 and "procedure" in parts[0] and "if_a_tool_is_missing" in parts[0]
    back = {}
    for i, p in enumerate(parts, 1):
        assert g._sent_size(p) <= limit
        assert list(p)[:2] == ["parts", "contents"] and list(p)[-2:] == ["secrecy", "next"]
        assert p["parts"].startswith(f"This is part {i} of {len(parts)}.") and len(p["contents"]) == len(parts)
        if i < len(parts):
            assert f"part={i + 1}" in p["next"] and f'call: {tool} {{"part": {i + 1}}}' in p["next"]
        else:
            assert "last part" in p["next"]
        for k in list(p)[2:-1]:
            assert k not in back or k == "secrecy" or isinstance(p[k], list)   # only a list runs on
            back[k] = back[k] + p[k] if k in back and k != "secrecy" else p[k]
    assert back == whole
    assert sum("cast" in p for p in parts) >= 2 and any("cast (continued)" in line for line in parts[0]["contents"])
    for bad in (0, len(parts) + 1, "two"):
        try:
            brief(CP, bad)
            raise AssertionError("a part that does not exist was handed over")
        except g.GameError:
            pass
# a chat whose tool list has no part number yet reaches the later parts through open_sealed
assert g.open_sealed(CP, 'call: author_brief {"part": 2}') == g.author_brief(CP, 2)
assert g.open_sealed(CP, 'call: reviewer_brief {"part": 2}')["parts"].startswith("This is part 2 of")
# a brief short enough to arrive whole is not numbered, and has no second part
assert not {"parts", "contents", "next"} & set(g.author_brief(C4)) and list(g.author_brief(C4))[-1] == "secrecy"
try:
    g.author_brief(C4, 2)
    raise AssertionError("a short brief has no second part")
except g.GameError:
    pass

# companions are played as friends at the table: things to be up to, running jokes, and cards with somebody
# on them. A card from before those fields existed says what it lacks; other people's cards do not.
CF = "friends"
g.set_setting_notes(CF, "Testland", "bleak")
g.upsert_entity(CF, "Vilik", "pc", {"max_hp": 60, "ac": 15})
g.upsert_entity(CF, "Tamsin", "ally", {"max_hp": 20, "ac": 13, "attacks": [{"name": "Ladle", "to_hit": 3, "damage": "1d4"}]})
g.upsert_entity(CF, "Old Bo", "ally", {"max_hp": 20, "ac": 13, "attacks": [{"name": "Oar", "to_hit": 3, "damage": "1d6"}]})
g.upsert_entity(CF, "Dog", "ally", {"max_hp": 5, "ac": 12})                    # an ally with no card is not a companion
g.upsert_entity(CF, "Brute", "creature", {"max_hp": 9999, "ac": 12, "attacks": [{"name": "Club", "to_hit": 3, "damage": "1d6"}]})
g.save_card(CF, "Tamsin", {"want": "a quiet life", "signature_line": "Well, now."})
g.save_card(CF, "Old Bo", {"want": "his boat", **{k: "x" for k in g.COMPANION_FIELDS}})
g.save_card(CF, "Reeve", {"want": "order"})
thin, full, other = (g.get_card(CF, n) for n in ("Tamsin", "Old Bo", "Reeve"))
assert set(thin["unfinished"]["missing"]) == set(g.COMPANION_FIELDS) and "again" in thin["signature_line_note"]
assert "unfinished" not in full and "signature_line_note" not in full and "friend at the table" in full["instruction"]
assert "unfinished" not in other and "friend at the table" not in other["instruction"]
g.save_card(CF, "Tamsin", {k: "x" for k in g.COMPANION_FIELDS if k != "ties"})
assert list(g.get_card(CF, "Tamsin")["unfinished"]["missing"]) == ["ties"]      # only what is still lacking
g.journal_note(CF, [{"text": "Old Bo calls the hired mule Your Grace.", "about": ["Old Bo"], "kind": "bit"},
                    {"text": "The ford is guarded.", "about": ["ford"]}])
s = g.session_start(CF)
assert sorted(c["name"] for c in s["companions"]) == ["Old Bo", "Tamsin"]
up_to = [x for c in s["companions"] for x in c["up_to"]]
assert len(up_to) == 4 == len(set(up_to)) and set(up_to) <= set(g.SURPRISES["companion"])
assert s["bits"] == ["Old Bo calls the hired mule Your Grace."]
assert len(g.PLAYBOOK) < 24000      # session_start carries it whole, beside the campaign, in one 50,000-character reply
assert s["open_promises_debts_threats"] == []                                    # a joke is not a debt
assert "## Companions" in s["playbook"] and "Making companions" in g.author_brief(CF)["procedure"]
g.start_combat(CF, ["Vilik", "Tamsin", "Old Bo", "Brute"], {"Vilik": 14})
t = None
for _ in range(4):
    t = g.next_turn(CF)
    if t["now_acting"]["name"] == "Tamsin":
        assert t["if_their_card_suggests_nothing"] in g.FIGHT_BUSINESS and "Two lines" in t["instruction"]
    elif t["now_acting"]["name"] == "Brute":
        assert "if_their_card_suggests_nothing" not in t
marked = {}
for _ in range(400):
    out = g.creature_attack(CF, "Tamsin", "Brute")
    nat = int(re.match(r"\d+", out["roll"].replace("d20 ", "")).group())
    assert ("worth_remembering" in out) == (nat in (1, 20))
    marked[nat] = marked.get(nat, 0) + 1
assert marked.get(1) and marked.get(20)
assert not any("worth_remembering" in g.creature_attack(CF, "Brute", "Tamsin") for _ in range(1)
               if g.heal(CF, "Tamsin", 100)["target"]["hp"] > 0)
g.end_combat(CF)

# what the player says about one game reaches the next one, and the Author who writes it
g.add_feedback(CF, "The companions are flat.")
g.set_setting_notes("friends-2", "Testland", "bleak")
assert g.author_brief("friends-2")["player_feedback"][-1] == {"said_about": CF, "text": "The companions are flat."}
g.add_feedback("friends-2", "Better.")
fb = g.session_start("friends-2")["player_feedback"]
assert fb[-1]["said_about"] == "this campaign" and fb[-1]["text"] == "Better." and fb[-2]["said_about"] == CF
assert g.reviewer_brief(CF)["player_feedback"][-1]["text"] == "The companions are flat."    # its own come last
g.archive_campaign(CF)
assert any(f["said_about"] == CF for f in g.author_brief("friends-2")["player_feedback"])    # even once archived

# surprise tables: no repeats until a table is used up; names come from the campaign's own list
seen = set()
for _ in range(10):
    got = g.surprise(CJ, "complication", 3)["results"]
    assert len(got) == 3 and not (set(got) & seen)
    seen |= set(got)
assert len(seen) == 30 and len(g.surprise(CJ, "complication", 2)["results"]) == 2    # table resets when empty
assert " | " in g.surprise(CJ, "person")["results"][0]
g.seal(CJ, "names", "Marsh folk:\n- Marsh: Ysolt Renn\n- Marsh: Dab Corrow\nGuild:\n- Guild: Tessaly Orn")
assert g.surprise(CJ, "companion")["how_to_use"].startswith("A companion is already")
assert g.surprise(CJ, "name", about="guild")["names"] == ["Tessaly Orn"]
two = g.surprise(CJ, "name", 2)
assert sorted(two["names"]) == ["Dab Corrow", "Ysolt Renn"] and "note" not in two
assert "note" in g.surprise(CJ, "name")                                     # list used up: generated, and says so
for _ in range(40):
    r = g.surprise(CJ, "reaction", about="Weigher Pell")                     # hostile: -3 on 2d6
    assert not r["result"].startswith("generous")
try:
    g.surprise(CJ, "banana")
    raise AssertionError("unknown surprise kind accepted")
except g.GameError:
    pass

# areas and cover on the grid
g.upsert_entity(CJ, "Raider", "creature", {"max_hp": 500, "ac": 13, "attacks": [{"name": "Bow", "to_hit": 5, "damage": "1", "type": "piercing"}]})
g.upsert_entity(CJ, "Hound", "creature", {"max_hp": 20, "ac": 12, "attacks": [{"name": "Bite", "to_hit": 4, "damage": "1", "type": "piercing"}]})
g.start_combat(CJ, ["Vilik", "Raider", "Hound"], {"Vilik": 30})
g.set_battle_map(CJ, 12, 8, [{"kind": "cover", "label": "crates", "x": 5, "y": 2, "w": 1, "h": 2},
                              {"kind": "wall", "label": "wall", "x": 5, "y": 6, "w": 1, "h": 2},
                              {"kind": "hazard", "label": "fire", "x": 9, "y": 1}],
                 {"Vilik": [1, 2], "Raider": [9, 2], "Hound": [9, 4]})
toks = {t["name"]: t for t in g.battle_map(CJ)["map"]["tokens"]}
assert toks["Raider"]["feet_from_you"] == 40 and "half cover" in toks["Raider"]["cover_from_you"]
assert "half cover" in toks["Hound"]["cover_from_you"]                    # the crates are two squares tall
assert not g.player_attack(CJ, "Vilik", "Raider", 14, 9, 5)["hit"]          # AC 13, +2 for the crates
assert g.player_attack(CJ, "Vilik", "Raider", 15, 9, 5)["hit"]
assert "half cover" in g.creature_attack(CJ, "Raider", "Vilik")["cover"]
g.move_token(CJ, "Vilik", 4, 2)                                             # hugging the crates: they shelter Vilik, not the raider
assert "cover" not in g.player_attack(CJ, "Vilik", "Raider", 13, 9, 1)
assert "half cover" in g.creature_attack(CJ, "Raider", "Vilik")["cover"]
g.move_token(CJ, "Vilik", 1, 7); g.move_token(CJ, "Raider", 9, 7)
assert "+5 AC" in g.player_attack(CJ, "Vilik", "Raider", 14, 9, 1)["cover"]
g.move_token(CJ, "Vilik", 1, 2); g.move_token(CJ, "Raider", 9, 2)
blast = g.area(CJ, "sphere", 10, "J3")                                      # 10 ft radius on the raider
assert {x["name"] for x in blast["inside"]} == {"Raider", "Hound"} and blast["hazards_inside"] == ["J2"]
assert [x["name"] for x in g.area(CJ, "sphere", 5, "Raider")["inside"]] == ["Raider"]
cone = g.area(CJ, "cone", 60, "Vilik", "Raider")
assert {x["name"] for x in cone["inside"]} == {"Raider", "Hound"} and "Vilik" not in str(cone["inside"])
assert [x["name"] for x in g.area(CJ, "line", 60, "Vilik", "J3")["inside"]] == ["Raider"]
assert [x["name"] for x in g.area(CJ, "line", 30, "Vilik", "Raider")["inside"]] == []      # falls short
assert sorted(x["name"] for x in g.area(CJ, "cube", 15, "J4")["inside"]) == ["Hound", "Raider"]
for bad in (("sphere", 10, "Z99", ""), ("cone", 30, "Vilik", ""), ("blob", 10, "A1", "")):
    try:
        g.area(CJ, *bad)
        raise AssertionError("bad area accepted")
    except g.GameError:
        pass
g.end_combat(CJ)

# travel map: routes cost time, time moves clocks, the road can interrupt
g.set_travel_map(CJ, places=[{"name": "Shirerun", "note": "home"}, {"name": "Gatehouse"}, {"name": "Ixmar"},
                             {"name": "The Sump", "known": False}],
                 routes=[{"from": "Shirerun", "to": "Gatehouse", "hours": 2},
                         {"from": "Gatehouse", "to": "Ixmar", "hours": 0.5, "kind": "gate"},
                         {"from": "Shirerun", "to": "Ixmar", "hours": 40, "kind": "sea"},
                         {"from": "Ixmar", "to": "The Sump", "hours": 3, "danger": 3, "known": False}],
                 here="Shirerun")
g.set_clock(CJ, "Tide", 4, ["a", "b", "c", "d"], hours_per_segment=1)
w = g.session_start(CJ)["where"]
assert w["here"] == "Shirerun" and [r["to"] for r in w["known_routes"]] == ["Gatehouse", "Ixmar"]
before = g._meta(CJ)["world_hours"]
trip = g.travel(CJ, "Ixmar")
assert [x["to"] for x in trip["legs"]] == ["Gatehouse", "Ixmar"] and trip["hours"] == 2.5 and trip["arrived"]
assert abs(g._meta(CJ)["world_hours"] - before - 2.5) < 0.001 and len(trip["consequences"]) == 2   # the clock moved twice
assert "The Sump" not in [r["to"] for r in trip["onward"]]
try:
    g.travel(CJ, "The Sump")
    raise AssertionError("travelled by a route the character does not know")
except g.GameError:
    pass
g.set_travel_map(CJ, places=[{"name": "The Sump", "known": True}],
                 routes=[{"from": "Ixmar", "to": "The Sump", "hours": 3, "danger": 3, "known": True}])
events = 0
for _ in range(30):                                                         # danger 3: the road interrupts about half the time
    trip = g.travel(CJ, "The Sump")
    assert trip["arrived"]
    events += "event" in trip
    assert g.travel(CJ, "Ixmar")["now_at"] == "Ixmar"
assert 4 < events < 27, events

# rules shelf and monster import
assert g.rules_ready()
hit = g.rules_lookup("fireball")["results"][0]
assert hit["where"] == "Fireball" and "8d6" in hit["text"] and hit["book"] == "SRD Spells"
assert any("Grappl" in r["where"] for r in g.rules_lookup("how does grappling work", book="glossary")["results"])
assert g.rules_lookup("zzyzx")["results"] == [] and g.rules_ready()         # second call is a no-op
low = g.monsters(type="undead", cr_max=1)
assert low["matching"] >= 3 and all(m["cr"] <= 1 for m in low["monsters"]) and "Ghoul" in [m["name"] for m in low["monsters"]]
imp = g.monster_import(CJ, "ghoul", names=["Ghoul A", "Ghoul B"])
assert imp["as"] == ["Ghoul A", "Ghoul B"] and imp["hp"] == 22 and imp["attacks_per_round"] == 2
gh = g.get_entity(CJ, "Ghoul A")
assert gh["kind"] == "creature" and gh["ac"] == 12 and gh["immune"] == ["poison"] and gh["saves"]["dex"] == 2
bite = next(a for a in gh["attacks"] if a["name"] == "Bite")
assert bite["to_hit"] == 4 and bite["damage"] == "1d6+2+1d6" and bite["type"] == "piercing"
claw = next(a for a in gh["attacks"] if a["name"] == "Claw")
assert "Paralyzed" in claw["rider"] and "DC 10" in claw["rider"]
drag = g.monster_import(CJ, "Adult Red Dragon")
assert "Fire Breath" in drag["other_actions"] and g.get_entity(CJ, "Adult Red Dragon")["saves"]["dex"] == 6
assert g.encounter_check(CJ, ["Ghoul A", "Ghoul B"])["rating"] in ("light", "fair", "dangerous", "deadly")
try:
    g.monster_import(CJ, "dragon")
    raise AssertionError("an ambiguous monster name was accepted")
except g.GameError as ex:
    assert "Close:" in str(ex)
assert "rules" not in [c for c in g._campaign_names(include_hidden=True)]
for mm in g._all_monsters():                                                # every monster converts cleanly
    sh = g._monster_sheet(mm)
    assert sh["max_hp"] > 0 and sh["ac"] > 0
    for a in sh["attacks"]:
        g.roll_expr(a["damage"])

# newer tools are reachable through open_sealed for chats with an out-of-date tool list
assert g.open_sealed(CC, 'call: lore_search {"query": "darklord prison"}')["results"]
assert g.open_sealed(CC, "upload link")["shelf"] == "ravenloft"
assert g.open_sealed(CC, 'call: set_condition {"target": "Vilik", "condition": "prone", "active": true, "rounds": 1}')["rounds_left"] == 1
assert "rating" in g.open_sealed(CC, 'call: encounter_check {"enemies": ["Brute"]}')
for bad in ("call: restore_campaign {}", "call: encounter_check {oops}", 'call: encounter_check {"nope": 1}'):
    try:
        g.open_sealed(CC, bad)
        raise AssertionError("bad call accepted: " + bad)
    except g.GameError:
        pass
assert "open_sealed" in g.session_start(CC)["if_a_tool_is_missing"]

# the engine's own map card: map_view hands the page the drawing of the fight that is on, and tells the
# Narrator not to draw it again. It only reads: with no fight on it says so and creates nothing
view = g.map_view(CC)
assert view["svg"] == g.battle_map(CC)["map"]["svg"] and view["title"] == "Battle map" and view["text_grid"]
assert "Do not draw it again" in view["how_to_show"]
known = g._campaign_names(True)
try:
    g.map_view("no-such-campaign")
    raise AssertionError("a map was shown where no fight is on")
except g.GameError:
    pass
assert g._campaign_names(True) == known and "no-such-campaign" not in known

# a painted map: the engine asks the painter once, keeps the picture and draws the grid over it. The painter
# is stood in for here; nothing below reaches the network
PM = "painted"
g.upsert_entity(PM, "Mara Ellery", "pc", {"max_hp": 45, "ac": 18})
room = [{"kind": "cover", "name": "Crates", "x": 6, "y": 4, "w": 2, "h": 2}, {"kind": "exit", "name": "Steps", "x": 13, "y": 8}]
os.environ.pop("GEMINI_API_KEY", None)
assert "paint" not in g.set_battle_map(PM, 14, 9, room, {"Mara Ellery": [2, 5]})      # no key, no offer
try:
    g.map_art(PM, "a wet stone quay at night")
    raise AssertionError("a map was painted with no key set")
except g.GameError as e:
    assert "GEMINI_API_KEY" in str(e) and "no variable with GEMINI" in str(e)
os.environ[" gemini_api_key "] = "  spaced-key  "                    # a name typed carelessly still counts,
assert g._gemini_key() == "spaced-key"                               # and a wrong name is reported by name only
os.environ.pop(" gemini_api_key ")
os.environ["GEMINI_KEY"] = "wrong-name-value"
try:
    g.map_art(PM, "a wet stone quay at night")
    raise AssertionError("a map was painted with no key set")
except g.GameError as e:
    assert "GEMINI_KEY" in str(e) and "wrong-name-value" not in str(e)
os.environ.pop("GEMINI_KEY")
os.environ["GEMINI_API_KEY"], os.environ["PUBLIC_URL"] = "test-key-not-real", "https://engine.test/"
asked = []
real_painter = g._gemini_image
g._gemini_image = lambda prompt, aspect, plan=b"", model="": (asked.append((prompt, aspect, plan, model))
                                                              or (b"\x89PNG fake", "image/png", model or "test-model"))
assert "map_art" in g.set_battle_map(PM, 14, 9, room, {"Mara Ellery": [2, 5]})["paint"]
assert "<image" not in g.battle_map(PM)["map"]["svg"]
done = g.map_art(PM, "a wet stone quay at night", style="labels")
prompt, aspect, plan, _ = asked[-1]
# the older plan, still to be asked for: 14 by 9 squares, a coloured block for each feature
assert plan[:8] == b"\x89PNG\r\n\x1a\n" and plan[12:16] == b"IHDR"
assert int.from_bytes(plan[16:20], "big") * 9 == int.from_bytes(plan[20:24], "big") * 14
assert "the red block is Crates" in prompt and "the blue block is Steps" in prompt and "walls" in prompt
assert done["painted"] and done["model"] == "test-model" and aspect == "3:2"
assert prompt.startswith("Restyle the attached picture") and "do not move, resize" in prompt
assert "colours are only labels" in prompt                             # the plan's colours stay out of the painting
# Pro paints unless told otherwise; "fast" or a model's own name goes first, with the others behind it
assert g._painter_models()[0] == "gemini-3-pro-image" and g._painter_models("fast")[0] == "gemini-3.1-flash-image"
assert g._painter_models("some-model")[0] == "some-model" and "gemini-3-pro-image" in g._painter_models("fast")
assert len(set(g._painter_models("fast"))) == len(g._painter_models("fast")) == 5
assert "wet stone quay" in prompt and "No people" in prompt and "test-key" not in prompt
# a map with no features has no plan to restyle: the place is described in words instead
bare = g._art_prompt(PM, {"width": 6, "height": 4, "features": []}, "a bare cellar")
assert "Restyle" not in bare and "30 feet wide" in bare and "a bare cellar" in bare and "No people" in bare
art = g._get(PM, "map", "map")["art"]["file"]
assert re.fullmatch(r"[0-9a-f]{32}\.png", art) and open(os.path.join(g.ART_DIR, art), "rb").read() == b"\x89PNG fake"
svg = g.map_view(PM)["svg"]
xml.dom.minidom.parseString(svg)
assert f'<image href="https://engine.test/art/{art}"' in svg and 'fill="none"' in svg and 'fill="#FFFFFF"' in svg
assert svg.index("<image") < svg.index("Crates")                       # the painting lies under everything
# the same room laid out again keeps its painting; a different room does not; and it can be taken away
assert "paint" not in g.set_battle_map(PM, 14, 9, room, {"Mara Ellery": [3, 5]})
assert "<image" in g.battle_map(PM)["map"]["svg"]
g.map_art(PM, remove=True)
assert "<image" not in g.battle_map(PM)["map"]["svg"]
assert g.map_art(PM, "the quay again", model="pro")["model"] == "pro" and asked[-1][3] == "pro"
assert "paint" in g.set_battle_map(PM, 10, 9, room[:1], {"Mara Ellery": [3, 5]}) and "<image" not in g.battle_map(PM)["map"]["svg"]
# a day's paintings are limited, and a map that is not set cannot be painted
os.environ["GEMINI_DAILY_IMAGES"] = "2"
try:
    g.map_art(PM, "a third in one day")
    raise AssertionError("the daily limit on paintings was not kept")
except g.GameError as e:
    assert "limit" in str(e)
os.environ.pop("GEMINI_DAILY_IMAGES")
try:
    g.map_art("no-such-campaign", "anywhere")
    raise AssertionError("a map that is not set was painted")
except g.GameError:
    pass
assert g.open_sealed(PM, 'call: map_art {"remove": true}')["painted"] is False       # reachable by old tool lists
g._gemini_image = real_painter
os.environ.pop("GEMINI_API_KEY"), os.environ.pop("PUBLIC_URL")

# names on tokens: a group that differs only by its letter keeps a word with the letter, and a thing with
# "The" in front is not called "The"
def labels(*names):
    tokens = [{"name": n} for n in names]
    g._map_labels(tokens)
    return [" ".join(t["label"]) for t in tokens]


assert labels("Crypt Ghoul A", "Crypt Ghoul B") == ["Ghoul A", "Ghoul B"]
assert labels("Bog Skirmisher A", "Bog Archer A") == ["Skirmisher A", "Archer A"]            # as before
assert labels("The Bone Warden") == ["Bone Warden"] and labels("The Pale Visitor") == ["Pale Visitor"]
long_one = labels("The Clockwork Executioner")[0]
assert not long_one.startswith("The") and long_one.replace("- ", "") == "Executioner"
assert labels("Mara Ellery", "Brannoch") == ["Mara", "Bran- noch"]                           # people, as before
assert labels("The Bone Warden", "The Bone Archer") == ["Warden", "Archer"]
# sharing only "The" does not make two things one kind: each keeps the name it would have alone
assert labels("The Bone Warden", "The Grave Colossus", "The Barrow Wyrm") == ["Bone Warden", "Grave Colossus", "Barrow Wyrm"]
assert labels("The Bone Warden", "Bone Golem", "A Pale Visitor") == ["Warden", "Golem", "Pale Visitor"]

# painted tokens: one small portrait per kind of combatant, shared by its fellows and drawn in the token
TA = "token-art"
for nm, kd in (("Mara Ellery", "pc"), ("Crypt Ghoul A", "creature"), ("Crypt Ghoul B", "creature")):
    g.upsert_entity(TA, nm, kd, {"max_hp": 20, "ac": 12})
g.upsert_entity(TA, "The Bone Warden", "creature", {"max_hp": 60, "ac": 15, "size": "large"})
g.set_battle_map(TA, 8, 6, [], {"Mara Ellery": [1, 1], "Crypt Ghoul A": [4, 2], "Crypt Ghoul B": [5, 2],
                                "The Bone Warden": [6, 4]})
os.environ["GEMINI_API_KEY"], os.environ["PUBLIC_URL"] = "test-key-not-real", "https://engine.test"
asked, real_painter = [], g._gemini_image
big = g._plan_png({"width": 10, "height": 6, "features": [{"x": 0, "y": 0, "w": 3, "h": 2}]})   # a real picture
g._gemini_image = lambda prompt, aspect, plan=b"", model="": (asked.append((prompt, aspect, model)) or (big, "image/png", "m"))
done = g.token_art(TA, "Crypt Ghoul A", "a gaunt grey ghoul with long teeth")
assert done["painted"] and done["tokens"] == ["Crypt Ghoul A", "Crypt Ghoul B"] and asked[-1][1:] == ("1:1", "fast")
assert "gaunt grey ghoul" in asked[-1][0] and "head and shoulders" in asked[-1][0]
a, b = (g.get_entity(TA, n)["token_art"]["file"] for n in ("Crypt Ghoul A", "Crypt Ghoul B"))
assert a == b and a.endswith(".jpg") and len(open(os.path.join(g.ART_DIR, a), "rb").read()) < len(big) * 4
svg = g.battle_map(TA)["map"]["svg"]
xml.dom.minidom.parseString(svg)
assert svg.count(f'<image href="https://engine.test/art/{a}"') == 2 and svg.count("<clipPath") == 2
assert ">Ghoul A</text>" in svg and ">Mara</text>" in svg and "token_art" not in g.get_entity(TA, "Mara Ellery")
assert g.token_art(TA, "Crypt Ghoul B", remove=True)["tokens"] == ["Crypt Ghoul A", "Crypt Ghoul B"]
assert "<image" not in g.battle_map(TA)["map"]["svg"]
assert g._thumbnail(b"not a picture") == (b"not a picture", "png")
# a portrait's border is a pixel wider on anything large or larger
for nm, look in (("Mara Ellery", "a woman in a travelling coat"), ("Crypt Ghoul A", "a gaunt grey ghoul"),
                 ("The Bone Warden", "a towering skeleton in corroded plate")):
    g.token_art(TA, nm, look)
edges = {n: int(w) for w, n in re.findall(r'class="token"[^>]*stroke-width="(\d+)"[^>]*/><rect[^>]*/><text[^>]*>([^<]*)</text>',
                                          g.battle_map(TA)["map"]["svg"])}
assert edges == {"Mara": 3, "Ghoul A": 2, "Ghoul B": 2, "Bone Warden": 3}, edges
g.upsert_entity(TA, "Mara Ellery", "pc", {"size": "huge"})
assert 'stroke-width="4"' in g.battle_map(TA)["map"]["svg"]          # and on the player's own token, were it that big
g._gemini_image = real_painter
os.environ.pop("GEMINI_API_KEY"), os.environ.pop("PUBLIC_URL")

# big creatures fill their whole space on the map: Large 2 by 2 squares, Huge 3 by 3, Gargantuan 4 by 4
BG = "big"
assert [g._size_span(x) for x in ({"size": "Huge"}, {"size": "medium or small"}, {}, None,
                                  {"size": "Gargantuan dragon"})] == [3, 1, 1, 1, 4]
g.upsert_entity(BG, "Mara Ellery", "pc", {"max_hp": 30, "ac": 14})
g.upsert_entity(BG, "Old Lamplighter", "ally", {"max_hp": 12, "ac": 11})
for nm, sheet in (("Marsh Ogre", {"max_hp": 59, "ac": 11, "size": "Large"}), ("Hill Titan", {"max_hp": 100, "ac": 13, "size": "huge"}),
                  ("Elder Wyrm", {"max_hp": 300, "ac": 19, "size": "gargantuan"}), ("Bandit", {"max_hp": 11, "ac": 12})):
    g.upsert_entity(BG, nm, "creature", {**sheet, "attacks": [{"name": "Strike", "to_hit": 5, "damage": "1d8+2"}]})
g.start_combat(BG, ["Mara Ellery", "Old Lamplighter", "Marsh Ogre", "Hill Titan", "Elder Wyrm", "Bandit"], {"Mara Ellery": 30})
lay = g.set_battle_map(BG, 14, 12, [], {"Mara Ellery": [1, 4], "Marsh Ogre": [3, 3], "Bandit": [7, 4], "Hill Titan": [9, 0],
                                        "Elder Wyrm": [12, 10], "Old Lamplighter": [0, 11]})["map"]
tk = {t["name"]: t for t in lay["tokens"]}
assert (tk["Marsh Ogre"]["square"], tk["Marsh Ogre"]["fills"], tk["Hill Titan"]["fills"]) == ("D4", "D4-E5", "J1-L3")
assert (tk["Elder Wyrm"]["square"], tk["Elder Wyrm"]["fills"]) == ("K9", "K9-N12")       # put on M11: moved in to stay on the map
assert "fills" not in tk["Bandit"] and "span" not in tk["Mara Ellery"]
rows = [r.split()[1:] for r in lay["text_grid"].splitlines()[1:]]
assert [sum(r.count(c) for r in rows) for c in ("M2", "H", "E")] == [4, 9, 16]           # every square, on the text grid too
xml.dom.minidom.parseString(lay["svg"])
assert all(f'width="{s}" height="{s}" rx=' in lay["svg"] for s in (38, 80, 122, 164))      # tokens 1, 2, 3 and 4 squares wide
mara, ogre, titan, bandit = (g.get_entity(BG, n) for n in ("Mara Ellery", "Marsh Ogre", "Hill Titan", "Bandit"))
# distance is to the nearest square a creature fills, and it stands in a line with every square it fills
assert (tk["Marsh Ogre"]["feet_from_you"], tk["Hill Titan"]["feet_from_you"], tk["Elder Wyrm"]["feet_from_you"]) == (10, 40, 45)
assert "someone is in the line" in tk["Bandit"]["cover_from_you"] and g._cover(BG, mara, ogre) == (0, "")
assert not g.player_attack(BG, "Mara Ellery", "Bandit", 13, 9, 1)["hit"]                  # AC 12, +2 behind the ogre's far row
assert [x["name"] for x in g.area(BG, "sphere", 5, "E5")["inside"]] == ["Marsh Ogre"]     # caught by its far corner alone
g.move_token(BG, "Mara Ellery", 5, 5)                                                     # corner to corner with the ogre
assert g._adjacent(BG, mara, ogre) is True
assert {t["name"]: t for t in g.battle_map(BG)["map"]["tokens"]}["Marsh Ogre"]["feet_from_you"] == 5
g.move_token(BG, "Mara Ellery", 5, 4)
aura = g.area(BG, "emanation", 5, "Marsh Ogre")                                           # out from the edge of its space
assert aura["squares"] == 12 and {x["name"] for x in aura["inside"]} == {"Marsh Ogre", "Mara Ellery"}
blast = g.area(BG, "sphere", 5, "Marsh Ogre")                                             # centred on the middle of it
assert blast["squares"] == 4 and [x["name"] for x in blast["inside"]] == ["Marsh Ogre"]
assert g.area(BG, "sphere", 10, "Marsh Ogre")["squares"] == 12
cone = g.area(BG, "cone", 60, "Elder Wyrm", "Mara Ellery")                                # from the square of it nearest her
assert cone["origin"] == "K9" and {x["name"] for x in cone["inside"]} == {"Mara Ellery", "Marsh Ogre", "Bandit"}
assert [x["name"] for x in g.area(BG, "line", 60, "Mara Ellery", "Hill Titan")["inside"]] == ["Hill Titan"]
try:
    g.area(BG, "cone", 30, "Elder Wyrm", "L10")                                           # a square inside its own space
    raise AssertionError("a cone aimed at its own space")
except g.GameError:
    pass
mv = g.move_token(BG, "Elder Wyrm", 13, 11)                                               # the corner square: it cannot go there
assert (mv["to"], mv["square"], mv["fills"]) == ([10, 8], "K9", "K9-N12") and "top-left square is K9, not N12" in mv["note"]
mv = g.move_token(BG, "Marsh Ogre", 3, 3)
assert mv["fills"] == "D4-E5" and "note" not in mv and "fills" not in g.move_token(BG, "Bandit", 7, 4)
g.move_token(BG, "Old Lamplighter", 4, 4)                                                 # standing on one of the ogre's squares
on = g.battle_map(BG)["map"]
assert on["svg"].index(">Elder<") < on["svg"].index(">Hill<") < on["svg"].index(">Marsh<") < on["svg"].index(">Old<")
assert on["text_grid"].splitlines()[5].split()[1:6] == [".", ".", ".", "M2", "O"]         # drawn over it, not under it
g.move_token(BG, "Mara Ellery", 1, 10); g.move_token(BG, "Old Lamplighter", 3, 3); g.move_token(BG, "Bandit", 7, 3)
assert g._cover(BG, g.get_entity(BG, "Old Lamplighter"), bandit) == (0, "")              # his own mount is not in his way
mm = g._get(BG, "map", "map")
mm["positions"][titan["id"]] = [13, 11]                                                   # as an older version could store it
g._put(BG, "map", "map", mm)
assert {t["name"]: t for t in g.battle_map(BG)["map"]["tokens"]}["Hill Titan"]["fills"] == "L10-N12"
# a creature of several squares attacks, and is attacked, along the clearest line to any of them
crates = lambda *sq: [{"kind": "cover", "name": "crates", "x": x, "y": y, "w": 1, "h": h} for x, y, h in sq]  # noqa: E731
duel = {"Mara Ellery": [1, 1], "Hill Titan": [6, 0]}
g.set_battle_map(BG, 12, 8, crates((4, 0, 1)), duel)                                      # in the way of its top row only
assert g._cover(BG, mara, titan) == (0, "") and g._cover(BG, titan, mara) == (0, "")
g.set_battle_map(BG, 12, 8, crates((4, 0, 8)), duel)                                      # in the way of every line
assert g._cover(BG, mara, titan) == (2, "half cover, +2 AC")
g.set_battle_map(BG, 12, 8, crates((4, 0, 1), (4, 2, 6)) + [{"kind": "wall", "name": "pier", "x": 4, "y": 1}], duel)
assert g._cover(BG, mara, titan)[0] == 2                                                  # the least of what the lines meet
tiny = g.set_battle_map(BG, 3, 3, [], {"Elder Wyrm": [2, 2], "Mara Ellery": [0, 0]})["map"]   # a map smaller than the creature
xml.dom.minidom.parseString(tiny["svg"])
assert [(t["fills"], t["feet_from_you"]) for t in tiny["tokens"] if t["name"] == "Elder Wyrm"] == [("A1-C3", 0)]
# a token three or four squares wide gets a bigger portrait
from PIL import Image  # noqa: E402
g._gemini_image = lambda prompt, aspect, plan=b"", model="": (big, "image/png", "m")
shots = []
for nm in ("Bandit", "Hill Titan"):
    g.token_art(BG, nm, "a figure")
    shots.append(Image.open(os.path.join(g.ART_DIR, g.get_entity(BG, nm)["token_art"]["file"])).size)
assert shots == [(192, 192), (384, 384)]
g._gemini_image = real_painter

# portraits in play: a fight offers them, one call paints every kind, and each is painted once and kept
PL = "play"
cast = (("Mara Ellery", "pc"), ("Brannoch", "ally"), ("Crypt Ghoul A", "creature"), ("Crypt Ghoul B", "creature"),
        ("The Bone Warden", "creature"))
for nm, kd in cast:
    g.upsert_entity(PL, nm, kd, {"max_hp": 20, "ac": 12})
spots = {"Mara Ellery": [1, 1], "Brannoch": [1, 2], "Crypt Ghoul A": [4, 2], "Crypt Ghoul B": [5, 2], "The Bone Warden": [6, 4]}
assert "portraits" not in g.set_battle_map(PL, 8, 6, [], spots)                            # no key, no offer
os.environ["GEMINI_API_KEY"], os.environ["PUBLIC_URL"] = "test-key-not-real", "https://engine.test"
offer = g.set_battle_map(PL, 8, 6, [], spots)["portraits"]
assert offer["no_portrait_yet"] == ["Mara Ellery", "Brannoch", "Crypt Ghoul A", "The Bone Warden"]   # one of each kind
assert "token_art" in offer["how"] and "open_sealed" in offer["how"] and "can see" in offer["how"]
asked = []


def painter(prompt, aspect, plan=b"", model=""):
    asked.append((prompt, aspect, model))
    if "refuse me" in prompt:
        raise g.GameError("Gemini did not paint the picture. m: answered without a picture")
    return big, "image/png", "m"


g._gemini_image = painter
file_of = lambda n: (g.get_entity(PL, n).get("token_art") or {}).get("file")  # noqa: E731
before = len(os.listdir(g.ART_DIR))
done = g.token_art(PL, looks={"Mara Ellery": "a woman in a travelling coat", "Brannoch": "a bearded man-at-arms",
                              "Crypt Ghoul A": "a gaunt grey ghoul", "Crypt Ghoul B": "the same again",
                              "The Bone Warden": "a towering skeleton in corroded plate"})
assert done["painted"] and sorted(done["tokens"]) == sorted(n for n, _ in cast) and "not_painted" not in done
assert len(asked) == 4 and {a[1:] for a in asked} == {("1:1", "fast")}                    # the two ghouls are one picture
assert any("bearded man-at-arms" in a[0] for a in asked) and not any("the same again" in a[0] for a in asked)
assert done["painted_in_the_last_day"] == before + 4 == len(os.listdir(g.ART_DIR)) and done["daily_limit"] == 50
assert file_of("Crypt Ghoul A") == file_of("Crypt Ghoul B") != file_of("Mara Ellery")
assert "portraits" not in g.set_battle_map(PL, 8, 6, [], spots)                            # everyone has one now
assert g.battle_map(PL)["map"]["svg"].count("<clipPath") == 5
# someone joining later: one of a kind already painted shares its picture, a new kind is offered
g.upsert_entity(PL, "Crypt Ghoul C", "creature", {"max_hp": 20, "ac": 12})
g.upsert_entity(PL, "Bandit", "creature", {"max_hp": 11, "ac": 12})
assert "portraits" not in g.move_token(PL, "Crypt Ghoul C", 2, 4) and file_of("Crypt Ghoul C") == file_of("Crypt Ghoul A")
assert g.move_token(PL, "Bandit", 3, 5)["portraits"]["no_portrait_yet"] == ["Bandit"] and len(asked) == 4
assert "portraits" not in g.move_token(PL, "Bandit", 3, 4)                                 # asked for once, when it arrives
# whoever has a portrait keeps it, unless a repaint is asked for
mara = file_of("Mara Ellery")
again = g.token_art(PL, looks={"Mara Ellery": "someone else entirely", "Bandit": "a scarred bandit"})
assert again["tokens"] == ["Bandit"] and again["kept_their_portrait"] == ["Mara Ellery"] and file_of("Mara Ellery") == mara
kept = g.token_art(PL, "Mara Ellery", "someone else entirely")
assert not kept["painted"] and "repaint" in kept["note"] and len(asked) == 5
assert g.token_art(PL, "Mara Ellery", "a woman in a red cloak", repaint=True)["tokens"] == ["Mara Ellery"]
assert file_of("Mara Ellery") != mara and "red cloak" in asked[-1][0]
# one that cannot be painted does not stop the others, and a wrong name is reported
for nm in ("Old Lamplighter", "Marsh Ogre", "Hill Titan"):
    g.upsert_entity(PL, nm, "creature", {"max_hp": 20, "ac": 12})
mixed = g.token_art(PL, looks={"Old Lamplighter": "an old man with a lantern", "Marsh Ogre": "refuse me", "Nobody": "x"})
assert mixed["tokens"] == ["Old Lamplighter"] and "answered without a picture" in mixed["not_painted"]["Marsh Ogre"]
assert "no one of that name" in mixed["not_painted"]["Nobody"] and not file_of("Marsh Ogre")
for bad in ({"looks": {"Nobody": "x"}}, {}, {"looks": {"Marsh Ogre": "refuse me"}}):
    try:
        g.token_art(PL, **bad)
        raise AssertionError("token_art accepted a call that paints no one")
    except g.GameError:
        pass
# the day's limit counts portraits too: what fits is painted and the rest are named
os.environ["GEMINI_DAILY_IMAGES"] = str(len(os.listdir(g.ART_DIR)) + 1)
part = g.token_art(PL, looks={"Marsh Ogre": "a hulking ogre", "Hill Titan": "a giant of the hills"})
assert part["tokens"] == ["Marsh Ogre"] and "its limit" in part["not_painted"]["Hill Titan"] and not file_of("Hill Titan")
try:
    g.token_art(PL, "Hill Titan", "a giant of the hills")
    raise AssertionError("painted past the day's limit")
except g.GameError as e:
    assert "its limit" in str(e)
assert g.token_art(PL, "Crypt Ghoul A", remove=True)["tokens"] == ["Crypt Ghoul A", "Crypt Ghoul B", "Crypt Ghoul C"]
os.environ.pop("GEMINI_DAILY_IMAGES")
g._gemini_image = real_painter
os.environ.pop("GEMINI_API_KEY"), os.environ.pop("PUBLIC_URL")

# pictures for the player: a scene or a handout, painted once, kept under its title and shown on the card
PX = "pictures"
g.set_setting_notes(PX, "Harrowmere", "Fog, candlelight and old money.")
g.upsert_entity(PX, "Mara Ellery", "pc", {"max_hp": 20, "ac": 12})
try:
    g.illustrate(PX, "The causeway", "a long causeway over black water")
    raise AssertionError("a picture was painted with no key set")
except g.GameError as e:
    assert "GEMINI_API_KEY" in str(e)
os.environ["GEMINI_API_KEY"], os.environ["PUBLIC_URL"] = "test-key-not-real", "https://engine.test"
asked = []
g._gemini_image = lambda prompt, aspect, plan=b"", model="": (asked.append((prompt, aspect, model))
                                                            or (big, "image/png", model or "the-default"))
before = len(os.listdir(g.ART_DIR))
shown = g.illustrate(PX, "The causeway", "a long causeway over black water, a lit gatehouse at its far end",
                     caption="The only way in.")
assert shown["painted"] and shown["title"] == "The causeway" and shown["note"] == "The only way in."
assert asked[-1][1:] == ("16:9", "") and asked[-1][0].startswith("An illustration") and "black water" in asked[-1][0]
assert "Harrowmere" in asked[-1][0] and "No writing" in asked[-1][0]                       # the campaign's own mood
assert shown["link"].startswith("https://engine.test/art/") and shown["link"].endswith(".jpg")
assert f'<image href="{shown["link"]}"' in shown["svg"] and 'viewBox="0 0 680 ' in shown["svg"]
xml.dom.minidom.parseString(shown["svg"])
assert os.path.exists(os.path.join(g.ART_DIR, shown["link"].rsplit("/", 1)[1])) and "link" in shown["how_to_show"]
assert shown["painted_in_the_last_day"] == before + 1
# fifty pictures a day unless the engine is told otherwise, and every painting says where the day stands
assert "GEMINI_DAILY_IMAGES" not in os.environ and g._painted_today()[1] == 50 == shown["daily_limit"]
# the same title shows the same picture again, and says so if something else was asked for under it
again = g.illustrate(PX, "the  Causeway")
assert again["shown_again"] and not again["painted"] and again["link"] == shown["link"] and len(asked) == 1
assert "kept" not in again and "another title" in g.illustrate(PX, "The causeway", "a drawbridge instead")["kept"]
fresh = g.illustrate(PX, "The causeway", "a drawbridge instead", repaint=True, model="fast", shape="square")
assert fresh["painted"] and fresh["link"] != shown["link"] and asked[-1][1:] == ("1:1", "fast") and fresh["model"] == "fast"
# a handout is shown flat, carries its writing, and prints the words under the picture
letter = g.illustrate(PX, "The steward's letter", "a folded letter on cream paper, sealed with black wax",
                      kind="handout", words="Come at once.\nTell no one.", caption="Found in the coat.")
assert asked[-1][1] == "3:4" and asked[-1][0].startswith("A handout") and '"Come at once.\nTell no one."' in asked[-1][0]
assert letter["note"] == "Found in the coat.\n\nIt reads:\nCome at once.\nTell no one."
assert g._get(PX, "picture", g._slug("The steward's letter"))["kind"] == "handout"
assert g.illustrate(PX, "A brass key", "an old brass key with a raven's head", kind="object")["painted"]
assert asked[-1][1] == "1:1" and "no writing that was not asked for" in asked[-1][0]
assert "It reads" not in g.illustrate(PX, "The yard", "a walled yard in rain", words="ignored for a scene")["note"]
# reached from a chat with an old tool list there is no card, so the player is given the link
by_name = g.open_sealed(PX, 'call: illustrate {"title": "The yard"}')
assert by_name["shown_again"] and "give the player `link`" in by_name["how_to_show"]
for bad, why in (({"title": ""}, "title"), ({"title": "Nothing yet"}, "Kept: A brass key, The causeway"),
                 ({"title": "x", "what": "y", "campaign": "no-such-campaign"}, "No campaign")):
    try:
        g.illustrate(bad.pop("campaign", PX), **bad)
        raise AssertionError("a picture that could not be made was accepted")
    except g.GameError as e:
        assert why in str(e), str(e)
os.environ["GEMINI_DAILY_IMAGES"] = str(len(os.listdir(g.ART_DIR)))                        # the day's limit covers these too
try:
    g.illustrate(PX, "One too many", "anything")
    raise AssertionError("painted past the day's limit")
except g.GameError as e:
    assert "its limit" in str(e)
assert g.illustrate(PX, "The causeway")["shown_again"]                                     # a kept one can still be shown
os.environ.pop("GEMINI_DAILY_IMAGES")
g._gemini_image = real_painter
os.environ.pop("GEMINI_API_KEY"), os.environ.pop("PUBLIC_URL")

# the natural floor plan: each thing in a plain version of its own colour, told apart by where it stands
mat = lambda name, kind="other": g._material({"name": name, "kind": kind})  # noqa: E731
wood, stone, metal = g._KIND_MATERIAL["cover"], g._MATERIALS[1][0], g._MATERIALS[2][0]
assert (mat("Stone coffin"), mat("Lot tables"), mat("Candle-stand"), mat("Chandelier rope cleat")) == (stone, wood, metal, metal)
assert mat("Iron gate") == metal and mat("Stone stairs up") == stone and mat("Open pit") == g._MATERIALS[4][0]
assert mat("Mystery", "wall") == g._KIND_MATERIAL["wall"] and mat("Something", "cover") == wood
hall = {"width": 12, "height": 8, "features": [
    {"name": "Long table", "kind": "cover", "x": 5, "y": 1, "w": 2, "h": 1},
    {"name": "Benches", "kind": "cover", "x": 7, "y": 2, "w": 4, "h": 4},
    {"name": "Sideboard", "kind": "other", "x": 11, "y": 1, "w": 1, "h": 6},
    {"name": "Brass lamp", "kind": "other", "x": 0, "y": 0, "w": 1, "h": 1}]}
assert g._plan_place(hall["features"][2], 12, 8) == "a 1-by-6 strip against the right edge (column 12, rows 2 to 7)"
assert g._plan_place(hall["features"][3], 12, 8) == "a single square against the top and left edges (column 1, row 1)"
assert g._plan_place(hall["features"][0], 12, 8) == "a 2-by-1 block near the top, in the middle (columns 6 to 7, row 2)"
from PIL import Image  # noqa: E402
import io  # noqa: E402
plan = Image.open(io.BytesIO(g._natural_plan_png(hall))).convert("RGB")
assert plan.size == (768, 512)
assert plan.getpixel((6 * 64, int(1.5 * 64))) == wood and plan.getpixel((32, 32)) == metal   # the thing's own colour
assert plan.getpixel((11 * 64, 4 * 64)) == g._PLAN_FLOOR                                      # floor between two things side by side
assert plan.getpixel((2, 32)) == g._PLAN_FLOOR and plan.getpixel((300, 400)) == g._PLAN_FLOOR
# several of a thing are drawn one to each square, and a second thing of the same material in another shade
assert [g._several({"name": n, "w": 2, "h": 2}) for n in ("Chairs (west)", "Lot tables", "Stone coffins", "Pillars")] == [True] * 4
assert not any(g._several({"name": n, "w": 2, "h": 2}) for n in ("Double doors", "Stairs", "Rostrum", "Dais", "Glass", "Brambles"))
assert not g._several({"name": "Crates", "w": 1, "h": 1})
assert plan.getpixel((8 * 64, 3 * 64 + 32)) == g._PLAN_FLOOR                                  # between two benches
bench = plan.getpixel((7 * 64 + 32, 2 * 64 + 32))
assert bench != wood and abs(bench[0] - int(wood[0] * 1.25)) <= 1                             # the second wooden thing
assert "Benches: a 4-by-4 block" in g._natural_art_prompt("x", hall, "") and "one in each of its 16 squares" in g._natural_art_prompt("x", hall, "")
NP = "natural-plan"
g.set_battle_map(NP, 12, 8, hall["features"], {})
os.environ["GEMINI_API_KEY"], os.environ["PUBLIC_URL"] = "test-key-not-real", "https://engine.test"
asked = []
g._gemini_image = lambda prompt, aspect, plan=b"", model="": (asked.append((prompt, aspect, plan)) or (big, "image/png", "m"))
painted = g.map_art(NP, "a long hall at dusk", style="natural")
prompt, aspect, sent = asked[-1]
assert painted["painted"] and aspect == "3:2" and sent == g._natural_plan_png(g._get(NP, "map", "map"))
assert "straight down from above" in prompt and "Long table: a 2-by-1 block near the top, in the middle (columns 6 to 7, row 2)" in prompt
assert "red block" not in prompt and "a long hall at dusk" in prompt and g._get(NP, "map", "map")["art"]["style"] == "natural"
assert g.map_art(NP, "a long hall at dusk")["painted"] and asked[-1][2] == sent              # the natural plan is the default
g.map_art(NP, "a long hall at dusk", style="labels")                                      # the older one is asked for by name
assert "the red block is Long table" in asked[-1][0] and "style" not in g._get(NP, "map", "map")["art"]
# over a painting the features are one group, which the card hides until the player asks
svg = g.battle_map(NP)["map"]["svg"]
assert svg.count('<g class="feats">') == 1 and svg.index('<g class="feats">') < svg.index(">Long table<") < svg.index("</g>")
xml.dom.minidom.parseString(svg)
g.map_art(NP, remove=True)
assert "feats" not in g.battle_map(NP)["map"]["svg"]
# a portrait's band keeps a hyphen that belongs to the name, and drops one added to wrap it
for nm in ("Marie-Claire", "Josephine", "Tin Swordsman A", "Tin Swordsman B"):
    g.upsert_entity(NP, nm, "npc" if "Tin" not in nm else "creature", {"max_hp": 9, "ac": 10})
g.set_battle_map(NP, 12, 8, [], {"Marie-Claire": [0, 0], "Josephine": [2, 0], "Tin Swordsman A": [4, 0], "Tin Swordsman B": [6, 0]})
g.token_art(NP, looks={"Marie-Claire": "a woman", "Josephine": "a woman", "Tin Swordsman A": "a tin soldier"})
bands = re.findall(r'fill="#FAF9F5" text-anchor="middle" dominant-baseline="central">([^<]*)<', g.battle_map(NP)["map"]["svg"])
assert sorted(bands) == ["Josephine", "Marie-Claire", "Swordsman A", "Swordsman B"], bands
# a painting's pixels for a Claude that cannot see the card, through the route open to any chat
pic = g._get(NP, "entity", g._slug("Josephine"))["token_art"]["file"]
seen = g.open_sealed(NP, f'call: art_view {{"name": "https://engine.test/art/{pic}", "width": 100}}')
shown = Image.open(io.BytesIO(__import__("base64").b64decode(seen["base64"])))
assert seen["name"] == pic and shown.format == "JPEG" and shown.size[0] <= 100 and seen["painted_size"][0] > 100
for bad in ("../../engine.py", "0" * 32 + ".jpg"):
    try:
        g.art_view(bad)
        raise AssertionError("art_view opened something that is not a painting")
    except g.GameError:
        pass

# maps for the table: a floor plan of any shapes is drawn for the painter, painted, checked, corrected and finished.
# The painter makes only a few shapes of picture: a plan that is one of them fills it, and any other sits in the middle.
assert g._plan_canvas(21, 14) == {"ratio": "3:2", "cw": 21.0, "ch": 14.0, "ox": 0.0, "oy": 0.0}
odd, tall = g._plan_canvas(20, 14), g._plan_canvas(10, 15)
assert (odd["ratio"], odd["cw"], odd["ox"], odd["oy"]) == ("3:2", 21.0, 0.5, 0.0) and (tall["ratio"], tall["ox"]) == ("2:3", 0.0)
for bad, why in (({"width": 2, "height": 9}, "between 3 and 100"), ({"width": 60, "height": 10}, "2.4 times"),
                 ({"width": 12, "height": 8, "shapes": [{"rect": [0, 0, 1, 1]}]}, "needs a `name`"),
                 ({"width": 12, "height": 8, "shapes": [{"name": "Table", "rect": [0, 0, 1, 1], "circle": [1, 1, 1]}]}, "exactly one"),
                 ({"width": 12, "height": 8, "shapes": [{"name": "Table", "rect": [0, 0, -1, 1]}]}, "is not right"),
                 ({"width": 12, "height": 8, "shapes": [{"name": "Table", "poly": [[0, 0], [1, 1]]}]}, "is not right"),
                 ({"width": 12, "height": 8, "shapes": [{"name": "Table", "kind": "sofa", "rect": [0, 0, 1, 1]}]}, "kind is one of"),
                 ({"width": 12, "height": 8, "shapes": [{"name": "Table", "colour": "brown", "rect": [0, 0, 1, 1]}]}, "#7a5a3c"),
                 ({"width": 12, "height": 8, "base": "lava"}, "`base` is"), ("a crypt", "Give the floor plan")):
    try:
        g._plan_check(bad)
        raise AssertionError(f"a bad plan was taken: {bad}")
    except g.GameError as ex:
        assert why in str(ex), ex
crypt = {"width": 12, "height": 8, "base": "void", "ground": "flagstones", "shapes": [
    {"name": "Vault floor of flagstones", "kind": "floor", "rect": [1, 1, 6, 6], "walled": 0.5},
    {"name": "Side chamber floor", "kind": "floor", "rect": [7, 1, 4, 6], "walled": 0.5},
    {"name": "Oak door", "kind": "door", "rect": [6.75, 2, 0.5, 1]},
    {"name": "Open archway", "kind": "door", "rect": [6.7, 5, 0.6, 1]},
    {"name": "Stone coffin", "rect": [2, 2, 1, 2], "note": "its lid ajar"},
    {"name": "Stone pillar", "circle": [5, 5, 0.5]},
    {"name": "Wooden stools", "rect": [8, 2, 2, 2], "each": True},
    {"name": "Inner wall", "kind": "wall", "line": [[9, 4.5], [11, 4.5]], "wide": 0.4},
    {"name": "Stream", "kind": "floor", "line": [[7.5, 6.5], [9, 5.5], [10.5, 6.5]], "wide": 0.6}]}
checked = g._plan_check(crypt)
plan_png, canvas = g._plan_picture(checked)
plan = Image.open(io.BytesIO(plan_png)).convert("RGB")
assert canvas["ratio"] == "3:2" and plan.size == (1152, 768)
spot = lambda x, y: plan.getpixel((int(x * 96), int(y * 96)))  # noqa: E731
floor, wall, stone, wood = g._ground_colour("flagstones"), g._PLAN_WALL, g._MATERIALS[1][0], g._MATERIALS[0][0]
assert spot(0.3, 0.3) == g._PLAN_VOID and spot(11.7, 7.7) == g._PLAN_VOID            # what is not a floor is solid
assert spot(4, 4) == floor and spot(10, 3) == floor and floor != g._PLAN_VOID
assert spot(1.0, 4) == wall and spot(1.0, 1.0) == wall and spot(7.0, 4) == wall       # a wall round each floor, one where two meet
assert spot(7.0, 2.5) == wood and spot(7.0, 5.5) == floor                             # a door in the wall, and a way through it
assert spot(2.5, 3) == stone and spot(5, 5) not in (stone, floor, wall)               # a second stone thing, in another shade
assert spot(8.5, 2.5) not in (floor, wall) and spot(9.0, 2.5) == floor                # several of a thing, one to a square
assert spot(10, 4.5) == wall and spot(9, 5.5) not in (floor, wall)                    # a wall given as a line, and a stream
legend = {e["n"]: e for e in g._plan_legend(checked)}
assert legend[5]["line"] == "Stone coffin: a 1-by-2 block halfway down, on the left (column 3, rows 3 to 4), its lid ajar"
assert legend[5]["squares"] == "C3-C4" and legend[6]["line"].startswith("Stone pillar: a circle 1 square across halfway down, in the middle")
assert legend[7]["line"].endswith("one in each of its 4 squares") and "runs left to right, halfway down, on the right" in legend[8]["line"]
words = g._table_map_prompt(checked, canvas, "a damp crypt by torchlight")
for said in ("Restyle the attached floor plan", "12 squares wide and 8 deep", "The dark bands are walls (Inner wall)",
             "near-black areas are solid rock", "Open archway: a 0.5-by-1 block", "Vault floor of flagstones: a 6-by-6 block",
             "a damp crypt by torchlight", "published adventure", "No people, no creatures"):
    assert said in words, said
assert "does not fill the picture" not in words and "test-key" not in words
padded = g._plan_check({"width": 20, "height": 14, "ground": "trampled grass", "shapes": [{"name": "Old oak tree", "circle": [10, 7, 2]}]})
words = g._table_map_prompt(padded, g._plan_canvas(20, 14), "a clearing", "ink and watercolour", "Frost on the grass.")
assert "does not fill the picture: a plain margin 0.5 squares wide lies left and right" in words and "solid rock" not in words
assert "Everything the plan leaves open is trampled grass" in words and "Style: ink and watercolour." in words and "Frost on the grass." in words
# out of doors: a living plant is green whatever timber it would make, paths are earth, and a few points make a curve
plant, earth = g._PLANT, g._MATERIALS[8][0]
assert g._material_of("Oak tree") == plant and g._material_of("Pine trees") == plant and g._material_of("Oak table") == wood
assert g._material_of("Wooden garden gate") == wood and g._material_of("Dirt path") == earth and g._material_of("Narrow trail") == earth
assert g._material_of("Pond") == g._MATERIALS[3][0] and g._material_of("Mossy boulder") == stone and g._material_of("Thing") is None
bank = g._smoothed([[0, 0], [4, 0], [4, 4], [0, 4]], True)
run = g._smoothed([[0, 0], [4, 0], [4, 4]], False)
assert len(bank) == 32 and all(0 <= x <= 4 and 0 <= y <= 4 for x, y in bank) and [0, 0] not in bank    # its corners are gone
assert run[0] == [0, 0] and run[-1] == [4, 4] and [4, 0] not in run and len(run) > 12                 # an open run keeps its ends
wood_plan = {"width": 12, "height": 8, "ground": "grass and fallen leaves", "shapes":
             [{"name": "Dirt path", "kind": "floor", "line": [[-1, 4], [5, 3], [13, 5]], "wide": 1.5, "smooth": True},
              {"name": "Pond", "kind": "floor", "poly": [[7, 5.5], [10, 5.5], [10, 7.5], [7, 7.5]], "smooth": True}]
             + [{"name": "Oak tree", "circle": [1.5 + 2.5 * i, 1.2, 0.5 + 0.1 * i]} for i in range(4)]
             + [{"name": "Mossy boulder", "circle": [2, 6.5, 0.5]}]}
grove = g._plan_check(wood_plan)
assert len(grove["shapes"][0]["at"]) > 12 and len(grove["shapes"][1]["at"]) == 32
words = g._table_map_prompt(grove, g._plan_canvas(12, 8), "a wood at dusk")
assert "Oak tree: 4 of them, each a circle 1 to 1.5 squares across, every one exactly where the plan shows it and no others" in words
assert words.count("Oak tree:") == 1 and "Mossy boulder: a single square" not in words and "Mossy boulder: a circle 1 square across" in words
assert "Dirt path: a band 1.5 squares wide that runs left to right," in words and "Pond: an irregular shape" in words
assert "The dark bands are walls" not in words and "solid rock" not in words and "is grass and fallen leaves" in words
assert "A tree is a round crown of leaves" in words and "A table is its tabletop" not in words and "in neat rows" not in words
both = g._table_map_prompt(checked, canvas, "a damp crypt")                           # a crypt with a stream through it
assert "A table is its tabletop" in both and "water is a flat sheet" in both and "in neat rows" in both
cell = g._plan_check({"width": 12, "height": 8, "base": "void", "shapes": [
    {"name": "Cell floor", "kind": "floor", "rect": [1, 1, 10, 6], "walled": 0.5}, {"name": "Oak table", "rect": [4, 3, 2, 1]}]})
indoor = g._table_map_prompt(cell, canvas, "a bare cell")
assert "A table is its tabletop" in indoor and "A tree is a round crown" not in indoor and "in neat rows" not in indoor
seen = Image.open(io.BytesIO(g._plan_picture(grove)[0])).convert("RGB")
grass = g._ground_colour("grass and fallen leaves")
tone = lambda x, y: seen.getpixel((int(x * 96), int(y * 96)))  # noqa: E731
assert tone(0.3, 7.5) == grass and tone(5, 3.2) == g._mix(earth, g._PLAN_PALE, 0.55)                  # open ground, and the path across it
assert tone(8.5, 6.5) == g._mix(g._WATER, g._PLAN_PALE, 0.25) and tone(7.05, 5.55) == grass          # the pond, its corner rounded off
assert tone(1.5, 1.2) == plant and tone(2, 6.5) == stone
# the painter is asked through one stand-in, which "paints" the plan it was handed at twice the size
asked = []


def stand_in(prompt, aspect, plan=b"", model="", **more):
    asked.append((prompt, aspect, plan, more))
    out = io.BytesIO()
    Image.open(io.BytesIO(plan)).convert("RGB").resize((2528, 1696)).save(out, "PNG")
    return out.getvalue(), "image/png", "stand-in"


g._gemini_image = stand_in
had = g._painted_today()[0]
facts, pictures = g.paint_map("Crypt", crypt, "a damp crypt", plan_only=True)        # the plan alone: nothing is painted
assert facts["painted"] is False and len(pictures) == 1 and not asked and facts["asks"].startswith("Restyle")
facts, pictures = g.paint_map("Crypt", crypt, "a damp crypt by torchlight")
first = facts["name"]
assert facts["painted"] and facts["painted_size"] == [2528, 1696] and facts["link"] == f"https://engine.test/art/{first}"
assert facts["shapes"][4] == "5. Stone coffin (C3-C4)" and "warning" not in facts
assert asked[-1][1] == "3:2" and asked[-1][2] == plan_png and asked[-1][3] == {"size": "2K", "before": (), "patience": 150, "tries": 2}
assert len(pictures) == 2 and all(Image.open(io.BytesIO(b)).format == "JPEG" for b in pictures)
assert Image.open(io.BytesIO(pictures[0])).size == (1024, 687) and Image.open(io.BytesIO(pictures[1])).size == (1044, 707)
assert g._painted_today()[0] == had + 1                                               # a painting counts once, whatever is kept beside it
for wrong, why in (({"of": first}, "Say what to correct"), ({"of": "0" * 32 + ".png", "fix": "x"}, "No table map is kept"),
                   ({"title": "No plan"}, "Give the floor plan"), ({"plan": crypt, "size": "8K"}, "size is 1K, 2K or 4K")):
    try:
        g.paint_map(**wrong)
        raise AssertionError(f"paint_map took {wrong}")
    except g.GameError as ex:
        assert why in str(ex), ex
# a correcting round hands back the painting, then the plan, and asks for the named changes only
fixed, _ = g.paint_map(of=f"https://engine.test/art/{first}", fix="The coffin is painted a row too high: it belongs in rows 3 to 4.")
second = fixed["name"]
words, _, sent, more = asked[-1]
assert fixed["corrects"] == first and fixed["title"] == "Crypt" and second != first and sent == plan_png
assert words.startswith("The first picture is a hand-painted battle map") and "it belongs in rows 3 to 4" in words
assert "a damp crypt by torchlight" in words and len(more["before"]) == 1 and more["before"][0][1] == "image/jpeg"
assert Image.open(io.BytesIO(more["before"][0][0])).size == (2048, 1374)
# looking again, closer: a few squares of the painting, larger, and the list of what is kept
facts, pictures = g.map_proof(second, crop=[1, 1, 4, 4], width=600)
assert facts["corrects"] == first and facts["cropped_to"] == [1, 1, 4, 4] and Image.open(io.BytesIO(pictures[0])).size == (616, 620)
bare = Image.open(io.BytesIO(g.map_proof(second, grid=False, outlines=False, width=600)[1][0]))
assert bare.size[0] == 600 and 401 <= bare.size[1] <= 404 and all(abs(a - b) < 12 for a, b in zip(bare.getpixel((300, 200)), floor))
kept, none = g.map_proof()
assert none == [] and kept["count"] == 2 and {m["name"] for m in kept["maps"]} == {first, second}
try:
    g.map_proof(second, crop=[40, 40, 2, 2])
    raise AssertionError("a crop off the plan was shown")
except g.GameError:
    pass
# finishing: the plan's part of the painting, every square the same whole number of pixels, clean and ruled
done, shown = g.finish_map(second, px_per_square=70)
sheet = lambda link: Image.open(os.path.join(g.MAP_DIR, link.rsplit("/", 1)[-1])).convert("RGB")  # noqa: E731
clean, ruled = sheet(done["clean"]), sheet(done["with_grid"])
assert done["size"] == [840, 560] and done["pixels_to_a_square"] == 70 and clean.size == ruled.size == (840, 560)
assert "70 pixels a square" in done["for_a_virtual_tabletop"] and Image.open(io.BytesIO(shown[0])).size == (840, 560)
diff = lambda x, y: sum(abs(a - b) for a, b in zip(clean.getpixel((x, y)), ruled.getpixel((x, y))))  # noqa: E731
assert diff(315, 315) < 12 and diff(280, 315) > 40 and diff(315, 280) > 40           # ruled on the squares' edges, nowhere else
assert g._painted_today()[0] == had + 2 and g._map_rec(second)["sheets"]["px"] == 70
old_files = [os.path.join(g.MAP_DIR, n) for n in g._map_rec(second)["sheets"]["files"]]
again, _ = g.finish_map(second)                                                       # at the painting's own size, replacing the first
assert again["pixels_to_a_square"] == 211 and again["size"] == [2532, 1688] and "note" not in again
assert not any(os.path.exists(f) for f in old_files) and "enlarged" in g.finish_map(second, px_per_square=400)[0]["note"]
# a plan that is not one of the painter's shapes: its margin is cut away again when the map is finished
facts, _ = g.paint_map("Clearing", {"width": 20, "height": 14, "ground": "grass", "shapes": [{"name": "Old oak tree", "circle": [10, 7, 2]}]})
assert facts["picture_shape"] == "3:2" and "0.5 squares to spare" in facts["margin"]
assert g.finish_map(facts["name"], px_per_square=50)[0]["size"] == [1000, 700]
# a fenced round: asked to change one thing, the painter has deleted another, so only the named patches are taken
# from what it returns. Here it "repaints" the whole map magenta, and all but the patches must survive.
assert g._fence(checked, only=[[4, 4, 2, 2]], redo=[5]) == [[4.0, 4.0, 6.0, 6.0], [1.5, 1.5, 3.5, 4.5]]
assert g._fence(checked, only=[[-3, -3, 5, 5]]) == [[0.0, 0.0, 2.0, 2.0]]                # cut to the plan
for wrong, why in (({"only": [[1, 2, 3]]}, "list of [x, y, w, h]"), ({"redo": [99]}, "there is no 99"),
                   ({"only": [[40, 40, 2, 2]]}, "off the plan"), ({"only": [[1, 1, 1, 1]] * 13}, "At most 12")):
    try:
        g._fence(checked, **wrong)
        raise AssertionError(f"a bad fence was taken: {wrong}")
    except g.GameError as ex:
        assert why in str(ex), ex
try:
    g.paint_map("Crypt", crypt, redo=[5])
    raise AssertionError("a first painting was fenced")
except g.GameError as ex:
    assert "give `of`" in str(ex)


def magenta(prompt, aspect, plan=b"", model="", **more):
    asked.append((prompt, aspect, plan, more))
    out = io.BytesIO()
    Image.new("RGB", (1264, 848), (255, 0, 255)).save(out, "PNG")       # and at half the size, for good measure
    return out.getvalue(), "image/png", "stand-in"


g._gemini_image = magenta
shown, pictures = g.paint_map(of=first, redo=[5], only=[[8, 2, 2, 2]], plan_only=True)   # the fence alone, unpainted
reset_look = Image.open(io.BytesIO(pictures[0])).convert("RGB")
assert shown["painted"] is False and shown["fenced"] == ["I3-J4", "B2-D5"] and "put back to the plan" in shown["next"]
assert "2 patches of the map have been cut out" in shown["asks"] and "Stone coffin: a 1-by-2 block" in shown["asks"]
assert "Wooden stools: a 2-by-2 block" in shown["asks"] and "Stone pillar" not in shown["asks"]   # only what the patches hold
fenced, pictures = g.paint_map(of=first, redo=[5], only=[[8, 2, 2, 2]], fix="The coffin was painted too large.")
third = fenced["name"]
words, _, sent, more = asked[-1]
assert fenced["corrects"] == first and fenced["fenced"] == ["I3-J4", "B2-D5"] and third.endswith(".jpg")
assert "The coffin was painted too large." in words and "Everything outside the patches stays exactly" in words
assert fenced["painted_size"] == [2528, 1696] and fenced["next"].startswith("Only the fenced patches")
before_im = Image.open(os.path.join(g.ART_DIR, first)).convert("RGB")
after_im = Image.open(os.path.join(g.ART_DIR, third)).convert("RGB")
sq = lambda x, y: (int(x * 2528 / 12), int(y * 1696 / 8))  # noqa: E731
far = lambda a, b: max(abs(i - j) for i, j in zip(a, b))  # noqa: E731
for x, y in ((2.5, 3), (1.7, 1.7), (3.3, 4.3), (9, 3), (8.1, 2.1)):                      # inside the patches: the new paint
    assert far(after_im.getpixel(sq(x, y)), (255, 0, 255)) < 12, (x, y)
for x, y in ((5, 5), (6, 2), (10.6, 3), (9, 4.6), (1, 5.2), (4.1, 3), (0.5, 0.5), (11, 7)):   # everywhere else: as it was
    assert far(after_im.getpixel(sq(x, y)), before_im.getpixel(sq(x, y))) < 12, (x, y)
handed = Image.open(io.BytesIO(more["before"][0][0])).convert("RGB")                    # the painter was handed the patches reset
on = lambda im, x, y: im.getpixel((int(x * im.size[0] / 12), int(y * im.size[1] / 8)))  # noqa: E731
assert far(on(handed, 2.5, 3), stone) < 12 and far(on(handed, 8.5, 2.5), floor) > 30 and far(on(handed, 5, 5), on(before_im, 5, 5)) < 12
kept, _ = g.paint_map(of=first, only=[[8, 2, 2, 2]], reset=False, fix="Make the stools darker.")   # a change of look: no reset
words, _, _, more = asked[-1]
assert "changing only this part of it" in words and "cut out" not in words
handed = Image.open(io.BytesIO(more["before"][0][0])).convert("RGB")
assert far(on(handed, 8.5, 2.5), on(before_im, 8.5, 2.5)) < 12
assert g._map_rec(third)["fenced"] == [[8.0, 2.0, 10.0, 4.0], [1.5, 1.5, 3.5, 4.5]]
assert Image.open(io.BytesIO(g.map_proof(third)[1][0])).size == (1044, 707)               # the proof draws the fence too
g._gemini_image = stand_in
# a flight of stairs is drawn as treads, lighter at its head, so the painter restyles a flight where it lies
flight = g._plan_check({"width": 12, "height": 8, "ground": "flagstones", "shapes": [
    {"name": "Stone stairs down", "rect": [4, 2, 4, 3], "steps": "east"}, {"name": "Stone stairs up", "rect": [1, 6, 2, 1], "steps": "left"}]})
assert [s["steps"] for s in flight["shapes"]] == ["e", "w"]
treads = Image.open(io.BytesIO(g._plan_picture(flight)[0])).convert("RGB")
lum = lambda x, y: sum(treads.getpixel((int(x * 96), int(y * 96))))  # noqa: E731
assert lum(4.2, 3.5) > lum(6.2, 3.5) > lum(7.8, 3.5) and lum(2.8, 6.5) > lum(1.2, 6.5)     # darker as they go down
assert "one straight flight of steps and nothing else" in g._plan_legend(flight)[0]["line"] and "toward the right" in g._plan_legend(flight)[0]["line"]
assert "going down toward the left" in g._plan_legend(flight)[1]["line"]
for wrong in ({"name": "Stairs", "rect": [1, 1, 2, 2], "steps": "sideways"}, {"name": "Stairs", "circle": [3, 3, 1], "steps": "east"}):
    try:
        g._plan_check({"width": 12, "height": 8, "shapes": [wrong]})
        raise AssertionError("bad steps were taken")
    except g.GameError as ex:
        assert "`steps` is the way a straight flight goes DOWN" in str(ex)
assert "never a door drawn from the front" in g._table_map_prompt(checked, canvas, "a crypt")
# a chat whose tool list is a day behind reaches the same tools by name, and the pictures come with the facts
import json  # noqa: E402
by_name = g.open_sealed("no campaign at all", "call: paint_map " + json.dumps({"title": "Crypt", "plan": crypt, "plan_only": True}))
assert by_name["painted"] is False and len(by_name["_pictures"]) == 1 and by_name["_pictures"][0][:2] == b"\xff\xd8"
by_name = g.open_sealed("x", f'call: map_proof {{"name": "{second}", "crop": [1, 1, 4, 4]}}')
assert by_name["cropped_to"] == [1, 1, 4, 4] and len(by_name["_pictures"]) == 1 and g.open_sealed("x", "call: map_proof {}")["count"] == 5
assert g.open_sealed("x", f'call: finish_map {{"name": "{second}", "px_per_square": 50}}')["size"] == [600, 400]
assert "paint_map, enlarge_map, map_proof, finish_map" in g.MISSING_TOOL
os.environ["GEMINI_DAILY_IMAGES"] = str(g._painted_today()[0])                        # the day's limit holds for table maps too
try:
    g.paint_map("One too many", crypt)
    raise AssertionError("a map was painted past the day's limit")
except g.GameError as ex:
    assert "limit" in str(ex)
assert g.paint_map("One too many", crypt, plan_only=True)[0]["painted"] is False      # but a plan can still be drawn
try:
    g.enlarge_map(first)
    raise AssertionError("a map was enlarged past the day's limit")
except g.GameError as ex:
    assert "limit" in str(ex)
os.environ.pop("GEMINI_DAILY_IMAGES")
# enlarging: a big map is laid out small and painted again at full size once it is right. The painter is handed
# the small painting, then the plan, and asked for the same map thing for thing. It does not copy, so the engine
# says where the larger painting has left the smaller. This stand-in paints what it is handed, four times the
# size, and whitewashes whatever squares it is told to "forget".
from PIL import ImageDraw  # noqa: E402
forgets = []


def larger(prompt, aspect, plan=b"", model="", **more):
    asked.append((prompt, aspect, plan, more))
    im = Image.open(io.BytesIO(more["before"][0][0])).convert("RGB").resize((5056, 3392), Image.LANCZOS)
    for x0, y0, x1, y1, ink in forgets:
        ImageDraw.Draw(im).rectangle([x0 * 5056 / 12, y0 * 3392 / 8, x1 * 5056 / 12 - 1, y1 * 3392 / 8 - 1], fill=ink)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue(), "image/jpeg", "stand-in"


g._gemini_image = larger
had = g._painted_today()[0]
big, pictures = g.enlarge_map(f"https://engine.test/art/{first}")
words, shape, sent, more = asked[-1]
assert big["enlarges"] == first and big["title"] == "Crypt" and big["name"].endswith(".jpg") and big["painted"]
assert big["painted_size"] == [5056, 3392] and big["was_size"] == [2528, 1696] and big["pixels_to_a_square"] == 421.3
assert big["changed"] == [] and "nowhere beyond finer brushwork" in big["next"] and "warning" not in big
assert words.startswith("Two pictures are attached.") and "where the two differ, the first picture is right" in words
assert "Add nothing, move nothing and remove nothing." in words and "scorch marks" in words
assert "the same painting, only sharper" in words and "every fire, flame and glow" in words
assert "The place:" not in words and "grain of wood" not in words and words.endswith(g._MAP_NEVER)   # nothing to add is named
assert shape == "3:2" and sent == plan_png and more["size"] == "4K" and more["patience"] == 150 and more["tries"] == 2
assert len(more["before"]) == 1 and Image.open(io.BytesIO(more["before"][0][0])).size == (2048, 1374)
assert len(pictures) == 2 and all(Image.open(io.BytesIO(b)).format == "JPEG" for b in pictures)
kept_big = g._map_rec(big["name"])
assert kept_big["enlarged"] is True and kept_big["of"] == first and kept_big["changed"] == [] and kept_big["plan"] == checked
assert g._painted_today()[0] == had + 1
assert {m["name"]: m.get("enlarges") for m in g.map_proof()[0]["maps"]}[big["name"]] == first
assert g.map_proof(big["name"])[0]["enlarges"] == first and "fix" not in g.map_proof(big["name"])[0]
forgets.append((8, 2, 10, 4, (250, 250, 250)))                                        # the stools are gone from the larger painting
lost, pictures = g.enlarge_map(first)
assert lost["changed"] == [{"squares": "I3-J4", "only": [7.5, 1.5, 3.0, 3.0]}], lost["changed"]
assert "differs from the smaller one in 1 place:" in lost["next"] and "boxed in orange" in lost["next"] and "warning" not in lost
assert f"take: {first}" in lost["next"]
assert g._map_rec(lost["name"])["changed"] == [[8.0, 2.0, 10.0, 4.0]]
proof = Image.open(io.BytesIO(pictures[1])).convert("RGB")                            # the place is boxed on the proof
edge = proof.getpixel((20 + int(7.5 * 1024 / 12), 20 + int(3 * 1024 / 12)))
assert edge[0] > 200 and 80 < edge[1] < 170 and edge[2] < 90, edge
# what the larger painting has lost is put back with the smaller painting's own paint: the painter is not asked,
# nothing counts toward the day's limit, and outside the patch the larger painting is left as it was
had, calls_so_far = g._painted_today()[0], len(asked)
back, pictures = g.paint_map(of=lost["name"], only=[lost["changed"][0]["only"]], take=first)
assert back["painted"] is False and back["taken_from"] == first and back["corrects"] == lost["name"], back
assert back["painted_size"] == [5056, 3392] and back["fenced"] == ["H2-K5"] and "a little softer" in back["next"], back
assert len(asked) == calls_so_far and g._painted_today()[0] == had and len(pictures) == 2
assert os.path.exists(os.path.join(g.MAP_DIR, back["name"])) and not os.path.exists(os.path.join(g.ART_DIR, back["name"]))
whole = Image.open(os.path.join(g.MAP_DIR, back["name"])).convert("RGB")
blank = Image.open(os.path.join(g.ART_DIR, lost["name"])).convert("RGB")
big_sq = lambda x, y: (int(x * 5056 / 12), int(y * 3392 / 8))  # noqa: E731
assert far(blank.getpixel(big_sq(9, 3)), (250, 250, 250)) < 12 < far(before_im.getpixel(sq(9, 3)), (250, 250, 250))
assert far(whole.getpixel(big_sq(9, 3)), before_im.getpixel(sq(9, 3))) < 12            # the stools are back
for x, y in ((5, 5), (2.5, 3), (11.5, 7), (6.5, 3), (9, 5.5)):                          # and nothing else has changed
    assert far(whole.getpixel(big_sq(x, y)), blank.getpixel(big_sq(x, y))) < 12, (x, y)
kept_back = g._map_rec(back["name"])
assert kept_back["took"] == first and kept_back["of"] == lost["name"] and kept_back["fenced"] == [[7.5, 1.5, 10.5, 4.5]]
assert g.map_proof(back["name"])[0]["taken_from"] == first and "fix" not in g.map_proof(back["name"])[0]
assert g.finish_map(back["name"], px_per_square=50)[0]["size"] == [600, 400]          # every tool finds it where it is kept
assert g.paint_map(of=back["name"], only=[[8, 2, 2, 2]], plan_only=True)[0]["painted"] is False
same_size, _ = g.paint_map(of=first, redo=[5], take=third)                             # and between two paintings of one size
assert same_size["taken_from"] == third and "softer" not in same_size["next"] and same_size["painted_size"] == [2528, 1696]
assert far(Image.open(os.path.join(g.MAP_DIR, same_size["name"])).convert("RGB").getpixel(sq(2.5, 3)), (255, 0, 255)) < 12
by_name = g.open_sealed("x", "call: paint_map " + json.dumps({"of": lost["name"], "only": [[7.5, 1.5, 3, 3]], "take": first}))
assert by_name["taken_from"] == first and len(by_name["_pictures"]) == 2
for wrong, why in (({"of": lost["name"], "take": first, "fix": "Put the stools back."}, "`take` fills fenced patches"),
                   ({"of": lost["name"], "only": [[8, 2, 2, 2]], "take": lost["name"]}, "another painting of the same map"),
                   ({"of": lost["name"], "only": [[8, 2, 2, 2]], "take": "0" * 32 + ".png"}, "No table map is kept"),
                   ({"of": back["name"], "size": "4K"}, "nothing to enlarge at 4K")):
    try:
        (g.enlarge_map(back["name"]) if "size" in wrong else g.paint_map(**wrong))
        raise AssertionError(f"a bad take was let through: {wrong}")
    except g.GameError as ex:
        assert why in str(ex), ex
forgets.append((4, 4, 4.5, 4.5, tuple(v + 45 for v in floor)))                        # half a square a shade paler is let pass
assert g.enlarge_map(first)[0]["changed"] == lost["changed"]
forgets[-1] = (4, 4, 4.5, 4.5, (250, 250, 250))                                       # but not half a square that has gone
assert [c["squares"] for c in g.enlarge_map(first)[0]["changed"]] == ["I3-J4", "E5-E5"]
forgets.clear()
moved = dict(crypt, shapes=[dict(s, rect=[3, 2, 1, 2]) if s["name"] == "Stone coffin" else s for s in crypt["shapes"]])
relaid, _ = g.enlarge_map(first, plan=moved)                                          # the plan brought into line with the painting
assert [s["at"] for s in g._map_rec(relaid["name"])["plan"]["shapes"] if s["name"] == "Stone coffin"] == [[3, 2, 1, 2]]
assert asked[-1][2] == g._plan_picture(g._plan_check(moved))[0] != plan_png
for wrong, why in (({"name": big["name"]}, "nothing to enlarge at 4K"), ({"name": first, "size": "8K"}, "size is 2K or 4K"),
                   ({"name": first, "size": "2K"}, "nothing to enlarge at 2K"), ({"name": "0" * 32 + ".png"}, "No table map is kept"),
                   ({"name": first, "plan": dict(crypt, width=14)}, "same width and height")):
    try:
        g.enlarge_map(**wrong)
        raise AssertionError(f"enlarge_map took {wrong}")
    except g.GameError as ex:
        assert why in str(ex), ex
g._gemini_image = magenta                                                             # a painter that draws something else, and small
odd, _ = g.enlarge_map(first)
assert "hardly larger" in odd["warning"] and "may have drawn the map afresh" in odd["warning"] and len(odd["changed"]) == 1
assert odd["changed"][0]["only"] == [0.0, 0.0, 12.0, 8.0]
g._gemini_image = larger
by_name = g.open_sealed("x", f'call: enlarge_map {{"name": "{first}"}}')
assert by_name["enlarges"] == first and len(by_name["_pictures"]) == 2 and by_name["changed"] == []
same = Image.open(os.path.join(g.ART_DIR, first)).convert("RGB")
assert g._map_changes(g._map_rec(first), same, same) == {"places": [], "count": 0, "share": 0.0}
# a painting whose squares are small says that it can be enlarged; one whose squares are large does not
g._gemini_image = stand_in
wide = {"width": 60, "height": 40, "ground": "grass", "shapes": [{"name": "Old oak tree", "circle": [30, 20, 3]}]}
meadow = g.paint_map("Meadow", wide)[0]
assert "A square of this painting is only 42 pixels" in meadow["next"]
try:
    g.paint_map(of=first, only=[[8, 2, 2, 2]], take=meadow["name"])                    # a painting of some other map
    raise AssertionError("paint was taken from a map of another size")
except g.GameError as ex:
    assert "another painting of the same map" in str(ex)
assert "enlarge_map" not in g.paint_map("Crypt", crypt)[0]["next"]
# a closer look lists only the shapes that lie in it, and the columns of a wide map are lettered as a spreadsheet's
near = g.map_proof(second, crop=[1, 1, 4, 4])[0]["shapes"]
assert "5. Stone coffin (C3-C4)" in near and not any("Wooden stools" in s or "Inner wall" in s for s in near)
assert len(g.map_proof(second)[0]["shapes"]) == 9
assert [g._col(x) for x in (0, 25, 26, 51, 52, 77, 78, 99)] == ["A", "Z", "AA", "AZ", "BA", "BZ", "CA", "CV"]
assert g._label(83, 55) == "CF56"
# the request itself: an earlier painting first, then the plan, then the words; a larger picture asked for by size;
# and the finished picture taken, not a sketch the painter made on the way
import base64  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402
calls = []


class _Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return __import__("json").dumps(self.body).encode()


def fake_urlopen(req, timeout=0):
    body = __import__("json").loads(req.data.decode())
    calls.append((req.full_url, body, timeout, dict(req.header_items())))
    if body.get("generationConfig", {}).get("imageConfig", {}).get("imageSize") == "9K":
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error": {"message": "bad size"}}'))
    pic = lambda b: {"mimeType": "image/jpeg", "data": base64.b64encode(b).decode()}  # noqa: E731
    return _Reply({"candidates": [{"content": {"parts": [{"inlineData": pic(b"sketch"), "thought": True}, {"text": "done"},
                                                         {"inlineData": pic(b"finished")}]}}]})


real_open, urllib.request.urlopen = urllib.request.urlopen, fake_urlopen
data, kind, model = real_painter("paint it", "3:2", b"PLAN", "", size="2k", before=((b"EARLIER", "image/jpeg"),), patience=7)
url, body, waited, headers = calls[-1]
parts = body["contents"][0]["parts"]
assert (data, kind, model) == (b"finished", "image/jpeg", "gemini-3-pro-image") and waited == 7 and len(calls) == 1
assert [list(part)[0] for part in parts] == ["inline_data", "inline_data", "text"] and parts[2]["text"] == "paint it"
assert [base64.b64decode(part["inline_data"]["data"]) for part in parts[:2]] == [b"EARLIER", b"PLAN"]
assert body["generationConfig"]["imageConfig"] == {"aspectRatio": "3:2", "imageSize": "2K"}
assert "test-key-not-real" not in url and "test-key-not-real" in headers.values()
calls.clear()
assert real_painter("paint it", "1:1", size="9K")[0] == b"finished"                   # a size it refuses: the usual picture is asked for
assert len(calls) == 2 and calls[1][1]["generationConfig"]["imageConfig"] == {"aspectRatio": "1:1"}
calls.clear()
assert real_painter("paint it", "1:1")[0] == b"finished" and calls[0][2] == 90 and len(calls[0][1]["contents"][0]["parts"]) == 1


def refuses(req, timeout=0):                                                          # every painter is down
    calls.append(req.full_url)
    raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, io.BytesIO(b'{"error": {"message": "overloaded"}}'))


calls.clear()
urllib.request.urlopen = refuses
for tries, asked_of in ((2, 2), (0, 5)):                                              # a table map asks two painters, a fight map all
    try:
        real_painter("paint it", "1:1", tries=tries)
        raise AssertionError("a picture came from a painter that was down")
    except g.GameError as ex:
        assert "did not paint" in str(ex) and "overloaded" in str(ex)
    assert len(calls) == asked_of and "gemini-3-pro-image:" in calls[0], calls
    calls.clear()
urllib.request.urlopen = real_open
g._gemini_image = real_painter
os.environ.pop("GEMINI_API_KEY"), os.environ.pop("PUBLIC_URL")

print("all engine checks passed")
