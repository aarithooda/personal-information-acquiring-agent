# A more engaging Today: short design

Approved by the owner on 23 December 2026.

**Why.** PIA is opened in free time to find engaging news. The items the owner opens and marks useful are mostly
stories; the page mostly offered technical papers, repeated a story told by two outlets, and had no memory of a gap.

**Goals.** Stories first, each story once, more variety, a catch-up after a gap, a surprise on demand, a better-looking page.

**Not goals.** No model calls for any of it, no change to scores, ratings, spaces, saved items or mail filters, nothing
that depends on where PIA runs, no endless feed.

**Approaches considered.**

1. Better picks and a better page. *Chosen:* fixes what is seen first and costs nothing to run.
2. Model-written introductions. Fun to read, but they spend a limited quota and can be wrong. Possible later.
3. An endless feed. Easy to scroll, but it buries the good stories.

**How it works** (`src/pia/store/today.py`; arithmetic and SQL over stored data)

| Part | Rule |
|---|---|
| One story once | Linked or near-identical headlines within ten days are one story; other outlets are listed under it. A story already read or dismissed does not return through another outlet. A second angle on a subject does not get its own place beside the first. |
| Stories first | Seven places. At most one paper or repository, and only if people are talking about it or the day is quiet. A paper with 250 points on Hacker News, or one a news outlet covered, counts as a story. |
| Variety | At most two places for one space. |
| While you were away | After two days or more, Today shows the best of the gap by score, not by freshness. Looks less than six hours apart are one visit. Stored as one setting, `visit`. |
| Surprise me | Draws a space evenly, then one of its ten best unread stories of the last 60 days. The reader does not write a brief for a surprise unless asked. |
| Opening lines | An item without a summary shows the source's own first sentences. |

**Effect on model use.** Lower. Briefs are written ahead only for the stories Today shows: 7 candidates instead of 12.
Opening an ordinary story still writes its brief when a model is configured, as before.
