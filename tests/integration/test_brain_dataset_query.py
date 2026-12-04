"""build_dataset's SQL against the real schema: decisions joined to ai_runs, complete + shown labels, current prompt."""
import uuid
from datetime import datetime, timezone

from app.brain.prompt import PROMPT_VERSION


def test_the_query_reads_labelled_decisions(stack, make_user):
    from app.brain.training.build_dataset import load_db
    from app.config import get_settings
    from app.db import session_scope
    from app.models import AiRun, Decision, Item

    user_id = make_user("desk1", "assignment_desk")
    now = datetime.now(timezone.utc)
    with session_scope() as db:
        org = get_settings().org_id
        item = Item(org_id=org, source="whatsapp", headline="h", body="b", intake_state="ready",
                    review_state="approved", received_at=now, last_message_at=now)
        db.add(item)
        db.flush()
        runs = []
        for pv in (PROMPT_VERSION, "desk-p0-old"):
            run = AiRun(id=uuid.uuid4(), org_id=org, item_id=item.id, prompt_version=pv,
                        prompt_messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "u"}])
            db.add(run)
            runs.append(run)
        db.flush()
        for run, shown, complete in ((runs[0], True, True), (runs[0], False, True), (runs[0], True, False),
                                     (runs[1], True, True)):
            db.add(Decision(org_id=org, item_id=item.id, action="approve", user_id=user_id, snapshot={},
                            ai_run_id=run.id, tags_shown=shown, tags_complete=complete, final_tags={"beat": "Civic"}))
    rows = load_db(stack.database_url, str(get_settings().org_id), 90)
    assert len(rows) == 1 and rows[0]["prompt_version"] == PROMPT_VERSION and rows[0]["final_tags"] == {"beat": "Civic"}
