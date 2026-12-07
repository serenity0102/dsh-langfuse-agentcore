#!/usr/bin/env python3
"""Read the demo prompts from a prompt file (default demo/prompt-marketing.txt).

Format: prompts separated by a line containing only "---"; lines starting with "#" are comments.
  prompts.py count [file]      number of prompts
  prompts.py get <n> [file]    print prompt n (1-based)
"""
import pathlib, sys

DEFAULT = pathlib.Path(__file__).resolve().parent / "prompt-marketing.txt"


def load(path):
    blocks, cur = [], []
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip() == "---":
            blocks.append(cur); cur = []
        elif not line.lstrip().startswith("#"):
            cur.append(line)
    blocks.append(cur)
    return [p for p in ("\n".join(b).strip() for b in blocks) if p]


def main(argv):
    if not argv or argv[0] not in ("count", "get"):
        sys.exit(__doc__)
    if argv[0] == "count":
        print(len(load(argv[1] if len(argv) > 1 else DEFAULT)))
        return
    prompts = load(argv[2] if len(argv) > 2 else DEFAULT)
    n = int(argv[1])
    if not 1 <= n <= len(prompts):
        sys.exit(f"prompt {n} not found ({len(prompts)} prompts)")
    print(prompts[n - 1])


if __name__ == "__main__":
    main(sys.argv[1:])
