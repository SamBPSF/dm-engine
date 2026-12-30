# DM Engine

The referee for a solo D&D 5e game run by Claude. It owns the dice the DM rolls, hit points,
spell slots, combat order, hidden villain clocks and the sealed campaign notes, so the
narrating chat cannot fudge any of them.

## Files

- `engine.py`: the rules and saved game state (a SQLite file), plus the lore shelf: the player's own
  setting books, indexed for search in a second file so game backups stay small.
- `playbook.md`, `author.md`, `reviewer.md`, `setup.md`: the instructions the engine hands to the chat
  for running play, writing a campaign, reviewing a session and starting a new game.
- `server.py`: exposes the engine to Claude as tools, locked behind a secret key.
- `voices.py`, `listen.html`, `voice_scene.json`: spoken scenes, the page that plays them, and a test scene.
- `players.py`, `join.html`: links for other people to play, and the page a link opens.
- `test_engine.py`, `test_voices.py`, `test_players.py`: checks. Run each with `python <file>`.

## Deploy on Railway

1. Put these files in a private GitHub repository.
2. In Railway, create a new project from that repository.
3. Add a volume to the service and mount it at `/data`.
4. Set two variables on the service:
   - `DM_KEY`: a long random secret (40+ characters). Keep it private.
   - `DATA_DIR`: `/data`
5. Generate a public domain for the service. Opening `https://<domain>/health` should show `dm-engine ok`.

## Connect to Claude

Add a custom connector with the URL `https://<domain>/mcp` and a request header:

    x-api-key: <your DM_KEY>

## Let other people play

In a chat, ask the DM to make a player link for someone. Send it to them and nobody else. It opens a page that
shows how to add the game to their own Claude, on any plan: the same link, pasted as a custom connector with no
sign-in. The AI runs on their Claude account.

Each player has a space of their own: campaigns, characters, setting books, backups and pictures. They cannot
reach yours or each other's, and the table-map painter, the voices and the player list are only for you.
Pictures are painted with your `GEMINI_API_KEY`, so each player has a daily limit (10 unless you say otherwise)
that is counted apart from yours. Guests' books and pictures stop when the disk is 85% full.

Ask the DM to list the players, or to cancel someone's link. A cancelled player's games are kept, and a new link
gives them back. The engine keeps only a fingerprint of each link, so a lost one is replaced, not looked up.

## What else is in the engine

- **Journal**: facts, promises and debts established in play, so later sessions do not contradict them, and
  running jokes, so they can come back.
- **Companions**: played as if friends at the table were playing them. The rules are in `playbook.md`, how to
  write them is in `author.md`, and the engine picks things for them to be up to at each session start.
- **Feedback**: what a player says about how a game feels is shown to every later campaign of theirs, and to
  the Author who writes it.
- **Rules reference**: the free 2024 rules (SRD 5.2.1) for lookup, and its monsters as ready stat sheets.
  See `srd/NOTICE.md` for the licence and sources.
- **Surprise tables**: complications, twists, people, reactions and per-campaign names chosen by the engine.
- **Battle grid**: areas of effect and cover worked out from the map.
- **Factions and a travel map**: standing with groups, and routes whose travel time moves the villains' clocks.

## Maps for the table

Apart from the solo game, the engine paints battle maps for a game run by a person. Claude draws the place
as a floor plan (rooms, walls, doors and things on a grid of 5 ft squares) and `paint_map` hands that plan to
Gemini to restyle where it stands. The painting comes back to Claude with the plan's squares and shapes drawn
over it, so that anything painted off its place shows. `paint_map` again with `of` corrects it inside a
fence: the patches named (`redo` for shapes, `only` for squares) are put back to the plan and repainted, and
nothing outside them can change. A big map is laid out and corrected small (2K, the default), where a
painting costs about half as much and the painter keeps closer to the plan; `enlarge_map` then paints it
once more at 4K, the same map thing for thing, and lists the places where the larger painting differs from
the smaller by more than brushwork. The painter does not copy, so what it lost is put back from the smaller
painting: `paint_map` with `take` fills fenced patches with another painting's own paint, which costs
nothing. `finish_map` makes the files: the map cut to its squares, every square the same whole number of
pixels, once clean for a virtual tabletop and once with the grid ruled. These need `GEMINI_API_KEY`, and
each painting counts toward `GEMINI_DAILY_IMAGES` like every other.

## Voices (a test)

Ask the DM chat to run the voice test. `voice_test` has a short scene performed by a narrator and three
characters and gives you a private page that plays it. The scene stops
on a cliffhanger: say what you do in the chat, and `voice_reply` has the same voices play what happens next on
the open page. It uses `GEMINI_API_KEY`, and ElevenLabs as well if
`ELEVENLABS_API_KEY` is set (allow that key text to speech and voice creation). `VOICE_DAILY_CHARACTERS` caps
a day's speech, 40000 unless you change it.

## Characters

Player characters are kept in a library, apart from any campaign. Each new campaign takes a rested copy.
What happens in play stays in that campaign; the library copy changes only when the player asks.

## Adding setting books

In a chat, ask the DM for a link to add books to a setting. It makes a private page, good for one hour,
where PDF, EPUB, Word and text files can be dropped in. Scanned books are read by text recognition
(tesseract, installed by the Dockerfile), a few minutes per book, in the background. The files are read
into the search index and not kept. `https://<domain>/backup` (with the key) downloads a copy of every saved game.

## Run locally

    pip install -r requirements.txt
    DM_KEY=anything python server.py
