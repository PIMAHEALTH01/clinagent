from dataclasses import dataclass, asdict
from typing import Literal
from datetime import datetime, timezone
import re

Status = Literal["supported", "contradicted", "unknown"]
NCT = re.compile(r"NCT\d{8}\Z")

def now() -> str:
    return datetime.now(timezone.utc).isoformat()

@dataclass(frozen=True)
class Constraint:
    id: str
    text: str
    scope: str  # study or arm
    predicate: str | None = None

@dataclass(frozen=True)
class SearchPlan:
    condition: str
    constraints: tuple[Constraint, ...]
    assumptions: tuple[str, ...]
    clarification: str | None = None

def parse_plan(data: dict) -> SearchPlan:
    if not isinstance(data, dict):
        raise ValueError("Plan must be an object")
    clarification = data.get("clarification")
    if clarification is not None and (not isinstance(clarification, str) or not clarification.strip() or len(clarification) > 500):
        raise ValueError("Invalid clarification")
    condition = data.get("condition", "")
    if not isinstance(condition, str) or len(condition) > 150:
        raise ValueError("Invalid condition")
    if not clarification and (not condition.strip() or re.search(r"\b(?:NOT|AND|OR)\b|(?i:AREA)\[|[<>]", condition)):
        raise ValueError("Provide a plain disease/condition phrase")
    raw = data.get("constraints", [])
    if not isinstance(raw, list) or len(raw) > 8 or (not clarification and not raw):
        raise ValueError("Invalid constraints")
    constraints = []
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError("Invalid constraint")
        txt, scope = item.get("text"), item.get("scope")
        if not isinstance(txt, str) or not txt.strip() or len(txt) > 400:
            raise ValueError(
                f"Constraint C{i} text must be a non-empty string of at most 400 characters.")
        if scope not in ("study", "arm"):
            raise ValueError(
                f"Constraint C{i} scope must be exactly 'study' or 'arm'.")
        predicate = item.get("predicate")
        if predicate not in (None, "therapeutic_study", "chemotherapy_free_arm") or (predicate == "therapeutic_study" and scope != "study") or (predicate == "chemotherapy_free_arm" and scope != "arm"):
            raise ValueError(
                f"Constraint C{i} has an invalid predicate/scope combination.")
        constraints.append(Constraint(f"C{i}", txt.strip(), scope, predicate))
    assumptions = data.get("assumptions", [])
    if not isinstance(assumptions, list) or len(assumptions) > 5 or any(not isinstance(a,str) or len(a)>350 for a in assumptions):
        raise ValueError("Invalid assumptions")
    return SearchPlan(condition.strip(), tuple(constraints), tuple(assumptions), clarification)

@dataclass(frozen=True)
class Evidence:
    path: str
    quote: str

@dataclass(frozen=True)
class Finding:
    constraint_id: str
    status: Status
    reason: str
    evidence: tuple[Evidence, ...]
    arm: str | None = None

@dataclass(frozen=True)
class TrialAssessment:
    nct_id: str
    title: str
    classification: str
    findings: tuple[Finding, ...]
    limitations: tuple[str, ...] = ()

def get_nct(record: dict) -> str:
    protocol = record.get("protocolSection") or {}
    ident = protocol.get("identificationModule") or {} if isinstance(protocol,dict) else {}
    nct = ident.get("nctId", "") if isinstance(ident,dict) else ""
    return nct if isinstance(nct,str) else ""

def get_title(record: dict) -> str:
    protocol = record.get("protocolSection") or {}
    ident = protocol.get("identificationModule") or {} if isinstance(protocol,dict) else {}
    title = ident.get("briefTitle") if isinstance(ident,dict) else None
    return title if isinstance(title,str) else "Untitled"

def to_dict(value):
    return asdict(value)
