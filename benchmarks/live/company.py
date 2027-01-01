"""A small company whose papers change, as a stream for ``replay.py``.

    python benchmarks/live/company.py run --rust rust/target/release/cymatix --months 36 --work WORK
    python benchmarks/live/company.py log --months 36 --out LOG.jsonl
    python benchmarks/live/company.py score LOG.jsonl RUN.jsonl

The frozen beds never change. Here a software company runs for some years: it hires, lets
people go, changes salaries, signs contracts, amends and closes them, releases products,
changes their prices, takes loans and writes a statement every month. Every such event
writes a paper, rewrites one or takes one away, and after each month questions are asked
whose answers are known from the events:

* ``new``: the paper was written this month.
* ``changed``: the paper was rewritten; the answer is in the newest version, and an older
  version that comes back is counted as ``old_version``.
* ``settled``: the paper has not changed for six months or more.
* ``gone``: the paper was taken away (somebody left); whatever of it comes back is counted.

No model is in it: the events come from a seeded random generator and the papers from
templates, so a seed gives the same log on every machine.

**Where the events come from.** They have the form of the events of BusinessBench, the mod
for the game Software Inc. (``type``, ``game_date``, ``details``), with its names and fields
for ``employee_hired``, ``employee_fired``, ``contract_accepted``, ``contract_completed``,
``product_released``, ``loan_taken`` and ``new_month``. ``--events FILE`` reads such a file,
one event per line, in place of the generator. The game does not tell a changed salary, an
amended contract, a changed price or a changed team; the generator adds these four.

**How a paper is rewritten.** ``--revise replace`` (the default) deletes the old version by
its ``source_id`` and stores the new one. ``--revise append`` only stores the new one, as an
agent does that just sends what it has; then both versions are in the store.
``--revise supersede`` stores the new one with ``"supersede": true``, which hides the old
version from searches and keeps its text, and takes a paper away with
``/admin/genes/tombstone`` in place of a delete. It needs a program that knows the field.

``run`` starts a server on an empty store, replays the log, scores it, and replays it once
more on a second empty store to see that the same log gives the same answers.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from benchmarks.live.replay import Result, Run, compare, load, read_results, summary, write_results  # noqa: E402
from scripts.parity.client import shipped_settings, start_rust_server  # noqa: E402

Event = Dict[str, Any]

FIRST = ["Ada", "Bruno", "Chidi", "Dalia", "Emre", "Farah", "Goran", "Hana", "Ivo", "Jun", "Kira", "Luca",
         "Mina", "Nils", "Oona", "Pavel", "Quinn", "Rosa", "Sven", "Tara", "Uma", "Viktor", "Wanda", "Yusuf"]
LAST = ["Abara", "Brandt", "Castell", "Dorn", "Eklund", "Farrow", "Grieve", "Halloran", "Ishida", "Jansen",
        "Kowal", "Lindqvist", "Moreau", "Nakata", "Okafor", "Pell", "Quill", "Rahimi", "Soto", "Thorne"]
CLIENTS = ["Northwind Freight", "Harbor Dental Group", "Kestrel Avionics", "Bluefield Grocers", "Ostrava Rail",
           "Calder Insurance", "Pinegate Schools", "Marrow & Vance", "Tidewater Energy", "Lumen Clinics",
           "Sable Logistics", "Greyfriars Bank"]
SOFTWARE = ["inventory system", "booking portal", "payroll tool", "route planner", "claims desk", "audit log",
            "patient register", "ticket office", "billing engine", "fleet tracker"]
PRODUCTS = ["Ledgerline", "Quillpad", "Harborview", "Tallyhouse", "Mistral Notes", "Cobalt Desk", "Runekeeper"]
PRODUCT_TYPES = ["accounting suite", "text editor", "planning board", "spreadsheet", "note taker", "help desk"]
ROLES = ["Programmer", "Designer", "Artist", "Marketer", "Lead"]
TEAMS = ["Core", "Atlas", "Harbor", "Studio"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
SETTLED_AFTER = 6


def money(amount: float) -> str:
    return f"${int(round(amount)):,}"


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def month_of(event: Event) -> Tuple[int, int]:
    found = re.match(r"(\d{4})-(\d{1,2})", event.get("game_date") or "")
    return (int(found.group(1)), int(found.group(2))) if found else (0, 0)


# --- the generator -------------------------------------------------------------------

def simulate(seed: int, months: int, start_year: int = 1980) -> Iterator[Event]:
    """The events of ``months`` months, in the form BusinessBench gives them."""
    rng = random.Random(seed)
    names = [f"{first} {last}" for first in FIRST for last in LAST]
    rng.shuffle(names)
    staff: Dict[str, Dict[str, Any]] = {}
    contracts: Dict[int, Dict[str, Any]] = {}
    products: Dict[str, float] = {}
    free_products = rng.sample(PRODUCTS, len(PRODUCTS))
    cash, work_id, loans = 40_000.0, 100, 0

    for number in range(months):
        year, month = start_year + number // 12, number % 12 + 1

        def event(kind: str, day: int, **details: Any) -> Event:
            return {"type": kind, "game_date": f"{year}-{month:02d}-D{day}", "details": details}

        # people
        wanted = 0.45 if len(staff) < 5 + number // 18 else 0.08
        for _ in range(2 if number == 0 else int(rng.random() < wanted)):
            if names:
                name = names.pop()
                staff[name] = {"team": rng.choice(TEAMS), "salary": rng.randrange(2800, 7200, 50),
                               "role": rng.choice(ROLES)}
                yield event("employee_hired", rng.randint(1, 8), name=name, **staff[name])
        if len(staff) > 3 and rng.random() < 0.12:
            name = rng.choice(sorted(staff))
            del staff[name]
            yield event("employee_fired", rng.randint(9, 14), name=name)
        if staff and rng.random() < 0.35:
            name = rng.choice(sorted(staff))
            staff[name]["salary"] += rng.randrange(150, 900, 50)
            yield event("salary_changed", rng.randint(9, 14), name=name, salary=staff[name]["salary"])
        if staff and rng.random() < 0.15:
            name = rng.choice(sorted(staff))
            staff[name]["team"] = rng.choice([t for t in TEAMS if t != staff[name]["team"]])
            yield event("employee_moved", rng.randint(9, 14), name=name, team=staff[name]["team"])

        # contracts
        for _ in range(int(rng.random() < 0.7) + int(rng.random() < 0.25)):
            work_id += 1
            contracts[work_id] = {"company": rng.choice(CLIENTS), "software_type": rng.choice(SOFTWARE),
                                  "initial": rng.randrange(1500, 6000, 100), "done": rng.randrange(8000, 42000, 100),
                                  "months": rng.randint(2, 9), "team": rng.choice(TEAMS), "age": 0}
            details = {k: v for k, v in contracts[work_id].items() if k != "age"}
            yield event("contract_accepted", rng.randint(1, 10), work_id=work_id, **details)
        for number_of, contract in sorted(contracts.items()):
            contract["age"] += 1
            if contract["age"] > 1 and rng.random() < 0.18:
                if rng.random() < 0.5:
                    contract["done"] += rng.randrange(1000, 9000, 100)
                    yield event("contract_amended", rng.randint(11, 18), work_id=number_of, done=contract["done"])
                else:
                    contract["months"] += rng.randint(1, 3)
                    yield event("contract_amended", rng.randint(11, 18), work_id=number_of,
                                months=contract["months"])
        for number_of in [n for n, c in sorted(contracts.items()) if c["age"] > c["months"]]:
            contract = contracts.pop(number_of)
            late = rng.random() < 0.2
            income = contract["done"] * (0.8 if late else 1.0)
            cash += income + contract["initial"]
            yield event("contract_completed", rng.randint(19, 26), work_id=number_of, company=contract["company"],
                        status="Late" if late else "Fulfilled", income=round(income),
                        final_result=round(rng.uniform(0.55, 0.98), 2), bugs=rng.randint(0, 40))

        # products
        if free_products and rng.random() < 0.08:
            name = free_products.pop()
            products[name] = float(rng.randrange(20, 140, 5))
            yield event("product_released", rng.randint(12, 24), name=name, type=rng.choice(PRODUCT_TYPES),
                        price=products[name], quality=round(rng.uniform(0.4, 0.95), 2))
        if products and rng.random() < 0.2:
            name = rng.choice(sorted(products))
            products[name] = float(max(10, products[name] + rng.choice([-15, -10, -5, 5, 10, 20])))
            yield event("price_changed", rng.randint(12, 24), name=name, price=products[name])

        # money
        cash -= sum(person["salary"] for person in staff.values()) + 2500
        if cash < 10_000:
            loans += 1
            amount = rng.randrange(60_000, 240_000, 10_000)
            cash += amount
            yield event("loan_taken", 27, amount=amount, units=amount // 10_000, months=rng.choice([12, 24, 36]))
        yield event("new_month", 28, year=year, month=month, money=round(cash),
                    business_reputation=round(rng.uniform(0.1, 0.9), 2))


# --- the papers ----------------------------------------------------------------------

class Fact:
    """Something a paper says that a question can ask for."""

    def __init__(self, question: str, value: str):
        self.question, self.value = question, value


class Paper:
    def __init__(self, source: str, caller: str):
        self.source, self.caller = source, caller
        self.text = ""
        self.facts: Dict[str, Fact] = {}
        self.writes: List[str] = []   # ids of the ingests, oldest first
        self.changed = (0, 0)         # month of the last version
        self.gone = False


class Office:
    """Turns events into papers. ``ops`` are what one event does to the store."""

    def __init__(self) -> None:
        self.papers: Dict[str, Paper] = {}
        self.people: Dict[str, Dict[str, Any]] = {}
        self.contracts: Dict[int, Dict[str, Any]] = {}
        self.products: Dict[str, Dict[str, Any]] = {}
        self.loans = 0
        self.month_events: List[Event] = []

    def take(self, event: Event) -> List[Tuple[str, Paper]]:
        kind, d, when = event["type"], event.get("details") or {}, month_of(event)
        date = f"{MONTHS[(when[1] or 1) - 1]} {when[0]}"
        handler = getattr(self, f"_{kind}", None)
        ops = handler(d, date) if handler else []
        if kind != "new_month":
            self.month_events.append(event)
        for op, paper in ops:
            paper.changed = when
            paper.gone = op == "remove"
        return ops

    def _paper(self, source: str, caller: str) -> Paper:
        return self.papers.setdefault(source, Paper(source, caller))

    # people
    def _person_file(self, name: str, date: str, note: str) -> Paper:
        person = self.people[name]
        person["notes"].append(f"- {date}: {note}")
        paper = self._paper(f"hr/{slug(name)}.md", "hr")
        paper.text = (
            f"# Personnel file: {name}\n\n"
            f"{name} works as {person['role']} in team {person['team']}. The monthly salary is "
            f"{money(person['salary'])}, paid on the last working day. {name} joined in {person['joined']}.\n\n"
            "The usual terms apply: 25 days of leave a year, a notice period of one month in the first two "
            "years and of three months after that, and a laptop that stays the property of the company.\n\n"
            "## History\n\n" + "\n".join(person["notes"]) + "\n")
        paper.facts = {
            "salary": Fact(f"What is the monthly salary of {name}?", money(person["salary"])),
            "team": Fact(f"Which team does {name} work in?", f"team {person['team']}"),
        }
        return paper

    def _employee_hired(self, d: Dict[str, Any], date: str):
        name = d["name"]
        self.people[name] = {"team": d.get("team", ""), "salary": d.get("salary", 0), "role": d.get("role", "staff"),
                             "joined": date, "notes": []}
        return [("write", self._person_file(name, date, f"hired as {d.get('role', 'staff')}"))]

    def _salary_changed(self, d: Dict[str, Any], date: str):
        if d["name"] not in self.people:
            return []
        old = self.people[d["name"]]["salary"]
        self.people[d["name"]]["salary"] = d["salary"]
        return [("write", self._person_file(d["name"], date, f"salary changed after review (was {money(old)})"))]

    def _employee_moved(self, d: Dict[str, Any], date: str):
        if d["name"] not in self.people:
            return []
        old = self.people[d["name"]]["team"]
        self.people[d["name"]]["team"] = d["team"]
        return [("write", self._person_file(d["name"], date, f"moved from team {old}"))]

    def _employee_fired(self, d: Dict[str, Any], date: str):
        if self.people.pop(d["name"], None) is None:
            return []
        return [("remove", self._paper(f"hr/{slug(d['name'])}.md", "hr"))]

    # contracts
    def _contract_file(self, number: int) -> Paper:
        c = self.contracts[number]
        paper = self._paper(f"contracts/sow-{number}.md", "sales")
        paper.text = (
            f"# Statement of work {number}: {c['software_type']} for {c['company']}\n\n"
            f"{c['company']} orders a {c['software_type']}. Team {c['team']} builds it. The work is to be "
            f"delivered within {c['months']} months of signing ({c['signed']}).\n\n"
            f"## Payment\n\nOn signing {c['company']} pays {money(c['initial'])}. On delivery it pays "
            f"{money(c['done'])}. A late delivery lowers the payment on delivery by a fifth.\n\n"
            "## Terms\n\nChanges are agreed in writing and replace the figures above. Both sides keep what "
            "they learn about each other to themselves. Faults reported within 90 days of delivery are "
            "mended without charge.\n"
            + ("\n## Amendments\n\n" + "\n".join(c["notes"]) + "\n" if c["notes"] else ""))
        what = f"the {c['software_type']} contract with {c['company']} (statement of work {number})"
        paper.facts = {
            "done": Fact(f"How much does {c['company']} pay on delivery under {what}?", money(c["done"])),
            "months": Fact(f"Within how many months is the work under {what} to be delivered?",
                           f"within {c['months']} months"),
        }
        return paper

    def _contract_accepted(self, d: Dict[str, Any], date: str):
        number = int(d["work_id"])
        self.contracts[number] = {"company": d.get("company", ""), "software_type": d.get("software_type", "software"),
                                  "initial": d.get("initial", 0), "done": d.get("done", 0),
                                  "months": d.get("months", 0), "team": d.get("team", ""), "signed": date,
                                  "notes": [], "open": True}
        return [("write", self._contract_file(number))]

    def _contract_amended(self, d: Dict[str, Any], date: str):
        c = self.contracts.get(int(d["work_id"]))
        if c is None:
            return []
        if "done" in d:
            c["notes"].append(f"- {date}: more was ordered; the payment on delivery was {money(c['done'])} before.")
            c["done"] = d["done"]
        if "months" in d:
            c["notes"].append(f"- {date}: more time was agreed; it was {c['months']} months before.")
            c["months"] = d["months"]
        return [("write", self._contract_file(int(d["work_id"])))]

    def _contract_completed(self, d: Dict[str, Any], date: str):
        number = d.get("work_id")
        if number is None:  # the game does not say which: the oldest open one of this client
            number = next((n for n, c in sorted(self.contracts.items())
                           if c["open"] and c["company"] == d.get("company")), None)
        c = self.contracts.get(int(number)) if number is not None else None
        if c is None:
            return []
        c["open"] = False
        paper = self._paper(f"contracts/closeout-{number}.md", "sales")
        status = str(d.get("status", "Fulfilled"))
        paper.text = (
            f"# Close-out of statement of work {number}: {c['software_type']} for {c['company']}\n\n"
            f"The {c['software_type']} was handed to {c['company']} in {date}. Outcome: {status.lower()}. "
            f"{c['company']} paid {money(d.get('income', 0))} on delivery. The client counted "
            f"{d.get('bugs', 0)} faults in the first weeks, and rated the work "
            f"{round(float(d.get('final_result', 0)) * 100)} out of 100.\n\n"
            f"Team {c['team']} is free for other work from the month after.\n")
        what = f"the {c['software_type']} for {c['company']} (statement of work {number})"
        paper.facts = {
            "income": Fact(f"How much was paid on delivery when {what} was closed?", money(d.get("income", 0))),
            "bugs": Fact(f"How many faults did the client count after the delivery of {what}?",
                         f"{d.get('bugs', 0)} faults"),
        }
        return [("write", paper)]

    # products
    def _product_file(self, name: str) -> Paper:
        p = self.products[name]
        paper = self._paper(f"products/{slug(name)}.md", "product")
        paper.text = (
            f"# Product sheet: {name}\n\n{name} is our {p['type']}. It was released in {p['released']}. "
            f"The list price is {money(p['price'])} a copy. Resellers get a tenth off from 50 copies.\n\n"
            "Support answers within two working days. Updates within a release are free.\n"
            + ("\n## Price history\n\n" + "\n".join(p["notes"]) + "\n" if p["notes"] else ""))
        paper.facts = {"price": Fact(f"What is the list price of {name}?", f"{money(p['price'])} a copy")}
        return paper

    def _product_released(self, d: Dict[str, Any], date: str):
        self.products[d["name"]] = {"type": d.get("type") or "software", "price": d.get("price", 0),
                                    "released": date, "notes": []}
        return [("write", self._product_file(d["name"]))]

    def _price_changed(self, d: Dict[str, Any], date: str):
        p = self.products.get(d["name"])
        if p is None:
            return []
        p["notes"].append(f"- {date}: price changed; it was {money(p['price'])} before.")
        p["price"] = d["price"]
        return [("write", self._product_file(d["name"]))]

    # money
    def _loan_taken(self, d: Dict[str, Any], date: str):
        self.loans += 1
        paper = self._paper(f"finance/loan-{self.loans}.md", "finance")
        paper.text = (
            f"# Loan {self.loans}\n\nIn {date} the company borrowed {money(d.get('amount', 0))} from the bank, "
            f"to be paid back over {d.get('months', 0)} months in equal parts. The board agreed by mail.\n")
        paper.facts = {
            "amount": Fact(f"How much did the company borrow with loan {self.loans}?", money(d.get("amount", 0))),
            "months": Fact(f"Over how many months is loan {self.loans} paid back?", f"over {d.get('months', 0)} months"),
        }
        return [("write", paper)]

    def _new_month(self, d: Dict[str, Any], date: str):
        events, self.month_events = self.month_events, []
        counts: Dict[str, int] = defaultdict(int)
        for event in events:
            counts[event["type"]] += 1
        lines = [f"- {kind.replace('_', ' ')}: {n}" for kind, n in sorted(counts.items())] or ["- nothing to report"]
        paper = self._paper(f"finance/month-{d.get('year', 0)}-{int(d.get('month', 0)):02d}.md", "finance")
        paper.text = (
            f"# Monthly statement, {date}\n\nAt the end of {date} the company had {money(d.get('money', 0))} "
            f"in the bank and {len(self.people)} people on the payroll, which comes to "
            f"{money(sum(p['salary'] for p in self.people.values()))} a month.\n\n"
            "## What happened\n\n" + "\n".join(lines) + "\n")
        paper.facts = {
            "money": Fact(f"How much did the company have in the bank at the end of {date}?",
                          f"{money(d.get('money', 0))} in the bank"),
            "payroll": Fact(f"How many people were on the payroll at the end of {date}?",
                            f"{len(self.people)} people on the payroll"),
        }
        return [("write", paper)]


# --- the log -------------------------------------------------------------------------

def build_log(events: Iterable[Event], seed: int = 0, questions_per_month: int = 8, revise: str = "replace",
              endpoint: str = "/context") -> List[Event]:
    """The requests of the whole run: writes and deletes as the events ask, and after each
    ``new_month`` up to ``questions_per_month`` questions, evenly over the four kinds."""
    rng, office, log = random.Random(seed + 1), Office(), []
    removed: List[Paper] = []
    facts_gone: Dict[str, Dict[str, Fact]] = {}
    asked = 0

    for event in events:
        when = month_of(event)
        stamp = f"{when[0]}-{when[1]:02d}"
        for op, paper in office.take(event):
            if op == "remove" and revise == "supersede":
                log.append({"id": f"d{len(log)}", "caller": paper.caller, "path": "/admin/genes/tombstone",
                            "body": {"source_id": paper.source}, "month": stamp})
            elif op == "remove" or (revise == "replace" and paper.writes):
                log.append({"id": f"d{len(log)}", "caller": paper.caller, "path": "/admin/documents/delete",
                            "body": {"source_id": paper.source}, "month": stamp})
            if op == "remove":
                removed.append(paper)
                facts_gone[paper.source] = dict(paper.facts)
                continue
            write = f"w{len(log)}"
            body = {"content": paper.text, "metadata": {"source_id": paper.source, "path": paper.source}}
            if revise != "replace":  # said either way, whatever the server does unasked
                body["supersede"] = revise == "supersede"
            log.append({"id": write, "caller": paper.caller, "path": "/ingest", "month": stamp, "body": body})
            paper.writes.append(write)
        if event["type"] != "new_month":
            continue

        def age(paper: Paper) -> int:
            return (when[0] - paper.changed[0]) * 12 + when[1] - paper.changed[1]

        live = [p for p in office.papers.values() if not p.gone and p.writes]
        pools = {
            "new": [p for p in live if age(p) == 0 and len(p.writes) == 1],
            "changed": [p for p in live if len(p.writes) > 1],
            "settled": [p for p in live if age(p) >= SETTLED_AFTER and len(p.writes) == 1],
            "gone": removed,
        }
        for number in range(questions_per_month):
            kind = list(pools)[number % len(pools)]
            if not pools[kind]:
                continue
            paper = rng.choice(sorted(pools[kind], key=lambda p: p.source))
            facts = facts_gone[paper.source] if kind == "gone" else paper.facts
            name = rng.choice(sorted(facts))
            asked += 1
            question: Event = {
                "id": f"q{asked}", "caller": f"agent-{asked % 4}", "path": endpoint, "month": stamp, "kind": kind,
                "body": {"query": facts[name].question, "ignore_delivered": True},
                "source": paper.source, "has": facts[name].value,
                "old": paper.writes if kind == "gone" else paper.writes[:-1],
            }
            if kind != "gone":
                question["right"] = paper.writes[-1]
            log.append(question)
    return log


def read_events(path: Path) -> List[Event]:
    text = path.read_text(encoding="utf-8").strip()
    if text.startswith("["):
        return json.loads(text)
    found = [json.loads(line) for line in text.splitlines() if line.strip()]
    return found[0]["events"] if len(found) == 1 and "events" in found[0] else found


# --- the marks -----------------------------------------------------------------------

def score(log: List[Event], results: List[Result]) -> Dict[str, Any]:
    """Per kind of question, and per year of the company: how often the newest version
    of the right paper came, how often with the value in the delivered text, how often something
    of an old or removed version came, and how often nothing came at all (for ``gone`` that would
    be the right answer)."""
    by_id = {r["id"]: r for r in results}
    ids = {e["id"]: set(by_id[e["id"]].get("written") or []) for e in log if e["path"] == "/ingest" and e["id"] in by_id}

    def empty() -> Dict[str, int]:
        return {"n": 0, "right_paper": 0, "value_in_text": 0, "old_version": 0, "nothing": 0}

    kinds: Dict[str, Dict[str, int]] = defaultdict(empty)
    years: Dict[str, Dict[str, int]] = defaultdict(empty)
    failed = sum(r["status"] != 200 for r in results)
    for event in log:
        answer = by_id.get(event["id"])
        if "kind" not in event or answer is None:
            continue
        came = set(answer["documents"])
        old = set().union(*[ids.get(w, set()) for w in event["old"]]) if event["old"] else set()
        right = bool(came & ids.get(event.get("right", ""), set()))
        gone = event["kind"] == "gone"
        for marks in (kinds[event["kind"]], years[event["month"][:4]]):
            if gone and marks is not kinds["gone"]:
                continue  # the years count the questions that have an answer
            marks["n"] += 1
            marks["right_paper"] += right
            marks["value_in_text"] += right and bool(answer.get("has"))
            marks["old_version"] += bool(came & old)
            marks["nothing"] += not came
    times = [r["server_ms"] for r in results if r["path"] != "/ingest" and r.get("server_ms") is not None]
    return {"requests": len(results), "failed": failed, "writes": len(ids),
            "deletes": sum(e["path"] == "/admin/documents/delete" for e in log),
            "hidden": sum(e["path"] == "/admin/genes/tombstone" for e in log),
            "by_kind": dict(kinds), "by_year": dict(sorted(years.items())),
            "server_ms_by_year": _times_by_year(log, by_id), "server_ms_n": len(times)}


def _times_by_year(log: List[Event], by_id: Dict[str, Result]) -> Dict[str, float]:
    found: Dict[str, List[float]] = defaultdict(list)
    for event in log:
        answer = by_id.get(event["id"])
        if "kind" in event and answer and answer.get("server_ms") is not None:
            found[event["month"][:4]].append(answer["server_ms"])
    return {year: sorted(values)[len(values) // 2] for year, values in sorted(found.items())}


# --- running -------------------------------------------------------------------------

def replay(rust: Path, log: List[Event], folder: Path, swarm: bool = False) -> List[Result]:
    folder.mkdir(parents=True, exist_ok=True)
    config = folder / "cymatix.toml"
    config.write_text(shipped_settings(False), encoding="utf-8")
    with start_rust_server(rust, folder / "store.db", config, {}, log=folder / "server.log", read_only=False) as server:
        run = Run(server.url)
        (run.swarm if swarm else run.in_order)(log)
    by_id = {r["id"]: r for r in run.results}
    return [by_id[e["id"]] for e in log if e["id"] in by_id]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parts = parser.add_subparsers(dest="part", required=True)
    for name in ("log", "run"):
        part = parts.add_parser(name)
        part.add_argument("--seed", type=int, default=1)
        part.add_argument("--months", type=int, default=36)
        part.add_argument("--events", type=Path, help="a file of BusinessBench events in place of the generator")
        part.add_argument("--questions-per-month", type=int, default=8)
        part.add_argument("--revise", choices=("replace", "append", "supersede"), default="replace")
        part.add_argument("--endpoint", default="/context")
        part.add_argument("--out", type=Path)
        if name == "run":
            part.add_argument("--rust", type=Path, required=True)
            part.add_argument("--work", type=Path, required=True, help="folder for stores, logs and answers")
            part.add_argument("--once", action="store_true", help="do not replay a second time")
    marks = parts.add_parser("score")
    marks.add_argument("log", type=Path)
    marks.add_argument("answers", type=Path)
    args = parser.parse_args()

    if args.part == "score":
        print(json.dumps(score(load(args.log), read_results(args.answers)), indent=1))
        return
    events = read_events(args.events) if args.events else simulate(args.seed, args.months)
    log = build_log(events, args.seed, args.questions_per_month, args.revise, args.endpoint)
    if args.part == "log":
        text = "".join(json.dumps(event) + "\n" for event in log)
        args.out.write_text(text, encoding="utf-8") if args.out else sys.stdout.write(text)
        return
    args.work.mkdir(parents=True, exist_ok=True)
    (args.work / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in log), encoding="utf-8")
    first = replay(args.rust, log, args.work / "first")
    write_results(args.work / "first.jsonl", first)
    found = {"seed": args.seed, "months": args.months, "revise": args.revise, "endpoint": args.endpoint,
             **score(log, first), "times": summary(first)["paths"]}
    if not args.once:
        second = replay(args.rust, log, args.work / "second")
        write_results(args.work / "second.jsonl", second)
        found["same_log_again"] = compare(first, second, paths=(args.endpoint,))
    text = json.dumps(found, indent=1)
    (args.out or args.work / "result.json").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
