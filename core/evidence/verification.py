"""Source-grounded verification with fail-closed validation and deterministic classification."""
import re
from .models import Evidence, Finding, TrialAssessment, get_nct, get_title, SearchPlan

MODULES = (
    "identificationModule", "conditionsModule", "designModule", "armsInterventionsModule",
    "eligibilityModule", "statusModule", "descriptionModule", "outcomesModule",
    "contactsLocationsModule", "sponsorCollaboratorsModule",
)


def _leaves(value, path):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, f"{path}.{k}" if path else k)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _leaves(v, f"{path}[{i}]")
    elif value is not None and isinstance(value, (str, int, float, bool)):
        if isinstance(value, bool):
            value = str(value).lower()
        yield path, str(value)


def source_index(record: dict, char_budget: int = 16000) -> tuple[dict[str, str], bool]:
    """Compact field-path evidence; full original record remains in research memory."""
    fields, used, truncated = {}, 0, False
    protocol = record.get("protocolSection", {})
    sources = [(f"protocolSection.{m}", protocol.get(m, {})) for m in MODULES]
    # Outcomes posted in resultsSection are distinct from planned outcome measures.
    if "resultsSection" in record:
        sources.append(("resultsSection", record["resultsSection"]))
    for base, data in sources:
        for path, quote in _leaves(data, base):
            if not quote or (base.endswith("contactsLocationsModule") and
                             not any(k in path for k in (".city", ".state", ".country", ".status", ".facility"))):
                continue
            cost = len(path)+len(quote)+8
            if used+cost > char_budget:
                truncated = True
                continue
            fields[path] = quote
            used += cost
    return fields, truncated


def unknown_findings(plan, reason):
    return tuple(Finding(c.id, "unknown", reason, ()) for c in plan.constraints)


def _arm_context(record, label):
    module = record.get("protocolSection", {}).get(
        "armsInterventionsModule", {})
    arms = module.get("armGroups", []) or []
    interventions = module.get("interventions", []) or []
    matches = [(i, a) for i, a in enumerate(arms) if a.get("label") == label]
    if len(matches) != 1:
        return None
    i, a = matches[0]
    prefix = f"protocolSection.armsInterventionsModule.armGroups[{i}]"
    listed = a.get("interventionNames", []) or []
    linked = [j for j, v in enumerate(interventions) if label in (
        v.get("armGroupLabels") or [])]
    # Require explicit arm assignment, not a bag of unassociated interventions.
    if not listed and not linked:
        return None
    return prefix, [f"protocolSection.armsInterventionsModule.interventions[{j}]" for j in linked]


def _arm_evidence_ok(record, label, evidence):
    ctx = _arm_context(record, label)
    if not ctx:
        return False
    p, linked = ctx
    arm_label = any(e.path == p+".label" and e.quote ==
                    label for e in evidence)
    # Check evidence is from this arm's regimen or an explicitly linked intervention,
    # not a comparator/eligibility/background mention.
    regimen = any(e.path.startswith(p+".interventionNames[") or
                  any(e.path.startswith(q+".") and e.path.rsplit(".", 1)[-1] in ("name", "type", "description")
                      for q in linked) for e in evidence)
    return arm_label and regimen


# This is a precision guard, not a medication classifier or medical adjudication.
_NO_CHEMO = re.compile(
    r"\b(?:chemotherapy[- ]free|(?:no|without)\s+(?:conventional\s+|cytotoxic\s+)?chemotherapy)\b", re.I)


