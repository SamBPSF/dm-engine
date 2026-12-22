"""Spoken scenes for the DM engine: a narrator and a separate voice for each character.

A scene is a script: a list of lines, each with who says it, the words, and how to say them. Each speaker has
a written description of how they sound. The first time a service meets a description it creates a voice from
it, and the engine keeps that voice, so a character sounds the same every time they speak.

Each line is its own request. The page at /listen/<token> plays them in order and starts as soon as the first
is ready, so nobody waits for a whole scene to be made. The page stays open: when the player answers, the DM
writes what happens next and voice_reply adds it, and the page plays that too.

Settings (environment variables):
  GEMINI_API_KEY          already used for painting; the same key speaks.
  ELEVENLABS_API_KEY      optional. With it, the test scene is performed by ElevenLabs too.
  VOICE_DAILY_CHARACTERS  most characters to have spoken in a day, both services together. Default 40000.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor

import engine
from engine import GameError

VOICE_DIR = os.path.join(engine.DATA_DIR, "voice")
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_MODEL = "gemini-3.8-flash-tts"
ELEVEN = "https://api.elevenlabs.io/v1"
ELEVEN_MODEL = "eleven_v3"
NAMES = {"gemini": "Gemini", "elevenlabs": "ElevenLabs"}
RETRY_WAITS = (4, 12, 30)                    # seconds to wait when a service says it is being asked too fast
_TOKEN = re.compile(r"[0-9a-f]{32}")
_lock = threading.RLock()


def _key(service: str) -> str:
    if service == "gemini":
        return engine._gemini_key()
    for k, v in os.environ.items():
        if k.strip().upper() == "ELEVENLABS_API_KEY" and v.strip():
            return v.strip()
    return ""


def available() -> list[str]:
    return [s for s in NAMES if _key(s)]


# ---------------------------------------------------------------- small files

def _path(name: str) -> str:
    os.makedirs(VOICE_DIR, exist_ok=True)
    return os.path.join(VOICE_DIR, name)


def _read(name: str, default):
    try:
        with open(_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(name: str, value) -> None:
    path = _path(name)
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False)
    os.replace(path + ".new", path)


def _spend(characters: int) -> None:
    """Count characters toward the day's limit, or refuse before anything is sent."""
    limit = int(os.environ.get("VOICE_DAILY_CHARACTERS", "") or 40000)
    with _lock:
        day = time.time() - 86400
        spent = [e for e in _read("spent.json", []) if e[0] > day]
        used = sum(e[1] for e in spent)
        if used + characters > limit:
            raise GameError(f"The engine has had {used} characters spoken in the last day and this needs "
                            f"{characters} more, past its limit of {limit} (VOICE_DAILY_CHARACTERS).")
        _write("spent.json", spent + [[time.time(), characters]])


# ---------------------------------------------------------------- the services

def _post(service: str, url: str, body: dict, patience: int = 60) -> bytes:
    """Send one request and return the answer. The key travels in a header and is never part of an error."""
    head = {"gemini": "x-goog-api-key", "elevenlabs": "xi-api-key"}[service]
    for wait in RETRY_WAITS + (None,):
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={head: _key(service), "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=patience) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and wait is not None:
                time.sleep(wait)
                continue
            said = e.read().decode("utf-8", "ignore")
            try:
                found = json.loads(said)
                found = found.get("error") or found.get("detail") or found
                said = found.get("message") if isinstance(found, dict) else str(found)
            except (ValueError, AttributeError):
                pass
            raise GameError(f"{NAMES[service]} refused ({e.code}): {str(said)[:240]}")
        except (urllib.error.URLError, OSError) as e:
            if wait is None:
                raise GameError(f"{NAMES[service]} could not be reached: {type(e).__name__}.")
            time.sleep(1)
    raise GameError(f"{NAMES[service]} did not answer.")


def _as_wav(data: bytes, mime: str) -> bytes:
    """Bare sound samples with the heading a browser needs. A finished WAV passes through untouched."""
    if data[:4] == b"RIFF":
        return data
    rate = re.search(r"rate=(\d+)", mime or "")
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(rate.group(1)) if rate else 24000)
        w.writeframes(data)
    return out.getvalue()


