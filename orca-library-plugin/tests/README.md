# Tests for the Library plugin

Run from the repository root (Python 3 standard library only; the JavaScript checks also need `node`):

- Behaviour tests: `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_library.py"`
- 0.2.0 features (streaming/cancel, STL thinning, 3MF memory, folder walk, send & print, API key, printer thumbnails, sizes, settings): `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_v020.py"`
- 0.2.0 review fixes (scan/reload race, mesh ids after a page reload, confirm queue, exact upload length, upload names): `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_review_fixes.py"`
- Bug tests B1, B2, B5, B6, B7 (written to fail before the fixes; they pass now and guard against the bugs coming back): `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_bugfixes.py"`
- Everything at once: `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests`
- JavaScript checks: `python3 orca-library-plugin/tests/check_js.py` — script syntax of both plugin pages, `parseSTL`, and `looseStem` (history-name matching)
- JavaScript bug check: `python3 orca-library-plugin/tests/check_js.py --bugfixes` — `parseSTL` on a binary STL with trailing bytes

All of these should pass. The whole Python suite takes about 20 seconds.

The fake printer (`fake_moonraker.py`, `FakeMoonraker(...)`) options:

- `mode="ok"` (default), `"401"` (every request is refused) or `"slow"` (waits `delay` seconds, default 5, before answering)
- `state="standby"`: the print state to report (default `"printing"`)
- `jobs=[...]`: history jobs to serve (default: the built-in `JOBS`)
- `files={"path.png": bytes}`: thumbnail files served from the printer's gcodes folder
- `.upload_reply = {...}`: set after creating it to change what an upload answers (default: Moonraker's usual reply with the file's path)

It records every request's headers in `.headers`, uploads in `.uploads` and print starts in `.prints`.

Other helpers: `fixtures.py` (STL, 3MF and G-code test files), `helpers.py` (engine test base class and polling helpers), `orca.py` (a stand-in for Orca's plugin API).
