# Tests for the Library plugin

Run from the repository root (Python 3 standard library only; the JavaScript checks also need `node`):

- Behaviour tests (should pass): `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_library.py"`
- 0.2.0 features (streaming/cancel, STL thinning, 3MF memory, folder walk, send & print, API key, printer thumbnails, sizes, settings): `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_v020.py"`
- Known-bug tests (fail until each bug is fixed): `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_bugfixes.py"`
- Everything at once: `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests`
- JavaScript checks: `python3 orca-library-plugin/tests/check_js.py` — script syntax, `parseSTL`, and `looseStem` (history-name matching); add `--bugfixes` for the known-bug JS check

The fake printer (`fake_moonraker.py`) can report any print state (`state="standby"`), serve custom history jobs (`jobs=[...]`) and thumbnail files (`files={"path.png": bytes}`), and records every request's headers in `.headers`. The whole suite takes about 15 seconds.
