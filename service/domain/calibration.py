"""Scale-invariant historical coverage calibration for the next issue.

The calibration combines two signals for every requested language:

* ``counts`` -- the language's recent published counts (the historical
  sample).  Multiplying every count by the same factor (for example ten)
  must leave every calibrated ordering unchanged, so all count work is
  normalized into ratios before it influences a decision.
* ``opportunities`` -- the number of currently publishable editions for the
  language (cleared, in-window, not withdrawn and fitting the issue space).
  A language without an opportunity this issue is excluded from the gap:
  it cannot be asked to fill a slot it has no draft for.

Carry-over promises from earlier periods are adjudicated by the service with
a stable queue (oldest unresolved commitment first, then largest gap, then
the operator-declared language order).  Every basis is frozen with its plan
and calibration record so retries never re-sample history.
"""
from collections import Counter
from fractions import Fraction
import json

from ..codec import encode
from ..errors import ServiceError
from . import feeds

# Fixed-point scale for the integer calibration weights used by the packer.
# The weights are derived from exact rational gaps, so scaling the sample by
# a common factor yields bit-identical weights.
GAP_SCALE = 100
COUNT_MAX = 10 ** 12

CALIBRATION_RULE = ("opportunity_share_minus_recent_share;"
                    "current_max_gap_mandatory;carry_promises_oldest_first")


def validate_counts(counts, languages):
    if not isinstance(counts, dict) or set(counts) != set(languages):
        raise ValueError("Previous coverage must name every requested language")
    return {language: feeds.number(counts[language], f"previous_coverage.{language}", 0, COUNT_MAX)
            for language in languages}


def opportunities_from_groups(groups):
    """Count eligible publishable editions per language across story groups."""
    totals = Counter()
    for variants in groups:
        for entry in variants:
            totals[entry["language"]] += 1
    return dict(totals)


def _gap_parts(opportunity, opportunity_total, count, count_total, language_count):
    """Return ``(numerator, denominator, fixed_weight, fraction, gap_float)``.

    The gap is ``opportunity_share - recent_share`` when recent counts exist
    among publishable languages; with no recent sample the recent share is the
    uniform ``1/k`` target.  All arithmetic for the weight is integral and
    floor-divided, which is exactly invariant under common sample scaling.
    """
    if count_total > 0:
        numerator = opportunity * count_total - count * opportunity_total
        denominator = opportunity_total * count_total
    else:
        numerator = opportunity * language_count - opportunity_total
        denominator = opportunity_total * language_count
    weight = (GAP_SCALE * numerator) // denominator
    fraction = Fraction(numerator, denominator)
    return numerator, denominator, weight, fraction, numerator / denominator


