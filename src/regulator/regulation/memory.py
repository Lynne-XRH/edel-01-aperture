"""One real, serializable FSRS card per profile/domain. No physiological input here."""

import json
import math
from datetime import timedelta
from importlib.metadata import version
from uuid import UUID

from fsrs import Card, Rating, Scheduler

from ..contracts import CardSnapshot, DomainPlasticityState, Feedback
from ..errors import Refusal
from ..folding import digest, key

VERSION = version("fsrs")
RATINGS = {"OVERLOADED": Rating.Again, "COMFORTABLE": Rating.Good, "EXPANDED": Rating.Easy}


def mastery(difficulty, stability, retrievability, days):
    if None in (difficulty, stability, retrievability):
        return 0.0, 1
    s = min(1, max(0, math.log1p(stability) / math.log(31)))
    d = min(1, max(0, (10 - difficulty) / 9))
    m = retrievability * (0.2 + 0.5 * s + 0.3 * d)
    return m, min(
        1 + sum(m >= t for t in (0.2, 0.4, 0.6, 0.8)), 1 + sum(days >= n for n in (1, 2, 4, 7))
    )


class Memory:
    def __init__(self, db, clock):
        if VERSION != "6.3.4":
            raise RuntimeError("FSRS configuration migration required")
        self.db = db
        self.clock = clock
        self.scheduler = Scheduler(enable_fuzzing=False)
        config = {"version": VERSION, "scheduler": self.scheduler.to_dict()}
        self.config = digest(config)
        with db.write() as c:
            c.execute(
                "INSERT OR IGNORE INTO configs VALUES(?,?)", (self.config, json.dumps(config))
            )

    def _load(self, c, profile, domain, now):
        row = c.execute(
            "SELECT * FROM cards WHERE profile=? AND domain=?", (str(profile), key(domain))
        ).fetchone()
        if not row:
            # Local stable ID, below the maximum JSON-safe integer.
            self.db.check()
            card = Card(card_id=int(digest([str(profile), domain])[:13], 16), due=now)
            c.execute(
                "INSERT INTO cards VALUES(?,?,?,0,0,?)",
                (str(profile), domain, self.config, card.to_json()),
            )
            return card, 0, 0
        if row["config"] != self.config:
            raise Refusal("config_migration", 409)
        return Card.from_json(row["card"]), row["version"], row["days"]

    def _state(self, profile, domain, card, ver, days, now):
        r = (
            self.scheduler.get_card_retrievability(card, current_datetime=now)
            if card.last_review
            else None
        )
        m, b = mastery(card.difficulty, card.stability, r, days)
        return DomainPlasticityState(
            profile_id=profile,
            domain_id=domain,
            state_version=ver,
            scheduler_version=VERSION,
            scheduler_config_id=self.config,
            card=CardSnapshot.model_validate_json(card.to_json()),
            reviewed_days=days,
            review_count=ver,
            as_of=now,
            retrievability=r,
            mastery=m,
            baseline_level=b,
        )

    def state(self, profile: UUID, domain):
        now = self.clock.utc()
        with self.db.lock:
            args = self._load(self.db.conn, profile, domain, now)
        return self._state(profile, domain, *args, now)

    def curve(self, profile, domain, offsets=(0, 1, 7, 30)):
        now = self.clock.utc()
        with self.db.lock:
            args = self._load(self.db.conn, profile, domain, now)
        return [self._state(profile, domain, *args, now + timedelta(days=i)) for i in offsets]

    def prior(self, profile, request):
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT * FROM feedback WHERE id=?", (str(request.feedback_id),)
            ).fetchone()
            if row:
                if row["profile"] != str(profile) or row["request"] != request.model_dump_json():
                    raise Refusal("feedback_conflict", 409)
                return DomainPlasticityState.model_validate_json(row["result"])
            return None

    def review(self, profile, domain, fingerprint, request: Feedback):
        """The caller has already bound and checked the displayed exposure under the DB lock."""
        now = self.clock.utc()
        with self.db.write() as c:
            old = self.prior(profile, request)
            if old:
                return old, False
            card, ver, days = self._load(c, profile, domain, now)
            if request.state_version != ver:
                raise Refusal("stale_card", 409)
            if card.last_review and now < card.last_review:
                raise Refusal("time_reversal", 409)
            if c.execute(
                "SELECT 1 FROM feedback WHERE exposure=?", (str(request.exposure_id),)
            ).fetchone():
                raise Refusal("used_exposure", 409)
            if c.execute(
                """SELECT 1 FROM feedback WHERE profile=? AND domain=?
                AND fingerprint=? AND at>?""",
                (str(profile), domain, fingerprint, now.timestamp() - 600),
            ).fetchone():
                raise Refusal("duplicate_review", 409)
            if card.last_review is None or card.last_review.date() != now.date():
                days += 1
            new, log = self.scheduler.review_card(
                card, RATINGS[request.rating], review_datetime=now
            )
            state = self._state(profile, domain, new, ver + 1, days, now)
            c.execute(
                """UPDATE cards SET card=?,version=?,days=?
                WHERE profile=? AND domain=?""",
                (new.to_json(), ver + 1, days, str(profile), domain),
            )
            c.execute(
                "INSERT INTO feedback VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    str(request.feedback_id),
                    str(request.exposure_id),
                    str(profile),
                    domain,
                    fingerprint,
                    now.timestamp(),
                    request.model_dump_json(),
                    state.model_dump_json(),
                    log.to_json(),
                ),
            )
            c.execute(
                """INSERT INTO history VALUES(?,?,?,1,?) ON CONFLICT(profile,domain,day)
                DO UPDATE SET reviews=reviews+1,checkpoint=excluded.checkpoint""",
                (str(profile), domain, now.date().isoformat(), state.model_dump_json()),
            )
            c.execute("DELETE FROM feedback WHERE at<?", (now.timestamp() - 90 * 86400,))
            return state, True
