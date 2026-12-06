# Crew rules (captain flow, adapted from gstack /captain)

Parameters: REPO=shashank-tomar0/wb-bot  BASE=staging  RELEASE=main  REQUIRED_CHECKS=ci/test  MERGE_METHOD=squash

1. One ticket = one lane = one branch `slice/<ticket-id>-<slug>` cut from `staging`, one mini PR into `staging`.
2. A lane only edits the files its ticket owns. Shared contracts (`app/domain.py`, `app/ports.py`, `tests/fakes.py`)
   change only through the captain. If a lane needs a contract change, it stops and says so in its report.
3. Test behaviour through the public function or HTTP endpoint, against the fakes in `tests/fakes.py`.
   Live SIE/Twilio tests are marked `@pytest.mark.live` and skipped in CI.
4. Before READY: `uv run ruff check . && uv run ruff format --check . && uv run pytest -q` all green, output pasted in the PR.
5. A lane never merges. It ends with a READY block in its final report:
   `READY #<pr> <full sha>` / ci / Unverified / Failed or skipped / Also changed.
6. After READY the head is frozen. Review feedback means a new commit and a new READY.
7. The captain reviews each PR (standards, spec intent, architecture boundaries), then squash-merges into `staging`.
8. `staging -> main` merges only after a prove-it run on staging returns PROVEN for the demo cases.
