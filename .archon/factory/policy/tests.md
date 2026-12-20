# Test policy

- The unit gate is `uv run --extra test pytest tests/ -q`, with no LLM keys set: VLM
  paths are skipped or mocked. CI runs the same command on every pull request.
- A change in behaviour comes with a test that fails without it.
- Existing assertions, fixtures and expected outputs under `tests/` are never removed or
  loosened by the factory (MISSION.md, invariant 6). If one looks wrong, ask.
- Fidelity: output for the existing fixtures must not lose text, tables or formulas it
  had before (MISSION.md, gate 2). A converter change shows that it kept them.
- Tests must not need the network, a GPU or cloud credentials.
