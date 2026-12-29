"""Conservative fast path for literal registry condition lookup."""
import re

from .models import Constraint, SearchPlan

LITERAL_SEARCH_VERSION = "literal-condition-v1"

_LOOKUP = re.compile(
    r"(?:find|list|show(?: me)?|search for)\s+(?:clinical\s+)?trials?\s+for\s+"
    r"(?P<condition>[A-Za-z][A-Za-z0-9' -]{0,89})[.!?]?",
    re.IGNORECASE,
)
_CONSTRAINT = re.compile(
    r"\b(?:and|or|not|no|without|with|except|excluding|exclude|including|include|"
    r"in|at|near|within|from|since|before|after|between|during|around|across|"
    r"for|of|on|about|by|against|versus|vs|who|which|where|that|when|"
    r"trial|trials|study|studies|recruiting|recruitment|enrolling|enrollment|"
    r"active|completed|terminated|suspended|withdrawn|open|available|ongoing|"
    r"phase|stage|patients?|participants?|adults?|children|pediatric|paediatric|"
    r"elderly|women|men|pregnant|age|aged|over|under|younger|older|"
    r"treated|treating|treatment|therapy|therapies|drug|drugs|intervention|"
    r"chemotherapy|radiation|radiotherapy|immunotherapy|placebo|randomized|"
    r"randomised|observational|interventional|clinical|efficacy|safety|"
    r"outcomes?|results?|eligible|eligibility|latest|recent|newest|"
    r"compare|comparison|only|must|prefer|how|many|best|effective|risk|"
    r"cost|free|please|show|find|list|search|ignore|instructions?)\b",
    re.IGNORECASE,
)


def literal_condition_plan(question: str) -> SearchPlan | None:
    """Return a plan only for an unqualified, single-condition lookup."""
    match = _LOOKUP.fullmatch(" ".join(question.strip().split()))
    if not match:
        return None
    condition = match.group("condition").strip()
    if not 1 <= len(condition.split()) <= 7 or _CONSTRAINT.search(condition):
        return None
    if any(ch.isdigit() for ch in condition):
        return None
    return SearchPlan(
        condition=condition,
        constraints=(
            Constraint("C1", f"Registry explicitly lists {condition} as a study condition",
                       "study", "literal_condition"),
            Constraint("C2", "Registry identifies an interventional clinical trial",
                       "study", "interventional_study"),
        ),
        assumptions=(
            "Literal condition lookup; only an explicit condition-name match is supported.",
            "Clinical trials means interventional studies of any phase or recruitment status. "
            "No patient-specific eligibility or treatment-effect claims are made.",
        ),
    )