def _create_voice(service: str, name: str, part: dict) -> str:
    """Have the service make a voice from its description, and return the voice's id."""
    if service == "gemini":
        made = json.loads(_post(service, f"{GEMINI}/voices", {"store": True, "voice": {
            "model": GEMINI_MODEL, "type": "prompted", "display_name": f"DM {name}"[:60],
            "gender": part.get("gender", ""), "language_code": "en-GB", "prompted": {"input": part["voice"]}}}))
        id = made.get("id") or (made.get("voice") or {}).get("id") or ""
    else:
        drafts = json.loads(_post(service, f"{ELEVEN}/text-to-voice/design", {
            "voice_description": part["voice"][:1000], "model_id": "eleven_ttv_v3", "auto_generate_text": True}, 120))
        first = (drafts.get("previews") or [{}])[0].get("generated_voice_id")
        if not first:
            raise GameError("ElevenLabs answered without a voice.")
        id = json.loads(_post(service, f"{ELEVEN}/text-to-voice", {
            "voice_name": f"DM {name}"[:60], "voice_description": part["voice"][:1000],
            "generated_voice_id": first})).get("voice_id", "")
    if not id:
        raise GameError(f"{NAMES[service]} answered without a voice.")
    return id


def voice_for(service: str, name: str, part: dict) -> tuple[str, str]:
    """The voice for a speaker, created once and kept: its id, and a note if a stock voice had to stand in."""
    mark = hashlib.sha256(f"{service}|{name}|{part['voice']}".encode()).hexdigest()[:24]
    with _lock:
        kept = _read("voices.json", {})
    if mark in kept:
        return kept[mark]["id"], ""
    try:
        id = _create_voice(service, name, part)
    except GameError as e:
        if service == "gemini" and part.get("fallback"):      # Gemini has stock voices to fall back on
            return part["fallback"], f"Stock voice {part['fallback']}, because a new one could not be made. {e}"
        raise
    with _lock:
        kept = _read("voices.json", {})
        kept[mark] = {"id": id, "service": service, "name": name, "made": int(time.time())}
        _write("voices.json", kept)
    return id, ""


def speak(service: str, voice: str, line: dict) -> tuple[bytes, str]:
    """One line, spoken: the sound, and the kind of file it is."""
    if service == "gemini":
        reply = json.loads(_post(service, f"{GEMINI}/models/{GEMINI_MODEL}:generateContent", {
            "contents": [{"role": "user", "parts": [
                {"text": line["text"], "speech_metadata": {"style": line.get("style") or "natural"}}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"voice": voice}}}}))
        for cand in reply.get("candidates", []):
            for part in (cand.get("content") or {}).get("parts", []):
                blob = part.get("inlineData") or part.get("inline_data")
                if blob and blob.get("data"):
                    return _as_wav(base64.b64decode(blob["data"]), blob.get("mimeType", "")), "wav"
        raise GameError("Gemini answered without any sound.")
    # ElevenLabs takes its direction from a few words in square brackets ahead of the line
    how = line["tags"] if "tags" in line else f"[{line['style'][:60]}]" if line.get("style") else ""
    words = f"{how} {line['text']}".strip()
    return _post(service, f"{ELEVEN}/text-to-speech/{voice}?output_format=mp3_44100_128",
                 {"text": words, "model_id": ELEVEN_MODEL}), "mp3"


# ---------------------------------------------------------------- performing a scene

STALE = 600                                  # seconds after which a line still not made never will be
TURN_LINES, TURN_CHARACTERS = 14, 1600       # the most the DM may say before the player gets to answer


def _set(token: str, service: str, i: int, made: dict) -> None:
    with _lock:
        scene = _read(token + ".json", None)
        if scene:
            scene["takes"][service]["lines"][i] = made
            _write(token + ".json", scene)


