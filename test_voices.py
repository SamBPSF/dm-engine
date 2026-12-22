"""Checks on spoken scenes, with both voice services played by stand-ins. Run with: python test_voices.py"""
import base64
import io
import json
import os
import tempfile
import time
import urllib.error
import urllib.request

os.environ["DATA_DIR"] = tempfile.mkdtemp()
for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ELEVENLABS_API_KEY", "PUBLIC_URL", "RAILWAY_PUBLIC_DOMAIN"):
    os.environ.pop(k, None)
import engine as g  # noqa: E402
import voices as v  # noqa: E402

v.RETRY_WAITS = (0, 0)
calls, broken = [], {}


class Reply(io.BytesIO):
    pass


def stand_in(req, timeout=0):
    url, body = req.full_url, json.loads(req.data)
    calls.append((url, body, dict(req.header_items())))
    for part, left in list(broken.items()):
        if part in url and left:
            broken[part] = left[1:]
            raise urllib.error.HTTPError(url, left[0], "no", {}, io.BytesIO(b'{"error": {"message": "not today"}}'))
    if url.endswith("/v1beta/voices"):
        return Reply(json.dumps({"id": "voice_" + body["voice"]["display_name"]}).encode())
    if "generateContent" in url:
        blob = {"mimeType": "audio/L16;rate=24000", "data": base64.b64encode(b"\0\1" * 2400).decode()}
        return Reply(json.dumps({"candidates": [{"content": {"parts": [{"inlineData": blob}]}}]}).encode())
    if url.endswith("/design"):
        return Reply(json.dumps({"previews": [{"generated_voice_id": "draft"}]}).encode())
    if url.endswith("/text-to-voice"):
        return Reply(json.dumps({"voice_id": "made-" + body["voice_name"][3:].replace(" ", "")}).encode())
    return Reply(b"ID3 sound")


def refused(fn, *words):
    try:
        fn()
    except g.GameError as e:
        assert all(w in str(e) for w in words), e
        return str(e)
    raise AssertionError("it should have been refused")


def finished(link):
    for _ in range(400):
        s = v.scene(link.rsplit("/", 1)[1])
        if all(any(k in x for k in ("file", "error", "said")) for t in s["takes"].values() for x in t["lines"]) and s["lines"]:
            return s
        time.sleep(0.02)
    raise AssertionError("never finished")


urllib.request.urlopen = stand_in
script = json.load(open("voice_scene.json", encoding="utf-8"))
assert {x["who"] for x in script["lines"]} == set(script["cast"]) and all(x["text"] for x in script["lines"])
assert all(20 <= len(p["voice"]) <= 1000 for p in script["cast"].values())      # ElevenLabs' limits on a description

refused(v.voice_test, "GEMINI_API_KEY")
os.environ["GEMINI_API_KEY"] = "secret-g"
refused(v.voice_test, "PUBLIC_URL")
os.environ["PUBLIC_URL"] = "https://engine.test"

# Gemini alone: a voice made for each speaker, every line spoken in its own speaker's voice, bare samples made playable
first = v.voice_test()
s = finished(first["link"])
take = s["takes"]["gemini"]
assert first["performed"] and all(x["file"].endswith(".wav") for x in take["lines"]) and len(take["lines"]) == len(script["lines"])
assert open(os.path.join(v.VOICE_DIR, take["lines"][0]["file"]), "rb").read(4) == b"RIFF"
spoken = [c for c in calls if "generateContent" in c[0]]
want = {x["text"]: "voice_DM " + x["who"] for x in script["lines"]}


def says(c):
    return c[1]["contents"][0]["parts"][0]["text"], c[1]["generationConfig"]["speechConfig"]["voiceConfig"]["voice"]


assert dict(map(says, spoken)) == want and len(spoken) == len(want)
assert "secret-g" not in json.dumps([(c[0], c[1]) for c in calls]) and "secret-g" not in json.dumps(s)
assert "for_the_dm_only" in first and "ring" not in json.dumps(s) and "cast" not in s      # the page is never told the secrets

# the player answers, and the same voices carry on; a newcomer is given a voice of their own
n = len(calls)
out = v.voice_reply([{"who": "candlewright", "text": "How rude.", "style": "hurt"}, {"who": "narrator", "text": "It is dark."}],
                    player_said="I blow out the candle.")
