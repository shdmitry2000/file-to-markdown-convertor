# Land policy

Every merge is asked of the owner while `land_gate` is `shadow` (the default). This
policy is what the land gate judges each ready change against, and reports in its ask.

A change could land without asking only when all of these hold:

- CI (`tests` workflow) is green at the change's head, and the change still merges
  cleanly into `main`.
- It touches none of these paths: `MISSION.md`, `.archon/**`, `.github/workflows/**`,
  `.factory/**`, `pyproject.toml`, `uv.lock`, `Dockerfile`, `docker-compose.yml`.
- It removes or loosens no test (see the test policy).
- It changes no public API route or response shape in `app/` without saying so in the
  pull request.

Otherwise ask, and say which line did not hold.

After landing, `main` must still pass the `tests` workflow.
