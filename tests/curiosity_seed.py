"""Seed a scratch database with synthetic Curiosity discoveries, for the browser checks in docs/curiosity/PLAN.md 14.4.

No model, no network, nothing personal: the content is hand-written text about public ideas, and the lead image is a
generated gradient. Run:  python tests/curiosity_seed.py data/scratch/curiosity.db
"""

import json
import struct
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from pia.curiosity import fields, sets, store  # noqa: E402
from pia.store import db, seed  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def b(text, status="established", refs=("S1",), type="paragraph", latex=""):
    return {"type": type, "text": text, "latex": latex, "status": status, "refs": list(refs)}


RICH = [
    {
        "title": "Braess's paradox", "field": "strategy", "fields": ["mathematics", "economics"], "angle": "puzzle", "themes": ["game-theory", "traffic-flow"], "level": 3, "minutes": 6,
        "hook": "Adding a road to a congested network can make every journey slower. It was found in 1968, and it has turned up in power grids and springs.",
        "central_idea": "When every driver chooses the quickest route for themselves, a new shortcut can raise everyone's travel time.",
        "sections": [
            {"heading": "The observation", "blocks": [
                b("Adding one or more roads to a road network can slow down overall traffic flow through it."),
                b("The German mathematician Dietrich Braess first described the effect in 1968, while working on traffic modelling.", refs=("S1", "S2"))]},
            {"heading": "Why it happens", "blocks": [
                b("If each driver takes the route that looks quickest to them, the result need not be the best one for the network as a whole."),
                b("Consider a network where two routes each have one slow road and one fast road, and a new free link joins the middle.", type="example"),
                b("Each driver's cost on the congested roads rises with the number of cars, which can be written as a simple linear rule.", type="math", latex="T(x) = a + b\\,x", refs=("S1",)),
                b("The Nash equilibrium of the system is not necessarily optimal.")]},
            {"heading": "Where it might apply", "blocks": [
                b("The paradox may have analogies in electrical power grids and biological systems.", status="hypothesis"),
                b("It has been used to explain traffic that improved when major roads were closed.", status="interpretation", refs=("S1", "S3")),
                b("To test the idea with springs, hang a weight from two springs in series, then add a string between them and cut it.", type="experiment")]}],
        "open_questions": [{"text": "Whether improving a malfunctioning network could be done by removing certain parts of it.", "status": "speculation", "refs": ["S1"]}],
        "deeper": ["S2", "S3"], "related": [{"title": "Nash equilibrium", "why": "The logic that explains the outcome."}, {"title": "Prisoner's dilemma", "why": "The same structure with two players."},
                                            {"title": "Price of anarchy", "why": "How much selfishness can cost a network."}],
        "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Braess's paradox", "url": "https://en.wikipedia.org/wiki/Braess%27s_paradox", "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"},
                    {"ref": "S2", "role": "deeper", "kind": "paper", "title": "Über ein Paradoxon aus der Verkehrsplanung", "doi": "10.1007/bf01918335", "url": "https://doi.org/10.1007/bf01918335", "year": "1968", "publisher": "Unternehmensforschung"},
                    {"ref": "S3", "role": "deeper", "kind": "book", "title": "Networks, Crowds, and Markets", "isbn": "9780521195331", "year": "2010", "publisher": "Cambridge University Press"}],
        "image": True,
    },
    {
        "title": "The Antikythera mechanism", "field": "ancient-world", "fields": ["history-of-science", "engineering"], "angle": "story", "themes": ["ancient-computing", "astronomy-instruments"], "level": 3, "minutes": 5,
        "hook": "A corroded lump from a Greek shipwreck turned out to hold a geared calculator built about two thousand years ago. Nothing as complicated is known for over a thousand years afterwards.",
        "central_idea": "Ancient Greek makers built a hand-cranked geared device that predicted the motions of the Sun, Moon and eclipses.",
        "sections": [
            {"heading": "A find in a wreck", "blocks": [b("Sponge divers found the wreck off the island of Antikythera in 1900, and the fragments of the device were noticed soon after."),
                                                       b("The device is thought to date from the second or first century BC.", status="hypothesis")]},
            {"heading": "What it did", "blocks": [b("Turning a crank moved a system of at least thirty bronze gears that modelled the cycles of the Sun and Moon."),
                                                   b("Its inscriptions describe the positions of the planets, which suggests it may have shown them too.", status="interpretation")]}],
        "open_questions": [{"text": "Who designed it, and whether similar machines existed that have not survived.", "status": "speculation", "refs": ["S1"]}],
        "deeper": ["S2"], "related": [{"title": "Astrolabe", "why": "Another ancient astronomical instrument."}],
        "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Antikythera mechanism", "url": "https://en.wikipedia.org/wiki/Antikythera_mechanism", "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"},
                    {"ref": "S2", "role": "deeper", "kind": "paper", "title": "Decoding the ancient Greek astronomical calculator", "doi": "10.1038/nature05357", "url": "https://doi.org/10.1038/nature05357", "year": "2006"}],
    },
    {
        "title": "The Great Oxidation Event", "field": "earth", "fields": ["biology", "chemistry"], "angle": "phenomenon", "themes": ["deep-time", "atmosphere"], "level": 3, "minutes": 5,
        "hook": "For about two billion years the air had almost no free oxygen. Then it rose, and most of the life that existed was poisoned by it.",
        "central_idea": "Oxygen released by early photosynthesising microbes eventually overwhelmed the planet's chemical sinks and filled the atmosphere.",
        "sections": [
            {"heading": "A planet without oxygen", "blocks": [b("The early atmosphere held almost no free oxygen, and rocks from that time show it: iron minerals that oxygen would have rusted survived unchanged.")]},
            {"heading": "The turning point", "blocks": [b("Cyanobacteria produced oxygen as a waste product of photosynthesis, and for a long time it was absorbed by iron in the oceans and by volcanic gases."),
                                                      b("When those sinks filled, oxygen accumulated in the air, an event dated to roughly 2.4 billion years ago.", refs=("S1",)),
                                                      b("The rise may have triggered a long ice age by destroying atmospheric methane.", status="hypothesis")]}],
        "open_questions": [], "deeper": [], "related": [{"title": "Cyanobacteria", "why": "The microbes that made the oxygen."}],
        "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Great Oxidation Event", "url": "https://en.wikipedia.org/wiki/Great_Oxidation_Event", "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"}],
    },
    {
        "title": "The halting problem", "field": "computing", "fields": ["mathematics", "philosophy"], "angle": "puzzle", "themes": ["computability", "self-reference"], "level": 4, "minutes": 5,
        "hook": "No program can look at any other program and always say whether it will finish. The proof is short, and it is one of the strangest facts in computing.",
        "central_idea": "There is no general procedure that decides, for every program and input, whether the program eventually halts.",
        "sections": [
            {"heading": "The question", "blocks": [b("Given a description of a program and an input, the halting problem asks whether running it will stop or run forever.")]},
            {"heading": "The argument", "blocks": [b("Suppose a perfect halting checker existed. Build a program that asks the checker about itself and then does the opposite of the answer.", type="example"),
                                                  b("Either answer the checker gives is then wrong, so no such checker can exist.", refs=("S1",)),
                                                  b("The diagonal construction can be summarised by a function that disagrees with every item in a list.", type="math", latex="d(n) \\neq f_n(n)", refs=("S1",))]}],
        "open_questions": [], "deeper": ["S2"], "related": [{"title": "Rice's theorem", "why": "A broader result in the same family."}, {"title": "Gödel's incompleteness theorems", "why": "The same self-referential trick."}],
        "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Halting problem", "url": "https://en.wikipedia.org/wiki/Halting_problem", "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"},
                    {"ref": "S2", "role": "deeper", "kind": "paper", "title": "On computable numbers, with an application to the Entscheidungsproblem", "doi": "10.1112/plms/s2-42.1.230", "url": "https://doi.org/10.1112/plms/s2-42.1.230", "year": "1937"}],
    },
    {
        "title": "The ship of Theseus", "field": "philosophy", "fields": ["psychology"], "angle": "debate", "themes": ["identity", "persistence"], "level": 2, "minutes": 4,
        "hook": "Replace every plank of a ship one at a time. Is it still the same ship? The question has lasted more than two thousand years because every answer has a cost.",
        "central_idea": "If a thing changes all of its parts over time, what makes it the same thing at all?",
        "sections": [
            {"heading": "The puzzle", "blocks": [b("The story is told by Plutarch: Athenians kept the ship of Theseus for centuries, replacing planks as they decayed.")]},
            {"heading": "Answers", "blocks": [b("One view says identity follows continuous history, another that it follows form, and another that it follows the parts.", status="interpretation"),
                                             b("A harder version asks what happens if someone collects the discarded planks and rebuilds the original ship.", type="example")]}],
        "open_questions": [{"text": "Whether the question has a single right answer, or only answers that depend on what we mean by 'same'.", "status": "speculation", "refs": ["S1"]}],
        "deeper": [], "related": [], "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Ship of Theseus", "url": "https://en.wikipedia.org/wiki/Ship_of_Theseus", "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"}],
    },
    {
        "title": "Tardigrades", "field": "biology", "fields": ["earth"], "angle": "phenomenon", "themes": ["extremophiles", "survival"], "level": 2, "minutes": 4,
        "hook": "Water bears are smaller than a grain of sand, and they can survive being dried out, frozen, and exposed to space.",
        "central_idea": "Tardigrades survive extreme conditions by shutting their metabolism down almost completely and protecting their cells while dry.",
        "sections": [{"heading": "Surviving nothing", "blocks": [b("When the water around them disappears, tardigrades curl into a dry state called a tun, where metabolism falls to a tiny fraction of normal.")]},
                     {"heading": "How they do it", "blocks": [b("Special proteins and sugars appear to protect their cells while they are dry.", status="interpretation"), b("Some species survived exposure to open space on a satellite experiment.", refs=("S1",))]}],
        "open_questions": [], "deeper": [], "related": [], "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Tardigrade", "url": "https://en.wikipedia.org/wiki/Tardigrade", "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"}],
    },
    {
        "title": "Linear B", "field": "linguistics", "fields": ["ancient-world"], "angle": "story", "themes": ["decipherment", "writing-systems"], "level": 3, "minutes": 5,
        "hook": "It was a script nobody could read, for a language nobody knew it recorded. A young architect cracked it by treating it as a puzzle of patterns.",
        "central_idea": "Linear B was an early script for Greek, deciphered by finding the sound patterns hidden in its repeating signs.",
        "sections": [{"heading": "A mystery script", "blocks": [b("Clay tablets in the Linear B script were found at Knossos on Crete in 1900, and were first assumed to record a non-Greek language.")]},
                     {"heading": "The decipherment", "blocks": [b("Michael Ventris showed in 1952 that the language was Greek, building on a grid of sound relationships between signs.", refs=("S1",))]}],
        "open_questions": [], "deeper": [], "related": [], "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Linear B", "url": "https://en.wikipedia.org/wiki/Linear_B", "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"}],
    },
    {
        "title": "Roman concrete", "field": "engineering", "fields": ["chemistry", "architecture"], "angle": "invention", "themes": ["materials", "durability"], "level": 3, "minutes": 5,
        "hook": "The Pantheon's dome has stood for nearly two thousand years. Modern concrete is expected to last a few decades.",
        "central_idea": "Roman builders mixed lime with volcanic ash, which made a concrete that could set underwater and keep strengthening.",
        "sections": [{"heading": "The recipe", "blocks": [b("Roman concrete combined lime, volcanic ash called pozzolana, and chunks of stone or brick.")]},
                     {"heading": "Why it lasts", "blocks": [b("Reactions between the lime and the ash can continue for centuries and may seal cracks.", status="hypothesis"), b("The Pantheon's unreinforced dome remains the largest of its kind.", refs=("S1",))]}],
        "open_questions": [], "deeper": [], "related": [], "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Roman concrete", "url": "https://en.wikipedia.org/wiki/Roman_concrete", "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"}],
    },
]

