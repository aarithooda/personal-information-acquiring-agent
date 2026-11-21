"""PIA Curiosity: a personalised intellectual discovery feed. See docs/curiosity/PLAN.md.

Isolation rules (pinned by tests/test_curiosity_isolation.py): nothing in this package writes `topics.affinity`,
`domains.affinity`, item scores, `events` or `feedback`, and nothing imports from `pia.discuss`. Only `worker.py`
and `server/app.py` import this package.
"""
