# Tests for the Library plugin

Run from the repository root (Python 3 standard library only; the JavaScript checks also need `node`):

- Behaviour tests (should pass): `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_library.py"`
- Known-bug tests (fail until each bug is fixed): `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests -p "test_bugfixes.py"`
- Everything at once: `python3 -m unittest discover -s orca-library-plugin/tests -t orca-library-plugin/tests`
- JavaScript checks: `python3 orca-library-plugin/tests/check_js.py` (add `--bugfixes` for the known-bug JS check)