FILLER_TOPICS = [
    ("mathematics", "The Monty Hall problem", "puzzle"), ("physics", "The double-slit experiment", "experiment"), ("astronomy", "Olbers's paradox", "puzzle"), ("minds-machines", "The Chinese room", "debate"),
    ("medicine", "Germ theory of disease", "story"), ("neuroscience", "Phantom limbs", "phenomenon"), ("chemistry", "The periodic table's gaps", "story"), ("economics", "The tragedy of the commons", "idea"),
    ("politics", "Arrow's impossibility theorem", "idea"), ("psychology", "The Stroop effect", "experiment"), ("architecture", "Gothic cathedral engineering", "invention"), ("art-literature", "The invention of perspective", "invention"),
    ("exploration", "How longitude was solved", "story"), ("world-history", "The Bronze Age collapse", "debate"), ("history-of-science", "Semmelweis and hand washing", "story"), ("mathematics", "Zeno's paradoxes", "puzzle"),
    ("physics", "Schrodinger's cat", "puzzle"), ("earth", "Snowball Earth", "phenomenon"), ("biology", "Convergent evolution", "idea"), ("computing", "Public-key cryptography", "invention"),
    ("strategy", "Prisoner's dilemma", "puzzle"), ("linguistics", "The Sapir-Whorf hypothesis", "debate"), ("ancient-world", "Gobekli Tepe", "story"), ("engineering", "The Tacoma Narrows bridge", "story"),
]