def compute_basis(languages, counts, opportunities, promises=(), *, issue=None, plan_id=None):
    """Build the frozen calibration basis for one planning request.

    ``languages`` preserves the operator-declared order (used as the final
    deterministic tie-break).  ``counts`` maps every requested language to
    its recent published count.  ``opportunities`` maps language to the number
    of currently eligible editions.  ``promises`` is the ordered iterable of
    open carry-over commitment records from earlier periods.
    """
    counts = validate_counts(counts, languages)
    opportunities = {language: int(opportunities.get(language, 0) or 0) for language in languages}
    order_index = {language: index for index, language in enumerate(languages)}

    active = [language for language in languages if opportunities[language] > 0]
    excluded = [{"language": language, "reason": "no_publishable_edition"}
                for language in languages if opportunities[language] == 0]

    basis = {
        "calibration_version": 1,
        "rule": CALIBRATION_RULE,
        "issue": issue,
        "plan_id": plan_id,
        "sample": {"kind": "recent_publications", "counts": counts,
                   "total": sum(counts.values()), "scale_invariant": True},
        "opportunities": opportunities,
        "active_languages": active,
        "excluded_languages": excluded,
        "recent_shares": {},
        "opportunity_shares": {},
        "gaps": {},
        "gap_ratios": {},
        "gap_weights": {},
        "gap_order": [],
        "priority_language": None,
        "priority_source": None,
        "current_gap_language": None,
        "promise_languages": [],
        "promise_queue": [],
        "adjudication": {"rule": "current_max_gap_is_mandatory;carry_promises_oldest_first_then_largest_gap",
                         "current_gap_language": None, "carry_order": [], "waiting_without_draft": []},
    }
    if not active:
        return basis

    opportunity_total = sum(opportunities[language] for language in active)
    count_total = sum(counts[language] for language in active)
    language_count = len(active)

    fractions = {}
    for language in active:
        numerator, denominator, weight, fraction, gap_float = _gap_parts(
            opportunities[language], opportunity_total,
            counts[language], count_total, language_count)
        fractions[language] = fraction
        basis["recent_shares"][language] = (
            counts[language] / count_total if count_total > 0 else 1.0 / language_count)
        basis["opportunity_shares"][language] = opportunities[language] / opportunity_total
        basis["gaps"][language] = gap_float
        # Reduced rationals make the frozen basis identical when the sample
        # is scaled by a common factor (e.g. the 2:1:1 vs 20:10:10 probe).
        basis["gap_ratios"][language] = [fraction.numerator, fraction.denominator]
        basis["gap_weights"][language] = weight

    # Largest calibrated gap first; exact rational comparison, request order
    # as the stable tie-break.  This is the period's own gap claim and the
    # language that must appear in the first recommendation.
    basis["gap_order"] = sorted(
        active, key=lambda language: (-fractions[language], order_index[language]))
    current_gap_language = basis["gap_order"][0] if basis["gap_order"] else None
    basis["current_gap_language"] = current_gap_language
    basis["priority_language"] = current_gap_language
    basis["priority_source"] = "largest_current_gap" if current_gap_language else None

    carried = []
    seen_promise_languages = set()
    for promise in promises or ():
        language = promise.get("language")
        if language not in order_index or language in seen_promise_languages:
            continue
        seen_promise_languages.add(language)
        carried.append({
            "language": language,
            "plan_id": promise.get("plan_id"),
            "record_seq": promise.get("adjudication_seq", promise.get("record_seq")),
            "source": promise.get("source", "carry_over_promise"),
            "state": promise.get("state", "open"),
            "status": "ready" if language in active else "waiting_no_publishable_draft",
            "gap": float(fractions[language]) if language in fractions else None,
        })
    # Service adjudication: longest-waiting commitment first (the ledger is
    # already ordered, but sort defensively), then the largest current gap.
    carried.sort(key=lambda item: (
        item["record_seq"] if item["record_seq"] is not None else 0,
        -fractions.get(item["language"], Fraction(0)),
        order_index[item["language"]],
    ))

    ready_carried = [item for item in carried if item["status"] == "ready"]
    blocked_carried = [item for item in carried if item["status"] == "waiting_no_publishable_draft"]
    promise_languages = [item["language"] for item in ready_carried]
    basis["promise_languages"] = promise_languages
    basis["promise_queue"] = carried
    basis["adjudication"] = {
        "rule": "current_max_gap_is_mandatory;carry_promises_oldest_first_then_largest_gap",
        "current_gap_language": current_gap_language,
        "carry_order": promise_languages,
        "waiting_without_draft": [item["language"] for item in blocked_carried],
    }
    return basis


