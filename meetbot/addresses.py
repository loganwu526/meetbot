"""Reading mail addresses typed by a person. No dependencies, so the desktop program can use it on its own."""

import re

_ADDRESS_RE = re.compile(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+")
MAX_RECIPIENTS = 20


def parse_addresses(value) -> list[str]:
    """A list of addresses, or text with them separated by commas, semicolons or whitespace (also "Name <a@b.c>").

    Duplicates (ignoring case) are dropped. Raises ValueError naming the first bad address."""
    if isinstance(value, str):
        tokens = [t for t in re.split(r"[,;\s]+", value) if t]
        value, i = [], 0
        while i < len(tokens):
            j = i
            while j < len(tokens) and "@" not in tokens[j]:  # words before "<addr>" are a display name ("Amy Lin <a@b.c>")
                j += 1
            if j > i and j < len(tokens) and tokens[j].startswith("<"):
                i = j
            value.append(tokens[i].strip("<>"))
            i += 1
    out, seen = [], set()
    for raw in value:
        addr = str(raw).strip()
        if not addr:
            continue
        if not _ADDRESS_RE.fullmatch(addr):
            raise ValueError(f"收件者 email 格式不正確：{addr}")
        if addr.lower() not in seen:
            seen.add(addr.lower())
            out.append(addr)
    if len(out) > MAX_RECIPIENTS:
        raise ValueError(f"收件者最多 {MAX_RECIPIENTS} 位")
    return out
