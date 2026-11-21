"""The platform schema, as forward-only migrations (PRAGMA user_version), like v1's `pia.db`.

Never edit a released migration; append a new one. See docs/platform/ARCHITECTURE.md, "Data model".
"""

MIGRATIONS = [
    """
    CREATE TABLE domains (
        id          INTEGER PRIMARY KEY,
        slug        TEXT NOT NULL UNIQUE,
        name        TEXT NOT NULL,
        short       TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        position    INTEGER NOT NULL DEFAULT 0,
        hue         INTEGER NOT NULL DEFAULT 220,
        weight      REAL NOT NULL DEFAULT 1.0,     -- the owner's explicit setting: 0 hidden, 1 normal, 1.5 priority
        affinity    REAL NOT NULL DEFAULT 0,       -- learned from behaviour, in [-1, 1]
        enabled     INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE topics (
        id         INTEGER PRIMARY KEY,
        slug       TEXT NOT NULL UNIQUE,
        name       TEXT NOT NULL,
        kind       TEXT NOT NULL DEFAULT 'topic' CHECK (kind IN ('topic','org','person','tech')),
        domain_id  INTEGER REFERENCES domains(id) ON DELETE SET NULL,
        aliases    TEXT NOT NULL DEFAULT '[]',
        level      INTEGER CHECK (level IN (-2,-1,1,2,3)),  -- NULL unrated, -2 muted, -1 not interested, 1 somewhat, 2 high, 3 priority
        affinity   REAL NOT NULL DEFAULT 0,                  -- learned, in [-1, 1]
        origin     TEXT NOT NULL DEFAULT 'seed' CHECK (origin IN ('seed','user','discovered')),
        item_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        rated_at   TEXT
    );
    CREATE INDEX idx_topics_domain ON topics(domain_id);

    CREATE TABLE organisations (
        id         INTEGER PRIMARY KEY,
        name       TEXT NOT NULL UNIQUE,
        homepage   TEXT,
        notes      TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    );

    CREATE TABLE sources (
        id               INTEGER PRIMARY KEY,
        name             TEXT NOT NULL UNIQUE,
        kind             TEXT NOT NULL,
        url              TEXT,
        homepage         TEXT,
        description      TEXT NOT NULL DEFAULT '',
        config           TEXT NOT NULL DEFAULT '{}',
        domains          TEXT NOT NULL DEFAULT '[]',     -- domain slugs this source belongs to
        general          INTEGER NOT NULL DEFAULT 0,     -- 1: mixed-topic source; its domains are only a fallback
        status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('candidate','active','paused','rejected')),
        origin           TEXT NOT NULL DEFAULT 'builtin' CHECK (origin IN ('builtin','user','discovered')),
        purpose          TEXT NOT NULL DEFAULT 'news' CHECK (purpose IN ('news','opportunities')),
        trust            REAL NOT NULL DEFAULT 0.6,
        quality          REAL NOT NULL DEFAULT 0,        -- learned adjustment from "poor quality" feedback, in [-1, 0]
        interval_minutes INTEGER NOT NULL DEFAULT 180,
        next_fetch_at    TEXT,
        last_ok_at       TEXT,
        last_error       TEXT,
        failures         INTEGER NOT NULL DEFAULT 0,
        state            TEXT NOT NULL DEFAULT '{}',     -- adapter-private memory (e.g. links a page watcher has seen)
        evaluation       TEXT,                            -- JSON written by source evaluation (candidates)
        reason           TEXT NOT NULL DEFAULT '',       -- why PIA proposed it
        org_id           INTEGER REFERENCES organisations(id) ON DELETE CASCADE,
        created_at       TEXT NOT NULL,
        decided_at       TEXT
    );
    CREATE INDEX idx_sources_status ON sources(status);

    CREATE TABLE fetch_runs (
        id            INTEGER PRIMARY KEY,
        source_id     INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
        started_at    TEXT NOT NULL,
        fetched_until TEXT,                -- the per-source cursor; set on success only
        ok            INTEGER NOT NULL,
        error         TEXT,
        item_count    INTEGER NOT NULL DEFAULT 0,
        new_count     INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX idx_fetch_runs_source ON fetch_runs(source_id, id);

    CREATE TABLE items (
        id               INTEGER PRIMARY KEY,
        canonical_url    TEXT NOT NULL UNIQUE,
        url              TEXT NOT NULL,
        title            TEXT NOT NULL,
        content          TEXT,                 -- text the source itself supplied (abstract, feed summary); never overwritten
        author           TEXT,
        published_at     TEXT,                 -- NULL when the source gave none; never invented
        acquired_at      TEXT NOT NULL,
        sort_at          TEXT NOT NULL,        -- COALESCE(published_at, acquired_at): the Latest ordering
        source_id        INTEGER REFERENCES sources(id) ON DELETE SET NULL,
        source_name      TEXT NOT NULL,        -- kept so attribution survives a deleted source
        kind             TEXT NOT NULL DEFAULT 'article',
        domain_id        INTEGER REFERENCES domains(id) ON DELETE SET NULL,
        signals          TEXT NOT NULL DEFAULT '{}',
        stage            TEXT NOT NULL DEFAULT 'new' CHECK (stage IN ('new','classified','assessed')),
        assess_attempts  INTEGER NOT NULL DEFAULT 0,
        summary          TEXT NOT NULL DEFAULT '',
        model_importance REAL,                 -- what the assessment model said (0-1); NULL = not assessed
        fit              REAL,                 -- optional personal-fit judgement (Jev), 0-1
        importance       REAL NOT NULL DEFAULT 0,
        relevance        REAL NOT NULL DEFAULT 0,
        popularity       REAL NOT NULL DEFAULT 0,
        context_boost    REAL NOT NULL DEFAULT 0,
        boosted_at       TEXT,
        score            REAL NOT NULL DEFAULT 0,   -- time-independent blend
        rank             REAL NOT NULL DEFAULT 0,   -- score with recency applied; refreshed by the worker
        muted            INTEGER NOT NULL DEFAULT 0,
        read_at          TEXT,
        saved_at         TEXT,
        dismissed_at     TEXT,
        opened_at        TEXT,
        notified         INTEGER NOT NULL DEFAULT 0,
        related_done     INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX idx_items_sort ON items(sort_at);
    CREATE INDEX idx_items_rank ON items(rank);
    CREATE INDEX idx_items_stage ON items(stage);
    CREATE INDEX idx_items_saved ON items(saved_at) WHERE saved_at IS NOT NULL;

    CREATE TABLE item_sources (
        item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        source_name TEXT NOT NULL,
        source_id   INTEGER REFERENCES sources(id) ON DELETE SET NULL,
        external_id TEXT,
        url         TEXT,
        seen_at     TEXT NOT NULL,
        PRIMARY KEY (item_id, source_name)
    );

    CREATE TABLE item_domains (
        item_id   INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        domain_id INTEGER NOT NULL REFERENCES domains(id) ON DELETE CASCADE,
        weight    REAL NOT NULL DEFAULT 1,
        PRIMARY KEY (item_id, domain_id)
    );
    CREATE INDEX idx_item_domains_domain ON item_domains(domain_id, item_id);

    CREATE TABLE item_topics (
        item_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
        weight   REAL NOT NULL DEFAULT 1,
        PRIMARY KEY (item_id, topic_id)
    );
    CREATE INDEX idx_item_topics_topic ON item_topics(topic_id, item_id);

    CREATE TABLE judgements (
        id         INTEGER PRIMARY KEY,
        item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        task       TEXT NOT NULL,
        provider   TEXT NOT NULL,
        model      TEXT NOT NULL,
        version    TEXT NOT NULL,
        payload    TEXT NOT NULL,        -- the model's raw answer for this item (JSON)
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_judgements_item ON judgements(item_id, task);

    CREATE TABLE briefs (
        item_id    INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
        summary    TEXT NOT NULL,
        why        TEXT NOT NULL DEFAULT '',
        key_points TEXT NOT NULL DEFAULT '[]',
        sections   TEXT NOT NULL DEFAULT '[]',   -- [{"heading": ..., "body": ...}], chosen to suit the item kind
        basis      TEXT NOT NULL DEFAULT 'source_text',  -- what the brief was written from
        model      TEXT NOT NULL,
        version    TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE item_texts (
        item_id    INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
        final_url  TEXT,
        fetched_at TEXT NOT NULL,
        ok         INTEGER NOT NULL,
        text       TEXT,
        extractor  TEXT NOT NULL DEFAULT '',
        error      TEXT
    );

    CREATE TABLE relations (
        item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,   -- the newer item
        other_id   INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,   -- the earlier one it relates to
        kind       TEXT NOT NULL CHECK (kind IN ('same_story','related','references')),
        score      REAL NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (item_id, other_id)
    );
    CREATE INDEX idx_relations_other ON relations(other_id);

    CREATE TABLE opportunities (
        item_id           INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
        organisation      TEXT NOT NULL DEFAULT '',
        programme         TEXT NOT NULL DEFAULT '',
        type              TEXT NOT NULL DEFAULT 'other',
        eligibility       TEXT NOT NULL DEFAULT '',
        year_requirements TEXT NOT NULL DEFAULT '',
        first_year        TEXT NOT NULL DEFAULT 'unknown' CHECK (first_year IN ('yes','no','unknown')),
        location          TEXT NOT NULL DEFAULT '',
        mode              TEXT NOT NULL DEFAULT '',
        deadline          TEXT,                  -- ISO date, NULL when unknown
        deadline_text     TEXT NOT NULL DEFAULT '',
        start_date        TEXT NOT NULL DEFAULT '',
        duration          TEXT NOT NULL DEFAULT '',
        qualifications    TEXT NOT NULL DEFAULT '',
        apply_url         TEXT,
        extracted_by      TEXT NOT NULL DEFAULT 'rules',
        status            TEXT NOT NULL DEFAULT '' CHECK (status IN ('','interested','planning','applied','accepted','rejected')),
        status_at         TEXT,
        notes             TEXT NOT NULL DEFAULT '',
        created_at        TEXT NOT NULL
    );
    CREATE INDEX idx_opportunities_deadline ON opportunities(deadline);

    CREATE TABLE feedback (
        id         INTEGER PRIMARY KEY,
        item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        kind       TEXT NOT NULL CHECK (kind IN ('like','useful','not_relevant','low_quality','not_interested_topic')),
        reason     TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        UNIQUE (item_id, kind)
    );

    CREATE TABLE events (
        id         INTEGER PRIMARY KEY,
        item_id    INTEGER REFERENCES items(id) ON DELETE CASCADE,
        kind       TEXT NOT NULL,
        ref        TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_events_kind ON events(kind, created_at);

    CREATE TABLE notifications (
        id         INTEGER PRIMARY KEY,
        item_id    INTEGER REFERENCES items(id) ON DELETE CASCADE,
        level      TEXT NOT NULL CHECK (level IN ('interesting','important','critical')),
        title      TEXT NOT NULL,
        body       TEXT NOT NULL DEFAULT '',
        reason     TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        seen_at    TEXT
    );
    CREATE INDEX idx_notifications_created ON notifications(created_at);

    CREATE TABLE devices (
        id           INTEGER PRIMARY KEY,
        name         TEXT NOT NULL,
        token_hash   TEXT NOT NULL UNIQUE,
        created_at   TEXT NOT NULL,
        last_seen_at TEXT,
        revoked_at   TEXT
    );

    CREATE TABLE deliveries (
        notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
        device_id       INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
        delivered_at    TEXT NOT NULL,
        PRIMARY KEY (notification_id, device_id)
    );

    CREATE TABLE llm_usage (
        id            INTEGER PRIMARY KEY,
        at            TEXT NOT NULL,
        provider      TEXT NOT NULL,
        model         TEXT NOT NULL,
        task          TEXT NOT NULL,
        input_tokens  INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd      REAL NOT NULL DEFAULT 0,
        items         INTEGER NOT NULL DEFAULT 0,
        latency_ms    INTEGER NOT NULL DEFAULT 0,
        ok            INTEGER NOT NULL DEFAULT 1,
        error         TEXT
    );
    CREATE INDEX idx_llm_usage_at ON llm_usage(at);

    CREATE TABLE runs (
        id          INTEGER PRIMARY KEY,
        kind        TEXT NOT NULL,
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        ok          INTEGER,
        stats       TEXT NOT NULL DEFAULT '{}',
        error       TEXT
    );

    CREATE TABLE settings (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );

    -- Full-text index. Kept in step by triggers so no code path can forget it.
    CREATE VIRTUAL TABLE items_fts USING fts5(title, body, summary, tokenize = 'porter unicode61');
    CREATE TRIGGER items_fts_insert AFTER INSERT ON items BEGIN
        INSERT INTO items_fts(rowid, title, body, summary) VALUES (new.id, new.title, COALESCE(new.content, ''), new.summary);
    END;
    CREATE TRIGGER items_fts_update AFTER UPDATE OF title, content, summary ON items BEGIN
        DELETE FROM items_fts WHERE rowid = old.id;
        INSERT INTO items_fts(rowid, title, body, summary) VALUES (new.id, new.title, COALESCE(new.content, ''), new.summary);
    END;
    CREATE TRIGGER items_fts_delete AFTER DELETE ON items BEGIN
        DELETE FROM items_fts WHERE rowid = old.id;
    END;
    """,
    # v2: the Sources page and source-quality learning look items up by source.
    """
    CREATE INDEX idx_items_source ON items(source_id);
    """,
    # v3: PIA Curiosity (docs/curiosity/PLAN.md, section 6). Its own tables, prefixed cur_; nothing above is altered.
    """
    CREATE TABLE cur_concepts (                -- a candidate idea, before and after it becomes a discovery
        id            INTEGER PRIMARY KEY,
        key           TEXT NOT NULL UNIQUE,    -- 'wd:Q12345', or 'enwiki:<pageid>' when no Wikidata ID exists
        title         TEXT NOT NULL,           -- canonical Wikipedia title after redirects
        pageid        INTEGER,
        field         TEXT NOT NULL,           -- primary field slug (config/curiosity.toml)
        origin        TEXT NOT NULL CHECK (origin IN ('pool','bridge','related','library')),
        origin_ref    TEXT NOT NULL DEFAULT '',   -- e.g. the discovery id a bridge or related concept came from
        quality       TEXT NOT NULL DEFAULT '{}', -- {"badge":"good|featured|none","bytes":..,"refs":..,"views30":..}
        screen        TEXT,                       -- raw screening answer (JSON)
        score         REAL,                       -- screened interest x depth x suitability, 0..1
        status        TEXT NOT NULL DEFAULT 'candidate'
                      CHECK (status IN ('candidate','screened','rejected','writing','ready','failed','quarantined','used')),
        attempts      INTEGER NOT NULL DEFAULT 0,
        reason        TEXT NOT NULL DEFAULT '',   -- why rejected, failed or quarantined
        created_at    TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    );
    CREATE INDEX idx_cur_concepts_status ON cur_concepts(status, field);

    CREATE TABLE cur_discoveries (
        id            INTEGER PRIMARY KEY,
        concept_id    INTEGER NOT NULL UNIQUE REFERENCES cur_concepts(id) ON DELETE CASCADE,
        title         TEXT NOT NULL,
        hook          TEXT NOT NULL,
        central_idea  TEXT NOT NULL,
        body          TEXT NOT NULL,           -- JSON: sections[{heading, blocks[{type,text,latex,status,refs[]}]}], open_questions[]
        field         TEXT NOT NULL,           -- primary field
        fields        TEXT NOT NULL DEFAULT '[]',  -- secondary fields (max 2)
        angle         TEXT NOT NULL CHECK (angle IN ('story','idea','puzzle','phenomenon','experiment','invention','person','debate')),
        themes        TEXT NOT NULL DEFAULT '[]',  -- 2-4 normalised theme slugs
        level         INTEGER NOT NULL CHECK (level BETWEEN 1 AND 5),
        minutes       INTEGER NOT NULL,
        related       TEXT NOT NULL DEFAULT '[]',  -- [{title, key?, why}] resolved to real articles
        image         TEXT,                        -- JSON {path, credit, licence, source_url} or NULL
        verify        TEXT NOT NULL DEFAULT '{}',  -- {"checked":n,"dropped":n,"numbers_flagged":[..],"model":..}
        model         TEXT NOT NULL,
        version       TEXT NOT NULL,               -- prompt version
        status        TEXT NOT NULL DEFAULT 'ready' CHECK (status IN ('ready','shown','withdrawn')),
        created_at    TEXT NOT NULL,
        shown_at      TEXT,                        -- first time it appeared in a set
        opened_at     TEXT,
        saved_at      TEXT,
        withdrawn_reason TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX idx_cur_discoveries_status ON cur_discoveries(status, field);
    CREATE INDEX idx_cur_discoveries_saved ON cur_discoveries(saved_at) WHERE saved_at IS NOT NULL;

    CREATE TABLE cur_sources (                 -- what a discovery was written from, and where to go deeper
        id            INTEGER PRIMARY KEY,
        discovery_id  INTEGER NOT NULL REFERENCES cur_discoveries(id) ON DELETE CASCADE,
        ref           TEXT NOT NULL,           -- 'S1', 'S2'...: the id blocks cite
        role          TEXT NOT NULL CHECK (role IN ('grounding','deeper','library')),
        kind          TEXT NOT NULL CHECK (kind IN ('encyclopedia','paper','book','article','web','pia_item')),
        title         TEXT NOT NULL,
        url           TEXT,
        publisher     TEXT NOT NULL DEFAULT '',
        year          TEXT NOT NULL DEFAULT '',
        doi           TEXT,
        isbn          TEXT,
        licence       TEXT NOT NULL DEFAULT '',
        item_id       INTEGER REFERENCES items(id) ON DELETE SET NULL,   -- when it is an item PIA already has
        UNIQUE (discovery_id, ref)
    );

    CREATE TABLE cur_texts (                   -- grounding text cache, by canonical URL (private analysis cache)
        canonical_url TEXT PRIMARY KEY,
        fetched_at    TEXT NOT NULL,
        ok            INTEGER NOT NULL,
        text          TEXT,
        citations     TEXT NOT NULL DEFAULT '[]',  -- parsed from the article's reference list
        links         TEXT NOT NULL DEFAULT '[]',  -- main-namespace article links, for related concepts
        revision      TEXT,                        -- Wikipedia revision id, for provenance
        error         TEXT
    );

    CREATE TABLE cur_sets (
        id            INTEGER PRIMARY KEY,
        created_at    TEXT NOT NULL,
        exploration   TEXT NOT NULL,           -- comfort | balanced | adventurous at the time
        plan          TEXT NOT NULL,           -- JSON: target mix, actual mix, seed, shortfall
        partial       INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE cur_set_items (
        set_id        INTEGER NOT NULL REFERENCES cur_sets(id) ON DELETE CASCADE,
        discovery_id  INTEGER NOT NULL REFERENCES cur_discoveries(id) ON DELETE CASCADE,
        position      INTEGER NOT NULL,
        dimension     TEXT NOT NULL CHECK (dimension IN ('familiar','adjacent','unexpected')),
        why           TEXT NOT NULL,           -- the margin note, written by code from the composition reason
        PRIMARY KEY (set_id, discovery_id)
    );
    CREATE INDEX idx_cur_set_items_discovery ON cur_set_items(discovery_id);

    CREATE TABLE cur_feedback (                -- the CURRENT explicit judgement; changing it replaces it (undo = clear)
        discovery_id  INTEGER PRIMARY KEY REFERENCES cur_discoveries(id) ON DELETE CASCADE,
        interest      TEXT CHECK (interest IN ('very','interesting','neutral','not','knew')),
        difficulty    TEXT CHECK (difficulty IN ('easy','right','hard')),
        updated_at    TEXT NOT NULL,           -- when the interest rating was last set
        difficulty_at TEXT                     -- when the difficulty answer was last set
    );

    CREATE TABLE cur_events (                  -- implicit behaviour; the interest model is recomputed from this + cur_feedback
        id            INTEGER PRIMARY KEY,
        discovery_id  INTEGER REFERENCES cur_discoveries(id) ON DELETE CASCADE,
        kind          TEXT NOT NULL CHECK (kind IN ('impression','open','read','dwell','bounce','save','unsave','revisit',
                                                    'source_click','related_click','explore_next','report')),
        value         REAL NOT NULL DEFAULT 0, -- seconds for dwell, fraction for scroll depth
        ref           TEXT NOT NULL DEFAULT '',
        created_at    TEXT NOT NULL
    );
    CREATE INDEX idx_cur_events_discovery ON cur_events(discovery_id, kind);
    CREATE INDEX idx_cur_events_at ON cur_events(created_at);

    CREATE TABLE cur_field_prefs (             -- the owner's explicit field controls (never learned)
        field         TEXT PRIMARY KEY,
        preference    TEXT NOT NULL CHECK (preference IN ('more','less','muted')),
        updated_at    TEXT NOT NULL
    );

    -- Full-text index over discoveries, kept in step by triggers (as items_fts is). Themes are a JSON array of
    -- slugs; the index holds them as plain words.
    CREATE VIRTUAL TABLE cur_fts USING fts5(title, hook, central_idea, themes, tokenize = 'porter unicode61');
    CREATE TRIGGER cur_fts_insert AFTER INSERT ON cur_discoveries BEGIN
        INSERT INTO cur_fts(rowid, title, hook, central_idea, themes)
        VALUES (new.id, new.title, new.hook, new.central_idea, COALESCE((SELECT group_concat(replace(value, '-', ' '), ' ') FROM json_each(new.themes)), ''));
    END;
    CREATE TRIGGER cur_fts_update AFTER UPDATE OF title, hook, central_idea, themes ON cur_discoveries BEGIN
        DELETE FROM cur_fts WHERE rowid = old.id;
        INSERT INTO cur_fts(rowid, title, hook, central_idea, themes)
        VALUES (new.id, new.title, new.hook, new.central_idea, COALESCE((SELECT group_concat(replace(value, '-', ' '), ' ') FROM json_each(new.themes)), ''));
    END;
    CREATE TRIGGER cur_fts_delete AFTER DELETE ON cur_discoveries BEGIN
        DELETE FROM cur_fts WHERE rowid = old.id;
    END;
    """,
]