def _explicit_chemo_exclusion(record, label, evidence):
    if not _arm_evidence_ok(record, label, evidence):
        return False
    prefix, linked = _arm_context(record, label)
    descriptions = {prefix+".description": next(
        a.get("description", "") for a in record["protocolSection"]["armsInterventionsModule"]["armGroups"] if a.get("label") == label)}
    module = record["protocolSection"]["armsInterventionsModule"]
    for q in linked:
        j = int(q.rsplit("[", 1)[1][:-1])
        descriptions[q +
                     ".description"] = module["interventions"][j].get("description", "")
    prior = re.compile(
        r"\b(?:prior|previous|history|before|eligibility|enrollment|baseline)\b", re.I)
    explicit = any(_NO_CHEMO.search(e.quote) and e.path in descriptions
                   and any(_NO_CHEMO.search(sentence) and not prior.search(sentence)
                           for sentence in re.split(r"[.;\n]", descriptions[e.path]) if e.quote in sentence)
                   for e in evidence)
    if not explicit:
        return False
    # Explicitly identified antibody-drug conjugates are not classified as
    # chemotherapy-free by this conservative evidence rule.
    adc = re.compile(r"\b(?:ADC|antibody[- ]drug conjugate)\b", re.I)
    if any(adc.search(e.quote) for e in evidence):
        return False
    module = record["protocolSection"]["armsInterventionsModule"]
    arm = next(a for a in module["armGroups"] if a.get("label") == label)
    # The verifier must account for every listed intervention, not a cherry-picked drug.
    listed = arm.get("interventionNames") or []
    for i, name in enumerate(listed):
        if not any(e.path == f"{prefix}.interventionNames[{i}]" and e.quote == name for e in evidence):
            return False
    for q in linked:
        if not any(e.path == q+".name" for e in evidence):
            return False
    return True


def assess_literal_condition(record: dict, plan: SearchPlan) -> TrialAssessment:
    """Verify a literal condition lookup directly against registry fields."""
    protocol = record.get("protocolSection") or {}
    conditions = (protocol.get("conditionsModule")
                  or {}).get("conditions") or []
    if not isinstance(conditions, list):
        conditions = []
    normalized = " ".join(plan.condition.casefold().split())
    matching = tuple(
        Evidence(f"protocolSection.conditionsModule.conditions[{i}]", name)
        for i, name in enumerate(conditions)
        if isinstance(name, str) and " ".join(name.casefold().split()) == normalized
    )
    if matching:
        condition = Finding(
            "C1", "supported", "The exact condition name is explicitly listed.", matching)
    else:
        context = tuple(
            Evidence(f"protocolSection.conditionsModule.conditions[{i}]", name)
            for i, name in enumerate(conditions[:12]) if isinstance(name, str)
        )
        condition = Finding(
            "C1", "unknown", "No exact condition-name match; possible synonyms require review.", context)

    kind = (protocol.get("designModule") or {}).get("studyType")
    path = "protocolSection.designModule.studyType"
    if kind == "INTERVENTIONAL":
        design = Finding(
            "C2", "supported", "The registry classifies this as an interventional study.", (Evidence(path, kind),))
    elif kind in ("OBSERVATIONAL", "EXPANDED_ACCESS"):
        design = Finding(
            "C2", "contradicted", "Not an interventional clinical trial.", (Evidence(path, kind),))
    else:
        design = Finding(
            "C2", "unknown", "Study type could not be established.", ())

    findings = (condition, design)
    states = {finding.status for finding in findings}
    classification = ("excluded_by_record" if "contradicted" in states else
                      "record_supported" if states == {"supported"} else "needs_review")
    return TrialAssessment(get_nct(record), get_title(record), classification, findings)


def deterministic_finding(record, criterion):
    """Only apply narrow, explicit registry predicates; do not infer absent data."""
    if criterion.predicate != "therapeutic_study":
        return None
    d = record.get("protocolSection", {}).get("designModule", {})
    kind = d.get("studyType")
    purpose = (d.get("designInfo") or {}).get("primaryPurpose")
    type_path = "protocolSection.designModule.studyType"
    purpose_path = "protocolSection.designModule.designInfo.primaryPurpose"
    if kind in ("OBSERVATIONAL", "EXPANDED_ACCESS"):
        return Finding(criterion.id, "contradicted", "The registry does not classify this as an interventional therapeutic study.", (Evidence(type_path, kind),))
    if kind == "INTERVENTIONAL" and purpose == "TREATMENT":
        return Finding(criterion.id, "supported", "Registry design identifies an interventional treatment study.", (Evidence(type_path, kind), Evidence(purpose_path, purpose)))
    if kind == "INTERVENTIONAL" and purpose in ("SUPPORTIVE_CARE", "PREVENTION", "SCREENING", "DIAGNOSTIC", "BASIC_SCIENCE", "HEALTH_SERVICES_RESEARCH", "DEVICE_FEASIBILITY"):
        return Finding(criterion.id, "contradicted", "Registry primary purpose is not treatment.", (Evidence(type_path, kind), Evidence(purpose_path, purpose)))
    return None


