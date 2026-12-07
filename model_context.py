"""Bound model-only summaries; complete evidence and provenance remain in storage."""
import copy
import json
from report_policy import excerpt


def compact_provenance(value):
    if isinstance(value, dict):
        return {key: compact_provenance(item[:2] if key == 'evidence' and isinstance(item, list) else item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [compact_provenance(item) for item in value]
    return value


def fit_context(value, input_bytes, instructions_bytes=0):
    """Reduce duplicate proofs, then source excerpts, before model admission.

    Never changes source IDs, roles, confidence, dates, candidate IDs or limits.
    If the remaining metadata cannot fit, fail before inference rather than
    silently raising the authorized input limit.
    """
    result = compact_provenance(copy.deepcopy(value))
    original_sources = result.get('sources', [])
    result['model_context_limitations'] = (
        'At most two supporting proofs per identity claim/property in this model summary. '
        'Source excerpts may be shortened to fit the authorized byte limit. '
        'Complete source captures and all proofs remain in immutable evidence artifacts; '
        'omitted text is not evidence of absence.')
    for limit in (1600, 800, 400, 200):
        result['sources'] = [{**row, 'text': excerpt(row.get('text', ''), limit)} for row in original_sources]
        if len(json.dumps(result, ensure_ascii=False).encode()) + instructions_bytes <= input_bytes:
            return result
    raise ValueError('Model metadata exceeds authorized input_bytes even with bounded excerpts.')
