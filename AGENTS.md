<!-- Published from the memory in Ponistra; written again on every change, so never edited here. Change it with the `memory_write` tool. -->

## Rules

The whole text of a rule in brackets: the `memory_read` tool.

### Working rules

- Unify the media types additively: they share verbs (follow, acquire, import, scan, "what am I missing") and none of their nouns, a type strip switches the page's whole vocabulary, and a type appears when its library tree is mounted. `[opus-library/additive-unification]`
- Never propose push or local notifications, daily reminders or a mail digest over photographs, in Library, Player or a native shell; an "on this day" lives as a shelf inside the app, behind sign-in. `[opus-library/no-photo-notifications]`

### Further rules

- Build discovery and browsing (trending, awarded, genres, people) into OPUS · Player's pill row on Films and Series; Library carries the mechanism and the data as endpoints. `[opus-library/discovery-in-player]`
- Keep `opus/music/**` and `opus/video/**` free of each other; what is shared sits above them (`acquire.py`, `settings_store.py`, `auth.py`, `models/base.py`, `api/routers/{system,downloads}.py`). `[opus-library/halves-apart]`
- Acquire everything through OPUS · Downloads (`opus/acquire.py`) and hold no worker URL or API key; Library keeps the judgement: which release is worth taking, whether its subtitles or edition pass the gate, and what the file is called once it lands. `[opus-library/judgement-not-mechanism]`
- Never run `./install.sh` in the dev tree. `[opus-library/no-installer-in-dev]`
- Require `OPUS_ROLE` (`production` | `development`) in `.env` and run Library's background loops only in `production`, so a dev copy never acquires anything. `[opus-library/role-required]`
- After a round of parallel chats run `./check.sh` from the repo root. `[opus-library/tests-after-consolidation]`
- Keep the words of `opus-ui` components only in the package (`frontend/src/lib/opus/words/`) and in the module's `hr.ts` and `en.ts` only what it alone knows, both catalogues key for key in the same order. `[opus-library/words-in-package]`
