"""Deterministic report: no extra model call, no unverified conclusions."""
from .models import NCT

def _text(value):
    # Treat registry/model strings as plain text within Markdown.
    return str(value).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;").replace("\n"," ").replace("\r"," ").replace("|","\\|").replace("[","\\[").replace("]","\\]")

def render_report(run: dict) -> str:
    lines=["# Clinical-trial evidence report",
           f"Research question: {_text(run['question'])}",
           f"Run ID: {run.get('run_id','unknown')} · Status: {run['status']} · Completed: {run.get('completed_at','unknown')}"]
    if run.get("clarification"):
        return "\n\n".join(lines+["## Clarification required",_text(run["clarification"])])
    if run.get("error"):
        return "\n\n".join(lines+["## Research could not be completed",_text(run["error"])])
    plan=run.get("plan",{})
    counts=run.get("counts",{})
    retrieval=run.get("retrieval",{})
    lines.extend(["## Findings",
        f"{counts.get('record_supported',0)} record-supported candidates; {counts.get('needs_review',0)} need review; "
        f"{counts.get('excluded_by_record',0)} excluded by source evidence."])
    if not counts.get("record_supported"):
        lines.append("No record-supported matches established in this retrieved sample. This is NOT proof that no such trials exist.")
    lines+=["## Scope and coverage",
            f"Broad condition search: {_text(plan.get('condition',''))}. "
            f"Retrieved {retrieval.get('candidate_count',0)} unique records; registry-reported broad-search total: "
            f"{retrieval.get('total_count') if retrieval.get('total_count') is not None else 'unknown'}. "
            f"Coverage limited: {'yes' if retrieval.get('truncated') else 'no'}.",
            f"Retrieved at: {retrieval.get('retrieved_at','unknown')}."]
    if retrieval.get("priority_terms"):
        lines.append("Priority retrieval also used positive wording: "+_text(retrieval["priority_terms"])+
                     ". This is a search aid, not proof of chemotherapy exclusion.")
    for turn in run.get("clarification_history", []):
        lines.append("Clarification: "+_text(turn["question"])+" — Answer: "+_text(turn["answer"]))
    for a in plan.get("assumptions",[]):
        lines.append("Assumption: "+_text(a))
    constraints={c["id"]:c for c in plan.get("constraints",[])}
    for c in constraints.values():
        lines.append(f"- {c['id']} ({c['scope']}): {_text(c['text'])}")
    for error in retrieval.get("errors",[])+run.get("verification_errors",[]):
        lines.append("Limitation: "+_text(error))
    labels={"record_supported":"Record-supported candidates","needs_review":"Needs human review","excluded_by_record":"Excluded by record evidence"}
    for kind,label in labels.items():
        lines.append("## "+label)
        matches=[a for a in run.get("assessments",[]) if a["classification"]==kind]
        if not matches:
            lines.append("None.")
        for a in matches:
            nct=a["nct_id"]
            link=f"[{nct}](https://clinicaltrials.gov/study/{nct})" if NCT.fullmatch(nct) else _text(nct)
            lines.append(f"### {link} — {_text(a['title'])}")
            for f in a["findings"]:
                c=constraints.get(f["constraint_id"],{})
                lines.append(f"- **{f['constraint_id']} {f['status']}** — {_text(c.get('text',''))}: {_text(f['reason'])}"
                             + (f" (arm: {_text(f['arm'])})" if f.get("arm") else ""))
                for e in f["evidence"]:
                    lines.append(f"  - Source `{_text(e['path'])}`: “{_text(e['quote'])}”")
            for note in a["limitations"]:
                lines.append("  - Limitation: "+_text(note))
    lines.append("## Interpretation limits\nThis is automated analysis of public registry records, not independent clinical validation, "
                 "a treatment recommendation, or proof of eligibility or efficacy. Registry data can change; "
                 "review the original record and consult appropriate clinical/research professionals.")
    return "\n\n".join(lines)
