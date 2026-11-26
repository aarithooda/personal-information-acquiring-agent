"""The Curiosity G2 trial: generate discoveries with the real model on a scratch COPY, under a hard spend cap.

    python tools/curiosity_trial.py --source <path to platform.db> [--cap 0.25] [--fake]

The source database is only read (SQLite's backup API over a read-only connection); everything is written to
data/scratch/trial/ (git-ignored). Before every model call the worst case for that call is added to what has been spent,
and the call is refused if the sum could exceed the cap. The ledger survives restarts, and counts calls that Groq bills
even when PIA cannot use the answer. `--fake` runs the same flow against real Wikipedia with a scripted model, at no cost.
"""

import argparse
import json
import random
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402

from pia.config import find_groq_api_key  # noqa: E402
from pia.curiosity import candidates, fields, generate, model, pipeline, screen, sets, store  # noqa: E402
from pia.curiosity.wikipedia import Wikipedia  # noqa: E402
from pia.http import USER_AGENT  # noqa: E402
from pia.intel.usage import Meter, ModelConfig  # noqa: E402
from pia.llm.client import GroqClient, LLMBadOutput, LLMError, LLMUnavailable  # noqa: E402
from pia.store import db  # noqa: E402


class BudgetStop(Exception):
    """The next call could take the trial past its cap."""