def png(width=640, height=360) -> bytes:
    """A small gradient PNG, made here so the repository holds no image and nothing is downloaded."""
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            row += bytes((40 + x * 90 // width, 70 + y * 110 // height, 150 - x * 60 // width))
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 6)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


def add(conn, index, spec, when):
    key = f"wd:Q{9000 + index}"
    concept_id, _ = store.upsert_concept(conn, key=key, title=spec["title"], field=spec["field"], origin="pool", now=when, quality={"badge": "good", "views30": 5000 + index * 100})
    conn.execute("UPDATE cur_concepts SET score = ?, status = 'screened' WHERE id = ?", (round(0.6 + (index % 7) * 0.05, 2), concept_id))
    data = {"title": spec["title"], "hook": spec["hook"], "central_idea": spec["central_idea"], "body": {"sections": spec["sections"], "open_questions": spec["open_questions"], "deeper": spec["deeper"]},
            "field": spec["field"], "fields": spec["fields"], "angle": spec["angle"], "themes": spec["themes"], "level": spec["level"], "minutes": spec["minutes"],
            "related": spec["related"], "verify": {"checked": 9, "dropped": 1 if index % 3 == 0 else 0, "revision": "1000000"}, "model": "sample", "version": "sample", "image": None}
    return store.create_discovery(conn, concept_id, data, spec["sources"], when)


def filler(index, field, title, angle):
    paragraph = f"{title} is a sample discovery used to check the page layout. It carries no claims of its own."
    return {"title": title, "field": field, "fields": [], "angle": angle, "themes": [f"sample-{index}", angle], "level": 2 + index % 3, "minutes": 3 + index % 5,
            "hook": f"A short sample about {title.lower()}, so the set has enough variety to scroll and compare. It is synthetic text.", "central_idea": f"{title} stands in for a real discovery in this scratch database.",
            "sections": [{"heading": "Overview", "blocks": [b(paragraph, refs=("S1",))]}, {"heading": "Detail", "blocks": [b("A second sample block.", refs=("S1",)), b("A third, hedged block.", status="hypothesis")]},
                         {"heading": "Context", "blocks": [b("One more sample statement.", refs=("S1",))]}],
            "open_questions": [], "deeper": [], "related": [],
            "sources": [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": title, "url": "https://en.wikipedia.org/wiki/" + title.replace(" ", "_"), "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"}]}


def seed_database(path: str | Path) -> None:
    path = Path(path)
    conn = db.connect(path)
    seed.seed_taxonomy(conn, __import__("tomllib").load(open(ROOT / "config" / "taxonomy.toml", "rb")), NOW)
    for slug, weight in (("mathematics", 1.5), ("software", 1.5), ("physics", 1.0), ("ai", 1.5)):
        conn.execute("UPDATE domains SET weight = ? WHERE slug = ?", (weight, slug))
    conn.commit()
    stored = {}
    for index, spec in enumerate(RICH):
        stored[spec["title"]] = add(conn, index, spec, NOW - timedelta(hours=2))
    for index, (field, title, angle) in enumerate(FILLER_TOPICS, start=len(RICH)):
        add(conn, index, filler(index, field, title, angle), NOW - timedelta(hours=2))
    # one related concept already exists, so "Open" and "Explore next" can both be seen
    store.set_saved(conn, stored["The Antikythera mechanism"], False, NOW)
    images = path.parent / "curiosity" / "images"
    images.mkdir(parents=True, exist_ok=True)
    (images / "c1.png").write_bytes(png())
    conn.execute("UPDATE cur_discoveries SET image = ? WHERE id = ?", (json.dumps({"path": "c1.png", "credit": "Generated gradient, no photograph", "licence": "CC0", "source_url": "https://commons.wikimedia.org/wiki/File:Example.png"}), stored["Braess's paradox"]))
    store.put_setting(conn, "enabled", True)
    conn.commit()
    first = sets.new_set(conn, fields.load(), NOW)
    print(f"seeded {path}: {conn.execute('SELECT COUNT(*) FROM cur_discoveries').fetchone()[0]} discoveries, first set of {len(first['items']) if first else 0}")
    conn.close()


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "data" / "scratch" / "curiosity.db")
    if target.exists():
        target.unlink()
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
    seed_database(target)
