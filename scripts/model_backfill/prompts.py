"""The one backfill prompt. Frozen by its hash once the main run starts."""
import hashlib
import re

RULES = """You prepare one piece of text for a search engine. Later, people will search for it in their own words, often without knowing the words the text uses. Write, using only the text and its file path:

ABOUT: one line saying what sets this piece apart from similar ones: who or what it is about (full name), kind of document or section, date, year, period or version, place. Leave out what the text and path do not show.
NAMES: up to 8 other words for its main ideas: the general term, theory, method or measure it is an example of, everyday words for it, abbreviations written out.
Q1 to Q5: five different questions this piece answers. Ask them the way someone with the problem would, in everyday words, not in the words of the text. Name the company, person, product or year if the piece is about one.

Reply with exactly these seven lines and nothing else:
ABOUT: ...
NAMES: ...
Q1: ...
Q2: ...
Q3: ...
Q4: ...
Q5: ..."""

SHA = hashlib.sha256(RULES.encode()).hexdigest()[:16]


def one(path, text):
    return f"{RULES}\n\nFile path: {path}\n\nText:\n<<<\n{text}\n>>>"


def many(items):
    """Several pieces in one call, for Haiku. items = [(path, text)]"""
    body = "\n\n".join(f'<piece n="{i}">\nFile path: {p}\nText:\n{t}\n</piece>' for i, (p, t) in enumerate(items, 1))
    return (f"Treat each of the {len(items)} pieces below on its own, as if you had seen no other. For each, first write a line `### n` with its number, "
            f"then the seven lines.\n\n{body}")


def parse(reply):
    """{'F': ..., 'Q': ...}; empty strings where a part is missing."""
    got = {k.upper(): v.strip() for k, v in re.findall(r"(?mi)^[\s*#-]*(ABOUT|NAMES|Q[1-5])[*\s]*[:.][*\s]*(.*)$", reply or "")}
    return {"F": "\n".join(got[k] for k in ("ABOUT", "NAMES") if got.get(k)), "Q": "\n".join(got[f"Q{i}"] for i in range(1, 6) if got.get(f"Q{i}"))}


def parse_many(reply, n):
    parts = re.split(r"(?m)^\s*#+\s*(\d+)\s*$", reply or "")
    out = {int(parts[i]): parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
    return [out.get(i, "") for i in range(1, n + 1)]