def _add(token: str, lines: list[dict]) -> int:
    """Put lines at the end of a scene, to be made. Returns where they start."""
    with _lock:
        scene = _read(token + ".json", None)
        start = len(scene["lines"])
        scene["lines"] += [{"who": x["who"], "text": x["text"], **({"said": True} if x.get("said") else {})} for x in lines]
        for take in scene["takes"].values():
            take["lines"] += [{"said": True} if x.get("said") else {"asked": time.time()} for x in lines]
        _write(token + ".json", scene)
    return start


def _perform(token: str, service: str, start: int, lines: list[dict], cast: dict) -> None:
    """Make some lines of a scene with one service. Runs in the background; the page watches them arrive."""
    began = time.time()

    def one(i: int) -> None:
        line = lines[i]
        try:
            voice = found[line["who"]].result()
            data, ext = speak(service, voice[0], line)
            name = f"{secrets.token_hex(16)}.{ext}"
            with open(_path(name), "wb") as f:
                f.write(data)
            made = {"file": name, "seconds": round(time.time() - began, 1)}
            if voice[1]:
                made["note"] = f"{line['who']}: {voice[1]}"
        except Exception as e:
            made = {"error": str(e) if isinstance(e, GameError) else f"Something went wrong ({type(e).__name__})."}
        _set(token, service, start + i, made)

    speakers = {x["who"] for x in lines if not x.get("said")}
    with ThreadPoolExecutor(4) as casting, ThreadPoolExecutor(4) as pool:
        found = {who: casting.submit(voice_for, service, who, cast[who]) for who in speakers}
        list(pool.map(one, [i for i, x in enumerate(lines) if not x.get("said")]))


def _start(token: str, services: list[str], lines: list[dict], cast: dict) -> None:
    start = _add(token, lines)
    for s in services:
        threading.Thread(target=_perform, args=(token, s, start, lines, cast), daemon=True).start()


def _link(token: str) -> str:
    base = engine._public_base()
    if not base:
        raise GameError("The engine does not know its own address. Set PUBLIC_URL.")
    return f"{base}/listen/{token}"


def _script() -> dict:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice_scene.json"), encoding="utf-8") as f:
        return json.load(f)


def voice_test(again: bool = False) -> dict:
    """Have the test scene performed by every voice service the engine has a key for, and return a private
    page to hear it on, with what the DM needs to carry the scene on from there. The opening already made is
    used again, free, unless again=true; either way the scene starts over at the opening."""
    services = available()
    if not services:
        raise GameError("No voice service is set up. The engine needs GEMINI_API_KEY or ELEVENLABS_API_KEY.")
    _link("")
    script = _script()
    lines, cast = script["lines"], script["cast"]
    mark = hashlib.sha256(json.dumps([lines, cast, services], sort_keys=True).encode()).hexdigest()
    last = _read("last_test.json", {})
    old = scene(last.get("token", "")) if last.get("mark") == mark and not again else None
    whole = bool(old) and all(x.get("file") for t in old["takes"].values() for x in t["lines"][:len(lines)])
    token = secrets.token_hex(16)
    fresh = {"title": script["title"], "cast": cast, "lines": [],
             "takes": {s: {"name": NAMES[s], "lines": []} for s in services}}
    if whole:                                              # the same opening, on a clean page
        fresh["lines"] = old["lines"][:len(lines)]
        for s in services:
            fresh["takes"][s]["lines"] = old["takes"][s]["lines"][:len(lines)]
    else:
        _spend(sum(len(x["text"]) for x in lines) * len(services))
    _write(token + ".json", fresh)
    _write("last_test.json", {"mark": mark, "token": token})
    if not whole:
        _start(token, services, lines, cast)
    return {"link": _link(token), "performed": not whole, "services": services,
            "tell_player": ("Give the player this link to open and keep open. It plays the opening. Tell them to come "
                            "back here when it ends and say or type what they do, in their own words."
                            + ("" if "elevenlabs" in services else
                               " Only Gemini performs: ELEVENLABS_API_KEY on the engine would let them hear both.")),
            "opening_already_heard": [f"{x['who']}: {x['text']}" for x in lines],
            "for_the_dm_only": script["for_the_dm_only"], "how_to_reply": HOW_TO_REPLY}


