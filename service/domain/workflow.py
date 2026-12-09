"""Wire publication, operator review and online evidence retrieval."""
from . import decisions, journal, postings, reefer, semantics, withdrawals


def configure(db):
    journal.setup(db)
    postings.setup(db)
    withdrawals.setup(db)
    decisions.setup(db)
    reefer.setup(db)


def publish(db, data):
    return journal.activate(db, data, postings.materialize)


def restore(db, data):
    return journal.activate(db, data, postings.materialize, restore=True)


ACTIONS = {
    'stage-cargo-circular': journal.stage,
    'publish-cargo-circular': publish,
    'restore-cargo-circular': restore,
    'interpret-cargo-quantity': decisions.live_search,
    'capture-declaration-query': decisions.capture,
    'check-reefer-payload': reefer.inspect,
    'check-reefer-loading': reefer.inspect,
    'reefer-loading-check': reefer.inspect,
    'reefer-payload-check': reefer.inspect,
    'submit-weighbridge-batch': reefer.ingest_weighings,
    'record-weighbridge': reefer.ingest_weighings,
    'ingest-weighbridge-records': reefer.ingest_weighings,
    'submit-weighbridge-records': reefer.ingest_weighings,
    'weighbridge-batch': reefer.ingest_weighings,
    'adjudicate-reefer-hold': reefer.adjudicate_hold,
    'adjudicate-reefer-payload': reefer.adjudicate_hold,
    'resolve-reefer-hold': reefer.adjudicate_hold,
    'review-reefer-hold': reefer.adjudicate_hold,
    'adjudicate-reefer-ticket': reefer.adjudicate_hold,
    'issue-reefer-conclusion': reefer.issue_conclusion,
    'create-reefer-conclusion': reefer.issue_conclusion,
    'issue-reefer-loading': reefer.issue_conclusion,
    'create-reefer-loading-conclusion': reefer.issue_conclusion,
    'sign-reefer-conclusion': reefer.issue_conclusion,
    'publish-reefer-conclusion': reefer.issue_conclusion,
    'read-reefer-conclusion': reefer.read_conclusion,
    'get-reefer-conclusion': reefer.read_conclusion,
    'get-reefer-loading-conclusion': reefer.read_conclusion,
    'reefer-conclusion': reefer.read_conclusion,
    'read-reefer-loading': reefer.read_conclusion,
    'review-reefer-conclusion': reefer.review_conclusion,
    'review-reefer-loading': reefer.review_conclusion,
    'list-reefer-conclusions': reefer.list_conclusions,
    'show-source-rejections': journal.rejection_report,
    'publication-history': journal.history,
    'browse-publication': postings.records,
    'compare-publications': postings.difference,
    'list-search-keys': postings.key_inventory,
    'flag-evidence': withdrawals.flag,
    'clear-evidence': withdrawals.clear,
    'list-withdrawals': withdrawals.changes,
    'replay-observation': decisions.replay,
    'review-observation': decisions.review,
    'observation-timeline': decisions.timeline,
    'observation-review-queue': decisions.review_queue,
    'preview-withdrawal-impact': withdrawals.impact,
    'explain-retrieval': postings.explain_retrieval,
}

REPLAY_ACTIONS = set()