def summarize(records):
    """Stream over ``(record_seq, basis)`` pairs in O(n) time / O(langs) memory."""
    priority_counts = Counter()
    priority_sources = Counter()
    gap_totals = Counter()
    languages = set()
    record_count = 0
    latest_seq = 0
    latest_priority = None
    for record_seq, basis in records:
        record_count += 1
        latest_seq = max(latest_seq, int(record_seq or 0))
        for language in basis.get("active_languages", ()):  # type: ignore[union-attr]
            languages.add(language)
        priority = basis.get("priority_language")
        if priority:
            priority_counts[priority] += 1
            priority_sources[basis.get("priority_source", "unknown")] += 1
        for language, weight in basis.get("gap_weights", {}).items():
            gap_totals[language] += int(weight)
        latest_priority = priority
    return {"records": record_count, "latest_record_seq": latest_seq,
            "latest_priority_language": latest_priority,
            "languages": sorted(languages),
            "priority_counts": dict(sorted(priority_counts.items())),
            "priority_sources": dict(sorted(priority_sources.items())),
            "gap_weight_totals": dict(sorted(gap_totals.items()))}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS coverage_calibrations (
            record_seq INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id TEXT NOT NULL UNIQUE REFERENCES business_plans(plan_id),
            issue TEXT NOT NULL,
            known_at INTEGER NOT NULL,
            start_at INTEGER NOT NULL,
            priority_language TEXT,
            basis TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS coverage_calibrations_issue
            ON coverage_calibrations(issue, record_seq)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS coverage_promises (
            promise_id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL REFERENCES business_plans(plan_id),
            issue TEXT NOT NULL,
            language TEXT NOT NULL,
            gap_weight INTEGER NOT NULL,
            source TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'open',
            adjudication_seq INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            fulfilled_by TEXT,
            UNIQUE(plan_id, language)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS coverage_promises_state
            ON coverage_promises(state, adjudication_seq)
    """)
    # Migrate databases created before the calibration basis was stored on plans.
    columns = {row["name"] for row in db.execute("PRAGMA table_info(business_plans)")}
    if "calibration" not in columns:
        db.execute("ALTER TABLE business_plans ADD COLUMN calibration TEXT")


def save_record(db, *, plan_id, issue, known_at, start_at, basis):
    cursor = db.execute(
        "INSERT INTO coverage_calibrations(plan_id, issue, known_at, start_at, priority_language, basis)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (plan_id, issue, known_at, start_at, basis.get("priority_language"), encode(basis)),
    )
    return cursor.lastrowid


def record_commitment(db, *, plan_id, issue, basis, record_seq, at):
    """Persist this period's catch-up commitment for its largest current gap.

    Earlier commitments stay open in the same ledger and are adjudicated as a
    carry queue by later plans.
    """
    language = basis.get("current_gap_language") or basis.get("priority_language")
    if not language:
        return None
    promise_id = f"promise:{plan_id}:{language}"
    gap_weight = int(basis.get("gap_weights", {}).get(language, 0))
    db.execute("""
        INSERT OR IGNORE INTO coverage_promises(
            promise_id, plan_id, issue, language, gap_weight, source, state,
            adjudication_seq, created_at, updated_at, fulfilled_by)
        VALUES (?, ?, ?, ?, ?, 'current_gap_commitment', 'open', ?, ?, ?, NULL)
    """, (promise_id, plan_id, issue, language, gap_weight,
          int(record_seq), int(at), int(at)))
    return promise_id


def open_promises(db):
    return [dict(row) for row in db.execute("""
        SELECT promise_id, plan_id, issue, language, gap_weight, source, state,
               adjudication_seq, created_at, updated_at, fulfilled_by
        FROM coverage_promises WHERE state='open'
        ORDER BY adjudication_seq ASC, rowid ASC
    """)]


def fulfill_for_option(db, handoff_id, option, at):
    """Mark every open commitment for languages the issued layout actually covers."""
    languages = sorted({entry["language"]
                        for entry in option.get("evidence", {}).get("editions", [])
                        if isinstance(entry, dict) and entry.get("language")})
    if not languages:
        return {"fulfilled": 0, "languages": []}
    placeholders = ",".join("?" for _ in languages)
    cursor = db.execute(
        f"UPDATE coverage_promises SET state='fulfilled', fulfilled_by=?, updated_at=? "
        f"WHERE state='open' AND language IN ({placeholders})",
        [handoff_id, int(at), *languages])
    return {"fulfilled": cursor.rowcount, "languages": languages}


def reopen_handoff(db, handoff_id, at):
    """A cancelled issuance releases the coverage it had fulfilled."""
    cursor = db.execute(
        "UPDATE coverage_promises SET state='open', fulfilled_by=NULL, updated_at=? "
        "WHERE fulfilled_by=? AND state='fulfilled'",
        (int(at), handoff_id))
    return {"reopened": cursor.rowcount}


def present_record(row):
    return {"record_seq": row["record_seq"], "plan_id": row["plan_id"], "issue": row["issue"],
            "known_at": row["known_at"], "start_at": row["start_at"],
            "priority_language": row["priority_language"], "basis": json.loads(row["basis"])}


def history(db, data):
    """Read the frozen calibration records and their O(n) summary."""
    feeds.fields(data, (), ("plan_id", "issue", "limit"))
    limit = feeds.number(data.get("limit", 100), "limit", 1, 100)
    if "plan_id" in data:
        plan_id = feeds.token(data["plan_id"], "plan_id")
        row = db.execute("SELECT * FROM coverage_calibrations WHERE plan_id=?", (plan_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "calibration_unknown", "No calibration record for this plan")
        promises = [dict(item) for item in db.execute(
            "SELECT * FROM coverage_promises WHERE plan_id=? ORDER BY adjudication_seq, rowid", (plan_id,))]
        return {"record": present_record(row), "promises": promises}
    clauses, parameters = [], []
    if "issue" in data:
        clauses.append("issue=?")
        parameters.append(feeds.token(data["issue"], "issue"))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"SELECT * FROM coverage_calibrations{where} ORDER BY record_seq DESC LIMIT ?",
        (*parameters, limit),
    ).fetchall()
    records = [present_record(row) for row in rows]
    ascending = [(row["record_seq"], json.loads(row["basis"])) for row in reversed(rows)]
    promises = [dict(row) for row in db.execute("""
        SELECT promise_id, plan_id, issue, language, gap_weight, source, state,
               adjudication_seq, created_at, updated_at, fulfilled_by
        FROM coverage_promises ORDER BY adjudication_seq ASC, rowid ASC
    """)]
    return {"records": records, "summary": summarize(ascending), "promises": promises}


ACTIONS = {
    "inspect-coverage-calibration": history,
    "calibration-history": history,
}
