"""Checks on other people playing here: that each has a space of their own and nobody can reach another's.
Run with: python test_players.py"""
import asyncio
import concurrent.futures as cf
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

DATA = tempfile.mkdtemp()
os.environ.update(DATA_DIR=DATA, PUBLIC_URL="https://table.example", GEMINI_API_KEY="stand-in", GEMINI_DAILY_IMAGES="5")
os.environ.pop("RAILWAY_PUBLIC_DOMAIN", None)
import engine as g  # noqa: E402
import players as p  # noqa: E402


def refused(fn, *args, **kwargs) -> str:
    try:
        fn(*args, **kwargs)
    except g.GameError as e:
        return str(e)
    raise AssertionError(f"{fn.__name__} was allowed")


def key_of(invite: dict) -> str:
    return invite["link"].rsplit("/", 1)[1]


# ------------------------------------------------------------- the owner's list

ann, bob = p.invite_player("Ann"), p.invite_player("  Bob   Lee ", pictures_a_day=2)
assert ann["link"].startswith("https://table.example/play/") and key_of(ann).isalnum() and len(key_of(ann)) == 32
assert ann["pictures_a_day"] == 10 and bob["pictures_a_day"] == 2 and bob["player"] == "Bob Lee"
assert p.who_has(key_of(ann))["id"] == "ann" and p.who_has(key_of(bob))["id"] == "bob-lee"
assert p.who_has("0" * 32) is None and p.who_has("") is None and p.who_has("x" * 5000) is None
for folder, _, files in os.walk(DATA):                       # only a fingerprint of a key is ever kept
    for f in files:
        assert key_of(ann).encode() not in open(os.path.join(folder, f), "rb").read(), f

# A second Ann is not handed the first one's games, and a lost link can be replaced.
assert "already a Ann" in refused(p.invite_player, "ann") and "Links are shown only once" in refused(p.invite_player, "ANN")
again = p.invite_player("ann", new_link=True)
assert p.who_has(key_of(ann)) is None and p.who_has(key_of(again))["id"] == "ann" and again["pictures_a_day"] == 10
ann = again
odd = p.invite_player("Мария")
assert p.who_has(key_of(odd))["name"] == "Мария" and "already" in refused(p.invite_player, "мария")
assert "name" in refused(p.invite_player, "   ") and "Invited: Ann, Bob Lee" in refused(p.cancel_player, "Zoe")

# -------------------------------------------------------- a space for each of them

WHO = {"": "owner", "ann": "ann", "bob-lee": "bob"}
for who, tag in WHO.items():
    with g.as_player(who):
        g.library_save(f"{tag} hero", {"max_hp": 20, "ac": 14, "level": 1, "class": "Fighter"})
        g.create_campaign("game", f"{tag} world", description=f"the world of {tag}", tone="grim", character=f"{tag} hero")
        g.seal("game", "villain", f"secret of {tag}")
        g.lore_add("shared name", f"book of {tag}", f"The {tag} dragon sleeps under the hill. " * 30)
        g.journal_note("game", [{"text": f"{tag} owes the miller", "about": ["miller"]}])
        g.snapshot("check", 0)
for who, tag in WHO.items():
    with g.as_player(who):
        others = [t for t in WHO.values() if t != tag]
        seen = json.dumps([g.list_campaigns(), g.campaign_setup_guide()["saved_settings"], g.character_library(),
                           g.open_sealed("game", "villain"), g.lore_shelf("shared name"), g.journal_search("game"),
                           g.lore_search("shared name", "dragon"), g.author_brief("game")])
        assert f"secret of {tag}" in seen and f"book of {tag}" in seen and f"{tag} hero" in seen
        assert not any(f"of {t}" in seen or f"{t} hero" in seen or f"{t} owes" in seen for t in others), tag
        assert len([b for b in g.list_backups()["backups"] if b["reason"] == "check"]) == 1
        assert g.rules_lookup("fireball")["results"]
assert g.PLAYER.get() == "" and os.path.exists(os.path.join(DATA, "engine.db"))       # the owner's stay where they were
assert sorted(os.listdir(os.path.join(DATA, "players"))) == ["ann", "bob-lee"]

