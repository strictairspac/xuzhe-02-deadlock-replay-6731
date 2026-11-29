import logging

from src.domain.engine import compute
from src.domain.inputs import Payload
from src.encoding import canonical
from src.repositories.runs import claim_next, finish
from src.services.settlement import settle


logger = logging.getLogger(__name__)


def execute_next() -> bool:
    claimed = claim_next()
    if claimed is None:
        return False
    run_id, claim, actor, payload = claimed
    try:
        parsed = Payload.model_validate(payload)
        analysis = compute(parsed)
        canonical(analysis)
    except Exception:
        logger.exception("Domain calculation failed for run %s", run_id)
        finish(run_id, claim, actor, error="Business calculation failed. See worker logs.")
    else:
        try:
            committed = settle(run_id, claim, actor, parsed, analysis)
        except Exception:
            logger.exception("Could not settle review for run %s", run_id)
            return True
        if not committed:
            logger.warning("Ignoring result for expired claim on %s", run_id)
    return True
