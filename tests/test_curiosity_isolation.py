"""Curiosity must not touch the main feeds, and must not depend on Discussions (docs/curiosity/PLAN.md, 14.1 and 4, A23, A26)."""

import re
from pathlib import Path

from pia.curiosity import fields, generate, model, screen, store
from pia.curiosity.candidates import fill_pool
from pia.intel.usage import Meter, ModelConfig
from tests.curiosity_helpers import NOW, FakeWikipedia, main_snapshot
from tests.platform_helpers import add_item, add_source, make_db
from tests.test_curiosity_generate import EXTRACT, HTML, model as scripted_model

import random

SRC = Path(__file__).parent.parent / "src" / "pia"
CONFIG = fields.load()
ALLOWED_IMPORTERS = {"worker.py", "server/app.py"}


def python_files(root: Path):
    return [path for path in sorted(root.rglob("*.py"))]


def test_no_curiosity_module_imports_anything_from_discussions():
    for path in python_files(SRC / "curiosity"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:from|import)\s+pia(?:\.discuss|\s+import\s+.*discuss)", text, re.M), path.name


def test_only_the_worker_and_the_web_server_import_curiosity():
    offenders = []
    for path in python_files(SRC):
        relative = path.relative_to(SRC).as_posix()
        if relative.startswith("curiosity/") or relative in ALLOWED_IMPORTERS:
            continue
        if re.search(r"pia\.curiosity|from pia import .*curiosity", path.read_text(encoding="utf-8")):
            offenders.append(relative)
    assert offenders == []


def test_curiosity_never_writes_to_a_table_the_main_feeds_own():
    forbidden = re.compile(r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM)\s+(?!cur_|SET\b)(\w+)", re.I)
    allowed_targets = {"settings"}  # the owner's Curiosity settings live in the shared key-value table, under curiosity.*
    for path in python_files(SRC / "curiosity"):
        for match in forbidden.finditer(path.read_text(encoding="utf-8")):
            assert match.group(1) in allowed_targets, f"{path.name} writes to {match.group(1)}"
    for path in python_files(SRC / "curiosity"):
        text = path.read_text(encoding="utf-8")
        assert "record_signal" not in text and "apply_profile_change" not in text and "set_domain_weight" not in text and "affinity =" not in text


def test_a_whole_curiosity_session_leaves_the_main_feeds_untouched():
    conn = make_db()
    source = add_source(conn)
    for n in range(4):
        add_item(conn, f"Item {n} about language models", source=source, content="text " * 20)
    conn.execute("UPDATE topics SET level = 2, affinity = 0.4 WHERE id = (SELECT id FROM topics LIMIT 1)")
    conn.execute("INSERT INTO feedback (item_id, kind, created_at) VALUES (1, 'like', ?)", (NOW.isoformat(),))
    conn.execute("INSERT INTO events (item_id, kind, created_at) VALUES (1, 'open', ?)", (NOW.isoformat(),))
    conn.execute("UPDATE domains SET weight = 1.5, affinity = 0.3 WHERE slug = 'mathematics'")
    conn.commit()
    before = main_snapshot(conn)

    wiki = FakeWikipedia()
    wiki.add("Braess's paradox", key="wd:Q1", text=EXTRACT, html=HTML, field="strategy")
    models = ModelConfig.load()
    fill_pool(conn, wiki, CONFIG, "strategy", 3, NOW, rng=random.Random(1))
    meter = Meter(scripted_model(), models, clock=lambda: NOW)
    meter_screen = Meter(__import__("tests.platform_helpers", fromlist=["ScriptedLLM"]).ScriptedLLM(
        lambda request: {"results": [{"index": 0, "interest": 0.9, "depth": 0.9, "timeless": True, "suitable": True, "field": "strategy", "fields": [], "angle": "puzzle",
                                      "themes": ["game-theory"], "level": 3}]}), models, clock=lambda: NOW)
    screen.screen_pending(conn, meter_screen, models.model_for("curiosity_screen"), wiki, CONFIG, NOW)
    concept = store.concepts(conn, "screened")[0]
    result = generate.generate(conn, concept["id"], generate.GenServices(wiki=wiki, llm=meter, models=models, config=CONFIG), NOW)
    assert result.status == "ready"
    store.set_feedback(conn, result.discovery_id, NOW, interest="very", difficulty="easy")
    store.add_event(conn, result.discovery_id, "open", NOW)
    store.add_event(conn, result.discovery_id, "save", NOW)
    store.set_saved(conn, result.discovery_id, True, NOW)
    store.set_field_pref(conn, "physics", "more", NOW)
    model.profile_for(conn, CONFIG, NOW)
    conn.commit()
    assert main_snapshot(conn) == before