# ------------------------------------------------------------ the tools by name

for tool in sorted(g.OWNER_ONLY):
    with g.as_player("ann"):
        said = refused(g.open_sealed, "game", "call: " + tool + ' {"name": "Eve", "title": "x"}')
        assert tool not in said and "map_art" in said, said
assert p._find("Eve") is None
eve = g.open_sealed("game", 'call: invite_player {"name": "Eve"}')                     # the owner's way in, for a chat
assert p.who_has(key_of(eve))["name"] == "Eve"                                         # that has not seen the tool yet
assert [x["player"] for x in g.open_sealed("game", "call: list_players")["players"]] == ["Ann", "Bob Lee", "Eve", "Мария"]

# ------------------------------------------------------------------- pictures

PIXEL = (b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\0\1\0\0\0\1\x08\x06\0\0\0\x1f\x15\xc4\x89\0\0\0\rIDATx\x9cc\xf8\xcf"
         b"\xc0\xf0\x1f\0\x05\x05\x02\0\x93\x1b\xc7\xf8\0\0\0\0IEND\xaeB`\x82")
g._gemini_image = lambda *a, **k: (PIXEL, "image/png", "stand-in")
room = (6, 6, [{"name": "Altar", "kind": "cover", "x": 1, "y": 1, "w": 1, "h": 1}], {})
with g.as_player("bob-lee"):                                 # two a day
    assert "paint" in g.set_battle_map("game", *room)
    first = g.map_art("game", "a crypt")
    assert (first["painted_in_the_last_day"], first["daily_limit"]) == (1, 2)
    g.illustrate("game", "The altar", "a cracked altar")
    assert "limit" in refused(g.map_art, "game", "a crypt") and "limit" in refused(g.illustrate, "game", "More", "more")
    assert "paint" not in g.set_battle_map("game", 7, 6, *room[2:])                    # so none is offered either
    bobs = os.listdir(g._art_dir())
    assert len(bobs) == 2 and g.map_view("game")["svg"]
assert g._painted_today() == (0, 5) and not os.path.exists(os.path.join(g.ART_DIR, bobs[0]))    # none of the owner's
assert open(g.art_file(bobs[0]), "rb").read() and g.art_file("../engine.db") is None and g.art_file("0" * 32 + ".png") is None
with g.as_player("ann"):
    assert "No picture" in refused(g.art_view, bobs[0]) and g._painted_today() == (0, 10)
    g.set_battle_map("game", *room)
    roomy, g.room_for_guests = g.room_for_guests, lambda: False                        # a full disk stops guests only
    assert "limit" in refused(g.map_art, "game", "a crypt")
g.set_battle_map("game", *room)
assert g.map_art("game", "a crypt")["painted"] and g._painted_today() == (1, 5)
g.room_for_guests = roomy
p.invite_player("Bob Lee", pictures_a_day=0, new_link=True)
with g.as_player("bob-lee"):
    g._put("game", "map", "map", {})
    assert "paint" not in g.set_battle_map("game", *room) and g.map_view("game")["svg"]
assert next(x for x in p.list_players()["players"] if x["player"] == "Bob Lee")["pictures"] == "2 of 0 in the last day"

# ------------------------------------------------------- books read in the background

os.makedirs(g.UPLOAD_DIR, exist_ok=True)


def upload(who: str, title: str) -> str:
    path = os.path.join(g.UPLOAD_DIR, title + ".txt")
    with open(path, "w") as f:
        f.write(f"The {title} tells of a drowned bell. " * 40)
    with g.as_player(who):
        return g.submit_book("cellar", title + ".txt", path, "t")["id"]


ids = {who: upload(who, f"tome-{tag}") for who, tag in WHO.items()}
for _ in range(100):
    if all(g._jobs[i]["status"] == "done" for i in ids.values()):
        break
    time.sleep(0.05)
for who, tag in WHO.items():
    with g.as_player(who):
        assert [b["title"] for b in g.lore_shelf("cellar")["books"]] == [f"tome-{tag}"], (who, g.lore_shelf("cellar"))
        assert [j["filename"] for j in g.book_jobs("cellar")] == [f"tome-{tag}.txt"]
