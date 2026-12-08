"""Split a SQL file into single statements (the Data API runs one statement per call).

Understands '...' strings, "..." identifiers, -- and /* */ comments and $tag$ dollar
quotes, so semicolons inside function bodies don't split them.
"""

import re

_DOLLAR = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def split_sql(text):
    statements, buf, i, n = [], [], 0, len(text)
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "-" and nxt == "-":
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            buf.append("\n")
            continue
        if c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            if j < 0:
                raise ValueError("unterminated /* comment")
            i = j + 2
            buf.append(" ")
            continue
        if c in ("'", '"'):
            j = i + 1
            while True:
                j = text.find(c, j)
                if j < 0:
                    raise ValueError(f"unterminated {c} quote")
                if j + 1 < n and text[j + 1] == c:  # doubled quote inside the string
                    j += 2
                    continue
                break
            buf.append(text[i:j + 1])
            i = j + 1
            continue
        if c == "$":
            m = _DOLLAR.match(text, i)
            if m:
                tag = m.group(0)
                j = text.find(tag, m.end())
                if j < 0:
                    raise ValueError(f"unterminated {tag} block")
                buf.append(text[i:j + len(tag)])
                i = j + len(tag)
                continue
        if c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements
