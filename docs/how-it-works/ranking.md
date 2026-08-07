---
icon: lucide/list-ordered
---

# Ranking

Ranking has two layers.

`src/casita/rank.py` is the deterministic sorter. It handles explicit pipeline
state, votes, filtered listings, and heuristic score. Human engagement beats a
fresh LLM rank because an active conversation is real work.

`src/casita/llm.py` is the preference ranker. `rank_listings` builds a compact
brief for each listing, adds route summaries, attaches current feedback, and
asks Gemini to return every listing with:

- a rank
- a one-sentence reason
- a severity: `ok`, `concerns`, or `filtered`

The ranking policy keeps the personal assumptions: large dogs, SF walkability,
Marin drive context, trail or beach access, and practical livability.

## Which anchor gets named

Each anchor group collapses to one name — on the card, in the deterministic
score, and in the brief Gemini reads. Plain "closest wins" made two of the
policy's own preferences unreachable: the prompt calls Baker the preferred
beach and Arsicault the preferred bakery, but a favorite one minute farther
than a rival never got named, so the instruction had nothing to fire on.

`walk.preferred_or_nearest` fixes that with the only margin the codebase
already believes in. `rank._walk_bonus` does not score minutes; it scores
*steps* — "a 5-min walk should clearly beat 20-min, but 20 vs 25 is noise."
A preferred anchor takes the row when it lands in the same step as the closest
one. When the closest anchor is a step better, it keeps the row: a real
distance advantage is never traded away for a preference.

The margin is therefore not a new tuning knob. `walk.distance_bucket` owns
where the steps fall and `rank._walk_bonus` owns what each is worth, so every
swap this rule makes is one the score already called a tie — the deterministic
score cannot move, by construction. Past the last step the scale stops
resolving (40 minutes and 100 minutes are both simply "too far"), so the rule
stops there too rather than promoting a favorite twice as far away.

Favorites are stated per market, so they are scoped per market. The policy
names Baker for SF and Muir / Stinson for Marin, and it names Arsicault only
under "For SF listings" — the Marin bakery bar is deliberately "don't
over-penalize", not a pick. `Anchor.preferred_in` carries the markets that
prefer an anchor, and `walk.market_of` decides which set applies using the
same north-of-37.84 test that chooses walk-vs-drive routing. Without that
scoping a Sausalito listing kept Baker Beach, which is often genuinely its
closest beach but is not its favorite.

Groups with no favorite in the listing's market — trails anywhere, bakeries in
Marin — are unaffected and still resolve to the plain minimum.

## Ways This Could Go Further

Ranking is deliberately still prompt-centric and Vertex-only. A future version
could make policy changes easier to evaluate, compare deterministic and LLM
rank movement, or support another model backend.