waiting = os.path.join(g.UPLOAD_DIR, "late.txt")             # and one that a restart interrupted goes to its owner
open(waiting, "w").write("A late page about the drowned bell. " * 40)
json.dump({"id": "late", "shelf": "cellar", "token": "t", "filename": "late.txt", "path": waiting, "created": time.time(),
           "player": "ann"}, open(waiting + ".job.json", "w"))
assert g.resume_jobs() == 1
for _ in range(100):
    if g._jobs["late"]["status"] == "done":
        break
    time.sleep(0.05)
with g.as_player("ann"):
    assert "late" in [b["title"] for b in g.lore_shelf("cellar")["books"]]
assert "late" not in [b["title"] for b in g.lore_shelf("cellar")["books"]]

# --------------------------------------------------------------- over the web

with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    PORT = s.getsockname()[1]
BASE, OWNER = f"http://127.0.0.1:{PORT}", "owner-key-" + "o" * 40
env = dict(os.environ, PORT=str(PORT), DM_KEY=OWNER, PUBLIC_URL=BASE)
log = open(os.path.join(DATA, "server.log"), "w+")
server = subprocess.Popen([sys.executable, "server.py"], env=env, stdout=log, stderr=subprocess.STDOUT,
                          cwd=os.path.dirname(os.path.abspath(__file__)))
web = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ask(path: str, body: bytes | None = None, **headers) -> tuple[int, str, dict]:
    req = urllib.request.Request(BASE + path, data=body, headers={k.replace("_", "-"): v for k, v in headers.items()})
    try:
        with web.open(req, timeout=60) as r:
            return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)


def rpc(key: str, method: str, params: dict) -> dict:
    owner = key == OWNER
    code, said, _ = ask("/mcp" if owner else f"/play/{key}", json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(), content_type="application/json",
        accept="application/json, text/event-stream", **({"x_api_key": key} if owner else {}))
    return json.loads(said)["result"] if code == 200 else {"http": code}


def tool(key: str, which: str, /, **args) -> dict:
    out = rpc(key, "tools/call", {"name": which, "arguments": args})
    if "http" in out or out.get("isError"):
        return out if "http" in out else {"error": out["content"][0]["text"]}
    return json.loads(out["content"][0]["text"])