s = finished(out["link"])
new = s["lines"][len(script["lines"]):]
assert out["link"] == first["link"] and [x["who"] for x in new] == ["You", "The Candlewright", "Narrator"] and new[0]["said"]
assert dict(map(says, calls[n:])) == {"How rude.": "voice_DM The Candlewright", "It is dark.": "voice_DM Narrator"}
assert "file" not in s["takes"]["gemini"]["lines"][len(script["lines"])]                   # the player is not voiced
refused(lambda: v.voice_reply([{"who": "Tam", "text": "Pell?"}]), "Tam", "cast")
refused(lambda: v.voice_reply([{"who": "Tam", "text": "Pell?"}], cast={"Tam": {"voice": "big"}}), "Describe")
refused(lambda: v.voice_reply([{"who": "Pell", "text": "x" * 1700}]), "Stop sooner")
refused(lambda: v.voice_reply([]), "in order")
n = len(calls)
s = finished(v.voice_reply([{"who": "Tam", "text": "Pell? Is that you?"}], cast={
    "Tam": {"voice": "A huge, gentle ferryman, his voice faint and far away.", "gender": "male"},
    "pell": {"voice": "Somebody else altogether, who must not replace him."}})["link"])
v.voice_reply([{"who": "Tam", "text": "It is cold."}, {"who": "Pell", "text": "I'm here."}])
s = finished(first["link"])
assert len([c for c in calls[n:] if c[0].endswith("/voices")]) == 1 and s["lines"][-1]["text"] == "I'm here."

# starting over uses the opening already made, on a clean page, and spends nothing
n = len(calls)
second = v.voice_test()
s = finished(second["link"])
assert not second["performed"] and second["link"] != first["link"] and len(s["lines"]) == len(script["lines"]) and len(calls) == n
# a fresh one keeps the voices it already has
finished(v.voice_test(again=True)["link"])
assert not [c for c in calls[n:] if c[0].endswith("/voices")]

# with both keys, both perform; a busy service is asked again, and one bad line does not spoil the rest
os.environ["ELEVENLABS_API_KEY"] = "secret-e"
broken["text-to-speech/made-Pell"] = [429, 422]
s = finished(v.voice_test()["link"])
lines = s["takes"]["elevenlabs"]["lines"]
assert sum("error" in x for x in lines) == 1 and sum(x.get("file", "").endswith(".mp3") for x in lines) == len(lines) - 1
assert "not today" in next(x["error"] for x in lines if "error" in x) and "secret-e" not in json.dumps(s)
n = len(calls)
assert v.voice_test()["performed"]                       # an opening with a hole in it is made again, not kept
finished(v.voice_reply([{"who": "Wenna", "text": "Run.", "style": "whispering"}])["link"])
assert "[whispering] Run." in [c[1].get("text") for c in calls[n:]]

# no new voice from Gemini: stock voices stand in, and the page says so
os.remove(os.path.join(v.VOICE_DIR, "voices.json"))
broken.clear()
broken["/v1beta/voices"] = [403] * 9
s = finished(v.voice_test(again=True)["link"])
assert all("Stock voice" in x["note"] for x in s["takes"]["gemini"]["lines"])
broken.clear()

# a line the engine was making when it restarted is given up on, so the page does not wait for ever
last = v._read("last_test.json", {})["token"]
v._add(last, [{"who": "Pell", "text": "Hello?"}])
assert "asked" in v.scene(last)["takes"]["gemini"]["lines"][-1]
v.STALE = -1
assert "interrupted" in v.scene(last)["takes"]["gemini"]["lines"][-1]["error"]
v.STALE = 600

os.environ["VOICE_DAILY_CHARACTERS"] = "100"
n = len(calls)
refused(lambda: v.voice_test(again=True), "limit of 100")
assert len(calls) == n and v.scene("../engine") is None and v.scene("0" * 32) is None
os.environ.pop("VOICE_DAILY_CHARACTERS")
assert g.open_sealed("any", 'call: voice_reply {"lines": [{"who": "Pell", "text": "Hm."}]}')["playing"]   # from a chat with an old tool list
time.sleep(0.3)
print("all voice checks passed")