class Capped:
    """Wraps the model client: refuses a call that could exceed the cap, and logs every request's outcome."""

    def __init__(self, llm, config: ModelConfig, cap: float, ledger: Path, log: Path):
        self._llm, self.config, self.cap, self.ledger, self.log = llm, config, cap, ledger, log
        self.spent = json.loads(ledger.read_text())["spent_usd"] if ledger.is_file() else 0.0
        self.last_usage = None

    def complete_json(self, **kwargs):
        model_name = kwargs["model"]
        # Worst case: three characters per token on the way in, and the whole output allowance on the way out.
        size = len(kwargs["system"]) + len(kwargs["user"]) + len(json.dumps(kwargs["schema"]))
        worst = self.config.cost(model_name, size // 3 + 200, kwargs.get("max_tokens", 4000))
        if worst <= 0:
            raise BudgetStop(f"no price is configured for {model_name}, so the cap cannot be enforced")
        if self.spent + worst > self.cap:
            raise BudgetStop(f"spent ${self.spent:.4f}; the next call could cost ${worst:.4f}, past the ${self.cap:.2f} cap")
        self._llm.last_usage = None
        entry = {"schema": kwargs["schema_name"], "model": model_name, "max_tokens": kwargs.get("max_tokens")}
        try:
            result = self._llm.complete_json(**kwargs)
            entry["result"] = result
            return result
        except LLMError as exc:
            entry["error"] = f"{exc.__class__.__name__}: {exc}"[:600]
            raise
        finally:
            usage = getattr(self._llm, "last_usage", None)
            self.last_usage = usage
            if usage:
                cost = self.config.cost(model_name, usage["input_tokens"], usage["output_tokens"])
            else:  # an answer with no usage figures is charged at the worst case; a request that never got an answer is free
                cost = worst if entry.get("error", "").startswith("LLMBadOutput") or "result" in entry else 0.0
            self.spent += cost
            entry.update(usage=usage, cost_usd=cost, spent_usd=self.spent)
            self.ledger.write_text(json.dumps({"spent_usd": self.spent}))
            with self.log.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


class Scripted:
    """A free stand-in for the dry run: passes every screen, writes a thin explainer from the article's own sentences."""

    last_usage = {"input_tokens": 1000, "output_tokens": 500}

    def complete_json(self, **kwargs):
        name, user = kwargs["schema_name"], kwargs["user"]
        if name == "concept_screens":
            items = json.loads(re.search(r"<candidates>\n(.*)\n</candidates>", user, re.S).group(1))
            return {"results": [{"index": i["index"], "interest": 0.8, "depth": 0.8, "timeless": True, "suitable": True, "field": i["field"], "fields": [], "angle": "idea",
                                 "themes": [f"theme-{abs(hash(i['title'])) % 9999}"], "level": 3} for i in items]}
        if name == "discovery_explainer":
            material = json.loads(re.search(r"<material>\n(.*)\n</material>", user, re.S).group(1))
            sentences = [s for s in re.split(r"(?<=\.)\s+", material["article_text"]) if 40 < len(s) < 300 and "=" not in s][:6]
            block = lambda s: {"type": "paragraph", "text": s, "latex": "", "status": "established", "refs": ["S1"]}  # noqa: E731
            return {"title": material["topic"], "hook": sentences[0], "central_idea": sentences[1], "level": 3, "minutes": 3, "angle": "idea", "themes": [material["topic"]], "fields": [],
                    "sections": [{"heading": f"Part {n + 1}", "blocks": [block(sentences[2 * n]), block(sentences[2 * n + 1])]} for n in range(3)],
                    "open_questions": [], "deeper": [s["ref"] for s in material["sources"][1:4]], "related": [{"title": t, "why": "linked"} for t in material["link_list"][:3]]}
        if name == "claim_checks":
            claims = json.loads(re.search(r"<claims>\n(.*)\n</claims>", user, re.S).group(1))
            return {"results": [{"id": c["id"], "support": "supported", "status_ok": True} for c in claims]}
        return {"ideas": []}


def copy_database(source: Path, target: Path) -> None:
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="the database to copy (only read)")
    parser.add_argument("--cap", type=float, default=0.25)
    parser.add_argument("--review", type=int, default=16, help="discoveries for the quality review")
    parser.add_argument("--pool", type=int, default=24, help="ready discoveries to reach if the cap allows")
    parser.add_argument("--field-count", type=int, default=18)
    parser.add_argument("--per-field", type=int, default=4, help="candidates to find per field in a round")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--fake", action="store_true", help="scripted model, no cost")
    parser.add_argument("--key-root", type=Path, help="folder holding the .env with GROQ_API_KEY")
    args = parser.parse_args()
    if args.cap > 0.25:
        parser.error("the approved trial cap is $0.25")
    folder = ROOT / "data" / "scratch" / ("trial-dry" if args.fake else "trial")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "trial.db"
    if path.resolve() == args.source.resolve():
        parser.error("the source and the trial copy must differ")
    if not path.is_file():
        copy_database(args.source, path)
    conn = db.connect(path)
    now = db.utcnow()
    store.put_setting(conn, "enabled", True)
    conn.commit()
    config, models = fields.load(), ModelConfig.load()
    http = httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=90, follow_redirects=True)
    wiki = Wikipedia(http)

    def record_refusals(response: httpx.Response) -> None:
        """Keep why Groq refused a request, and the rate limits it states. Response bodies carry no credentials."""
        if response.status_code >= 400 and response.request.url.host == "api.groq.com":
            response.read()
            limits = {key: value for key, value in response.headers.items() if key.startswith("x-ratelimit") or key == "retry-after"}
            with (folder / "http_errors.log").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"status": response.status_code, "limits": limits, "body": response.text[:1500], "request_bytes": len(response.request.content)}, ensure_ascii=False) + "\n")

    http.event_hooks = {"response": [record_refusals]}
    if args.fake:
        client = Scripted()
    else:
        key = find_groq_api_key(args.key_root or ROOT)[0]
        client = GroqClient(key, http)
    capped = Capped(client, models, args.cap, folder / "ledger.json", folder / "calls.jsonl")
    llm = Meter(capped, models)
    outcomes, notes = [], []
    rng = random.Random(7)

    def ready() -> int:
        return conn.execute("SELECT COUNT(*) FROM cur_discoveries").fetchone()[0]

    def say(text: str) -> None:
        print(text, flush=True)

    try:
        # Rounds of: find candidates (free), screen them, write the best. A new round only while the pool is short.
        services = generate.GenServices(wiki=wiki, llm=llm, models=models, config=config, http=http, images_dir=folder / "curiosity" / "images")
        outages = 0
        for round_number in range(1, args.rounds + 1):
            if ready() >= args.pool or outages >= 5:
                break
            spread = list(config.fields)
            rng.shuffle(spread)
            stock = len(store.concepts(conn, "screened", limit=500)) + len(store.concepts(conn, "candidate", limit=500))
            if stock < args.pool - ready():
                for slug in spread[: args.field_count]:
                    report = candidates.fill_pool(conn, wiki, config, slug, args.per_field, db.utcnow(), rng=rng)
                    say(f"round {round_number} fill {slug}: +{report.added} skipped {report.skipped} failed={report.failed}")
                    notes.append({"round": round_number, "fill": slug, "added": report.added, "searched": report.searched, "skipped": report.skipped, "failed": report.failed})
            for _ in range(8):
                if not store.concepts(conn, "candidate", limit=1):
                    break
                report = screen.screen_pending(conn, llm, models.model_for("curiosity_screen"), wiki, config, db.utcnow(), limit=100)
                llm.flush(conn)
                say(f"round {round_number} screen: {report}  spent ${capped.spent:.4f}")
                notes.append({"round": round_number, "screen": report.__dict__})
            # Write: the best screened concept of the least covered field first.
            while ready() < args.pool and outages < 5:
                pool = store.concepts(conn, "screened", limit=200) + [c for c in store.concepts(conn, "failed", limit=50) if c["attempts"] < store.MAX_ATTEMPTS]
                if not pool:
                    break
                used = {row["field"]: row["n"] for row in conn.execute("SELECT field, COUNT(*) AS n FROM cur_discoveries GROUP BY field")}
                concept = sorted(pool, key=lambda c: (used.get(c["field"], 0), c["attempts"], -(c["score"] or 0)))[0]
                profile = model.profile_for(conn, config, db.utcnow())
                try:
                    result = generate.generate(conn, concept["id"], services, db.utcnow(), level=profile.level_for(concept["field"]))
                except LLMUnavailable as exc:
                    outages += 1
                    say(f"unavailable: {exc}")
                    outcomes.append({"title": concept["title"], "field": concept["field"], "status": "unavailable", "reason": str(exc)[:300]})
                    llm.flush(conn)
                    continue
                llm.flush(conn)
                outages = outages + 1 if result.status == "skipped" else 0
                outcomes.append({"title": concept["title"], "field": concept["field"], "status": result.status, "reason": result.reason, "id": result.discovery_id})
                say(f"{result.status:11} {concept['field']:20} {concept['title']}  {result.reason}  spent ${capped.spent:.4f}  ready {ready()}")
        # 4. The two model paths the loop above does not touch: bridge ideas and Explore next.
        made = [dict(row) for row in conn.execute("SELECT id, title, field, themes, related FROM cur_discoveries ORDER BY id")]
        if made:
            liked = [{"id": d["id"], "title": d["title"], "field": d["field"], "themes": json.loads(d["themes"])} for d in made[:3]]
            try:
                report = candidates.bridges(conn, llm, models.model_for("curiosity_ideate"), wiki, config, now, liked)
                notes.append({"bridges": report.__dict__})
                say(f"bridges: {report}")
            except (LLMError, Exception) as exc:  # noqa: BLE001 - recorded in the report
                if isinstance(exc, BudgetStop):
                    raise
                notes.append({"bridges_error": f"{exc.__class__.__name__}: {exc}"[:300]})
                say(f"bridges failed: {exc}")
            llm.flush(conn)
            source = next((d for d in made if json.loads(d["related"])), None)
            if source:
                title = json.loads(source["related"])[0]["title"]
                services_like = type("S", (), {"config": models, "http": http})()
                try:
                    explored = pipeline.explore(conn, services_like, llm, source["id"], title, db.utcnow(), db_path=path, wiki=wiki)
                    notes.append({"explore": {"from": source["title"], "to": title, **explored}})
                    say(f"explore next: {title} -> {explored}")
                except pipeline.ExploreError as exc:
                    notes.append({"explore": {"from": source["title"], "to": title, "status": exc.status, "reason": str(exc)}})
                    say(f"explore next refused: {exc}")
        # 5. Two sets, so the review has them on the page.
        for number in range(1, 3):
            if conn.execute("SELECT COUNT(*) FROM cur_sets").fetchone()[0] >= 2:
                break
            one = sets.new_set(conn, config, db.utcnow(), seed=number, enforce_allowance=False)
            say(f"set {number}: {len(one['items']) if one else 0} discoveries")
    except BudgetStop as exc:
        say(f"STOPPED AT THE CAP: {exc}")
        notes.append({"budget_stop": str(exc)})
        conn.execute("UPDATE cur_concepts SET status = 'screened' WHERE status = 'writing'")
        conn.commit()
    finally:
        llm.flush(conn)
        previous = json.loads((folder / "results.json").read_text(encoding="utf-8")) if (folder / "results.json").is_file() else []
        previous.append({"started": db.iso(now), "fake": args.fake, "spent_usd": capped.spent, "ready": ready(), "concepts": store.concept_counts(conn), "outcomes": outcomes, "notes": notes})
        (folder / "results.json").write_text(json.dumps(previous, indent=1, ensure_ascii=False), encoding="utf-8")
        say(f"done: {ready()} discoveries, estimated spend ${capped.spent:.4f}")
        conn.close()
        http.close()


if __name__ == "__main__":
    main()