try:
    for _ in range(120):
        try:
            if ask("/health")[1] == "dm-engine ok":
                break
        except OSError:
            time.sleep(0.25)
    ann_key = key_of(ann)

    # The page a link opens, and what a dead one says.
    code, page, head = ask(f"/play/{ann_key}", accept="text/html")
    assert code == 200 and "Ann, you're invited" in page and f"{BASE}/play/{ann_key}</code>" in page
    assert head["referrer-policy"] == "no-referrer" and head["cache-control"] == "no-store" and "__" not in page
    assert "stopped working" not in page                     # Claude may read the page too, hidden parts and all
    code, page, _ = ask("/play/" + "0" * 32, accept="text/html")
    assert code == 404 and "stopped working" in page and "invited to play" not in page and "Copy your link" not in page
    tricky = tool(OWNER, "invite_player", name="<img src=x onerror=alert(1)>")
    assert "<img" not in ask(tricky["link"][len(BASE):], accept="text/html")[1]

    # Who may do what.
    owners = {t["name"] for t in rpc(OWNER, "tools/list", {})["tools"]}
    guests = {t["name"] for t in rpc(ann_key, "tools/list", {})["tools"]}
    assert g.OWNER_ONLY < owners and owners - guests == g.OWNER_ONLY, owners ^ guests
    for name in sorted(g.OWNER_ONLY):
        assert "only for the owner" in tool(ann_key, name, name="Mallory", title="x", lines=[])["error"], name
        assert "error" in tool(ann_key, "open_sealed", campaign="game", key=f'call: {name} {{"name": "Mallory"}}')
    assert "Mallory" not in json.dumps(tool(OWNER, "list_players"))
    assert tool(ann_key, "open_sealed", campaign="game", key="villain")["content"] == "secret of ann"
    assert tool(OWNER, "open_sealed", campaign="game", key="villain")["content"] == "secret of owner"
    assert tool(ann_key, "map_view", campaign="game")["svg"]
    assert rpc("0" * 32, "tools/list", {}) == {"http": 403}
    for wrong in ({}, {"x_api_key": "nope"}, {"x_api_key": ann_key}, {"authorization": "Bearer " + ann_key},
                  {"x_api_key": "ключ".encode().decode("latin-1")}):              # a guest's key opens only their link
        assert ask("/mcp", b"{}", **wrong)[0] == 401 and ask("/backup", **wrong)[0] == 401, wrong
    assert ask("/.well-known/oauth-protected-resource")[0] == 404 and ask("/backup", x_api_key=OWNER)[0] == 200
    assert ask(f"/art/{bobs[0]}")[0] == 200 and ask("/art/" + "0" * 32 + ".png")[0] == 404

    # A guest adds a book of their own through an upload link, which dies with their player link.
    link = tool(ann_key, "lore_upload_link", setting="attic")["link"][len(BASE):]
    assert link.startswith("/upload/ann.") and "attic" in ask(link)[1]
    assert ask(link, b"The attic book tells of a brass moth. " * 40, x_filename="moth.txt")[0] == 200
    for _ in range(100):
        if tool(ann_key, "lore_shelf", campaign="attic")["books"]:
            break
        time.sleep(0.05)
    assert [b["title"] for b in tool(ann_key, "lore_shelf", campaign="attic")["books"]] == ["moth"]
    assert not tool(OWNER, "lore_shelf", campaign="attic")["books"]
    secret = link.split(".", 1)[1]
    for bad in ("/upload/bob-lee." + secret, "/upload/" + secret, "/upload/../ann." + secret, "/upload/nobody." + secret):
        assert ask(bad)[0] == 404, bad
    mine = tool(OWNER, "lore_upload_link", setting="attic")["link"][len(BASE):]
    assert ask(mine)[0] == 200 and "." not in mine

    # Everyone at once, with games of the same name.
    keys = {OWNER: "owner", ann_key: "ann"}
    keys[key_of(p.invite_player("Bob Lee", new_link=True))] = "bob"

    def look(key: str) -> bool:
        return tool(key, "open_sealed", campaign="game", key="villain").get("content") == f"secret of {keys[key]}"

    with cf.ThreadPoolExecutor(12) as pool:
        assert all(pool.map(look, [random.choice(list(keys)) for _ in range(300)]))

    # Claude's own way of connecting: the official client, from hello to a tool call.
    async def visit(url: str) -> tuple[set, str]:
        from mcp.client.client import Client
        async with Client(url) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            out = await client.call_tool("open_sealed", {"campaign": "game", "key": "villain"})
            return names, out.content[0].text

    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(k, None)
    names, said = asyncio.run(visit(f"{BASE}/play/{ann_key}"))
    assert names == guests and "secret of ann" in said

    # Cancelled: the link, the page and the upload link all stop, and a new link brings the games back.
    assert tool(OWNER, "cancel_player", name="ann")["cancelled"] == "Ann"
    assert rpc(ann_key, "tools/list", {}) == {"http": 403} and ask(link)[0] == 404
    assert ask(f"/play/{ann_key}", accept="text/html")[0] == 404
    back = key_of(tool(OWNER, "invite_player", name="Ann", new_link=True))
    assert tool(back, "open_sealed", campaign="game", key="villain")["content"] == "secret of ann"
    assert rpc(ann_key, "tools/list", {}) == {"http": 403}

    log.flush()
    said = open(log.name).read()
    assert "/play/..." in said and "/upload/..." in said and "Traceback" not in said, said[-2000:]
    leaks = {name: next(x for x in said.splitlines() if k in x) for name, k in
             (("player", ann_key), ("new link", back), ("upload", secret), ("owner", OWNER)) if k in said}
    assert not leaks, leaks                                  # no keys in the log
finally:
    server.terminate()
    server.wait(10)

print("all player checks passed")
