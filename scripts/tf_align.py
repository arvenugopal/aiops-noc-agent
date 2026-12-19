"""Best-effort local stand-in for `terraform fmt` alignment when no terraform binary is available.

Aligns the `=` of consecutive single-level attributes the way `terraform fmt` does. CI still runs
`terraform fmt -check`, which is the authority.
"""

import re
import sys
from pathlib import Path

ATTR = re.compile(r'^(\s*)("[^"]+"|[A-Za-z_][\w-]*)\s*=\s*(.*)$')


def opens(value: str) -> bool:
    depth = 0
    in_str = False
    prev = ""
    for ch in value:
        if ch == '"' and prev != "\\":
            in_str = not in_str
        elif not in_str:
            if ch in "{[(":
                depth += 1
            elif ch in "}])":
                depth -= 1
        prev = ch
    return depth > 0


def align(lines: list[str]) -> list[str]:
    out: list[str] = []
    group: list[tuple[str, str, str]] = []

    def flush() -> None:
        if group:
            width = max(len(k) for _, k, _ in group)
            for ind, k, v in group:
                out.append(f"{ind}{k.ljust(width)} = {v}")
            group.clear()

    for line in lines:
        m = ATTR.match(line)
        if not m or line.strip().startswith("#"):
            flush()
            out.append(line.rstrip())
            continue
        ind, key, value = m.group(1), m.group(2), m.group(3).rstrip()
        if group and group[0][0] != ind:
            flush()
        if opens(value):
            # An attribute whose value spans lines breaks the chain and is not padded.
            flush()
            out.append(f"{ind}{key} = {value}")
            continue
        group.append((ind, key, value))
    flush()
    return out


for path in sys.argv[1:]:
    p = Path(path)
    new = "\n".join(align(p.read_text().splitlines())) + "\n"
    if new != p.read_text():
        p.write_text(new)
        print(f"aligned {p}")
