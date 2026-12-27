---
name: repld
trunk: master
check: uv run python tests/smoketest.py --phase 19 && make fmt && basedpyright && ruff check --preview --select PLR1702 --config 'lint.pylint.max-nested-blocks=4' src
read_first: README.md, CLAUDE.md, docs/
---

# repld

Read `read_first` before anything else. A seat commits on its own branch and never pushes.