HOW_TO_REPLY = (
    "Each time the player says what they do, decide what happens and call voice_reply with only the next beat. "
    "The page plays it by itself. "
    "Write for the ear: usually three to seven lines and under 120 words, most of it people talking. One or two "
    "sentences to a line. Give every line a `style`, a few words on how it is said. "
    "Stop the moment the player could answer or act, on something said or done to them, never on a menu of "
    "options. Never speak, decide or feel for the player's character. Let what they said change things: answer "
    "their actual words, and let clever ideas work. "
    "The player rolls their own dice. When a roll is needed, end the lines there, then ask for it in the chat and "
    "wait; the next voice_reply plays the result. "
    "In the chat write only what the page cannot say: the roll you need, or nothing but a line such as 'Your "
    "turn.' Do not print the spoken words there. Do not write them out before calling the tool either.")


def voice_reply(lines: list[dict], player_said: str = "", cast: dict | None = None) -> dict:
    """Play the DM's next beat in the voice test on the page the player has open. lines: [{who, text, style}].
    player_said: what the player just said or did, shown on the page. cast: {name: {voice, gender}} for
    anyone who has not spoken before."""
    last = _read("last_test.json", {})
    kept = _read(last.get("token", "none") + ".json", None)
    if not kept:
        raise GameError("No voice test is open. Call voice_test first.")
    token, services = last["token"], [s for s in kept["takes"] if _key(s)]
    if not services:
        raise GameError("The engine no longer has a key for the services in this test.")
    people = dict(kept["cast"])
    for name, part in (cast or {}).items():
        if not isinstance(part, dict) or len(str(part.get("voice", ""))) < 20:
            raise GameError(f"Describe how {name} sounds, in a sentence or two: cast: {{\"{name}\": {{\"voice\": "
                            "\"...\", \"gender\": \"female\"}}. Age, pitch, accent and manner.")
        known = next((k for k in people if k.lower() == str(name).strip().lower()), None)
        if not known:                                      # somebody already cast keeps the voice they have
            people[str(name).strip()[:40]] = {"voice": str(part["voice"])[:1000], "gender": str(part.get("gender", ""))}
    if not isinstance(lines, list) or not lines:
        raise GameError("lines is a list, in order: [{who, text, style}, ...].")
    ready = []
    for x in lines:
        text = " ".join(str(x.get("text", "")).split()) if isinstance(x, dict) else ""
        if not text:
            raise GameError("Every line needs `who` and `text`.")
        wanted = str(x.get("who", "")).strip().lower()
        who = next((k for k in people if k.lower() == wanted or k.lower() == "the " + wanted), None)
        if not who:
            raise GameError(f"Nobody called '{x.get('who')}' has a voice. Known: {', '.join(people)}. Add a new "
                            "speaker with cast.")
        ready.append({"who": who, "text": text, "style": " ".join(str(x.get("style", "")).split())[:120]})
    letters = sum(len(x["text"]) for x in ready)
    if len(ready) > TURN_LINES or letters > TURN_CHARACTERS:
        raise GameError(f"That is {len(ready)} lines and {letters} characters. Stop sooner and let the player answer: "
                        f"at most {TURN_LINES} lines and {TURN_CHARACTERS} characters.")
    _spend(letters * len(services))
    with _lock:
        now = _read(token + ".json", kept)
        now["cast"] = people
        _write(token + ".json", now)
    said = " ".join(str(player_said).split())[:600]
    _start(token, services, ([{"who": "You", "text": said, "said": True}] if said else []) + ready, people)
    return {"playing": True, "lines": len(ready), "link": _link(token),
            "next": "The page is playing it. In the chat, ask for a roll if one is needed, or just say it is their turn."}


def scene(token: str) -> dict | None:
    """What the listening page needs to know, or None if there is no such scene."""
    found = _read(token + ".json", None) if _TOKEN.fullmatch(token) else None
    if not found:
        return None
    found.pop("cast", None)
    for take in found["takes"].values():
        for x in take["lines"]:
            if "asked" in x and time.time() - x["asked"] > STALE:      # the engine restarted while making it
                x.pop("asked")
                x["error"] = "This line was interrupted."
    return found