def fast_exclusion(record, plan):
    known = {c.id: deterministic_finding(record, c) for c in plan.constraints}
    if not any(f and f.status == "contradicted" for f in known.values()):
        return None
    findings = tuple(known[c.id] or Finding(
        c.id, "unknown", "Not evaluated after deterministic study exclusion.", ()) for c in plan.constraints)
    return TrialAssessment(get_nct(record), get_title(record), "excluded_by_record", findings, ("Other criteria were not assessed after explicit exclusion.",))


def validate_trial(record, plan: SearchPlan, index, truncated, raw) -> TrialAssessment:
    nct, title = get_nct(record), get_title(record)
    notes = []
    raw_findings = raw.get("findings", []) if isinstance(raw, dict) else []
    if not isinstance(raw_findings, list):
        raw_findings = []
    by_id = {}
    for f in raw_findings:
        if isinstance(f, dict) and isinstance(f.get("constraint_id"), str):
            by_id.setdefault(f["constraint_id"], []).append(f)
    findings = []
    for criterion in plan.constraints:
        deterministic = deterministic_finding(record, criterion)
        if deterministic is not None:
            findings.append(deterministic)
            continue
        choices = by_id.get(criterion.id, [])
        if len(choices) != 1:
            findings.append(Finding(criterion.id, "unknown",
                            "Missing or duplicate verification result.", ()))
            continue
        f = choices[0]
        state = f.get("status")
        if state not in ("supported", "contradicted", "unknown"):
            state = "unknown"
        reason = f.get("reason")
        reason = reason[:500].strip() if isinstance(
            reason, str) and reason.strip() else "No explanation supplied."
        quote_list = f.get("evidence", [])
        evidence = []
        invalid = not isinstance(quote_list, list) or len(quote_list) > 12
        if not invalid:
            for e in quote_list:
                if (not isinstance(e, dict) or not isinstance(e.get("path"), str)
                    or not isinstance(e.get("quote"), str) or not e["quote"].strip()
                    or len(e["quote"]) > 2000 or e["path"] not in index
                        or e["quote"] not in index[e["path"]]):
                    invalid = True
                    break
                evidence.append(Evidence(e["path"], e["quote"]))
        arm = f.get("arm")
        arm = arm if isinstance(arm, str) and len(arm) <= 250 else None
        if invalid or (state != "unknown" and not evidence):
            state, reason, evidence = "unknown", "Source citation was missing or failed exact quotation validation.", []
        elif state == "supported" and truncated:
            state, reason = "unknown", "Source excerpts were truncated; complete support was not established."
        elif criterion.scope == "arm" and state == "supported":
            if not arm or not _arm_evidence_ok(record, arm, evidence):
                state, reason = "unknown", "An explicit, source-linked treatment arm and regimen were not established."
            elif criterion.predicate == "chemotherapy_free_arm" and not _explicit_chemo_exclusion(record, arm, evidence):
                state, reason = "unknown", "Explicit chemotherapy-exclusion wording and complete linked regimen evidence were not established."
        elif criterion.scope == "arm" and state == "contradicted":
            # Contradiction of a single arm does not establish absence of any qualifying arm.
            arms = record.get("protocolSection", {}).get(
                "armsInterventionsModule", {}).get("armGroups", []) or []
            labels = [a.get("label") for a in arms if isinstance(a, dict)]
            if not labels or any(not label or not _arm_evidence_ok(record, label, evidence) for label in labels):
                state, reason = "unknown", "Not all trial arms were evidenced as contradictory."
        findings.append(Finding(criterion.id, state,
                        reason, tuple(evidence), arm))
    supported_arms = {f.arm for c, f in zip(
        plan.constraints, findings) if c.scope == "arm" and f.status == "supported"}
    if len(supported_arms) > 1:
        notes.append(
            "Arm-scoped constraints point to different treatment arms; no single qualifying arm verified.")
        findings = [Finding(f.constraint_id, "unknown", "Constraints were supported in different arms.", f.evidence, f.arm)
                    if c.scope == "arm" and f.status == "supported" else f for c, f in zip(plan.constraints, findings)]
    if truncated:
        notes.append(
            "Evidence excerpts truncated by token/character budget; inspect full stored record.")
    states = [f.status for f in findings]
    classification = ("excluded_by_record" if "contradicted" in states else
                      "record_supported" if states and all(s == "supported" for s in states) else "needs_review")
    return TrialAssessment(nct, title, classification, tuple(findings), tuple(notes))
