"""Versioned trial-print conclusions between paper and ink specifications."""
from . import catalog

CATEGORIES = ("paper", "ink")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS art_trials(
            paper TEXT NOT NULL REFERENCES art_specs(spec),
            ink TEXT NOT NULL REFERENCES art_specs(spec),
            qualified INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            PRIMARY KEY(paper, ink)
        )
    """)


def spec_category(db, identifier, expected):
    row = db.execute("SELECT category FROM art_specs WHERE spec=?", (identifier,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown {expected} specification")
    if row["category"] != expected:
        raise ValueError("Trial prints pair a paper specification with an ink specification")


def record(db, data):
    paper = catalog.key(data.get("paper"), "paper")
    ink = catalog.key(data.get("ink"), "ink")
    spec_category(db, paper, "paper")
    spec_category(db, ink, "ink")
    qualified = data.get("qualified")
    if type(qualified) is not bool:
        raise ValueError("qualified must be boolean")
    expected = catalog.int_range(data.get("expected_revision", 0), "expected_revision", 0, 1_000_000)
    previous = db.execute("SELECT qualified,revision FROM art_trials WHERE paper=? AND ink=?",
                          (paper, ink)).fetchone()
    if previous and previous["qualified"] == int(qualified) \
            and expected in (previous["revision"], previous["revision"] - 1):
        return {"paper": paper, "ink": ink, "qualified": qualified, "revision": previous["revision"]}
    if expected != (previous["revision"] if previous else 0):
        raise ValueError("Trial print revision changed")
    revision = expected + 1
    db.execute("""
        INSERT INTO art_trials VALUES(?,?,?,?) ON CONFLICT(paper,ink)
        DO UPDATE SET qualified=excluded.qualified,revision=excluded.revision
    """, (paper, ink, int(qualified), revision))
    return {"paper": paper, "ink": ink, "qualified": qualified, "revision": revision}


def status(db, data):
    paper = catalog.key(data.get("paper"), "paper")
    ink = catalog.key(data.get("ink"), "ink")
    row = db.execute("SELECT qualified,revision FROM art_trials WHERE paper=? AND ink=?",
                     (paper, ink)).fetchone()
    if row is None:
        return {"paper": paper, "ink": ink, "recorded": False}
    return {"paper": paper, "ink": ink, "recorded": True,
            "qualified": bool(row["qualified"]), "revision": row["revision"]}


def qualified(db):
    rows = db.execute("SELECT paper,ink,revision FROM art_trials WHERE qualified=1")
    return {(row["paper"], row["ink"]): row["revision"] for row in rows}


def package_specs(package, inventory):
    found = {name: set() for name in CATEGORIES}
    for line in package["lines"]:
        for pack in line["packs"]:
            category = inventory[pack["offer"]]["category"]
            if category in found:
                found[category].add(pack["spec"])
    return found


def basis(fresh, received, registry):
    """Evidence a new batch relies on: new specs among themselves and against received stock."""
    fresh = {name: set(fresh.get(name, ())) for name in CATEGORIES}
    received = {name: set(received.get(name, ())) for name in CATEGORIES}
    pairs = set()
    for paper in fresh["paper"]:
        pairs.update((paper, ink) for ink in fresh["ink"] | received["ink"])
    for ink in fresh["ink"]:
        pairs.update((paper, ink) for paper in received["paper"])
    evidence = []
    for paper, ink in sorted(pairs):
        revision = registry.get((paper, ink))
        if revision is None:
            return None
        evidence.append({"paper": paper, "ink": ink, "revision": revision})
    return evidence
