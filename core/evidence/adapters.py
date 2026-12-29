"""Network/client boundaries. Fixture implementations use these same contracts."""
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import json

from core.providers.openai_compatible import LLMError


class ModelCallError(RuntimeError):
    """Sanitized provider failure safe to record with a research run."""


class JSONModel(Protocol):
    model: str
    def complete(self, system: str, payload: dict) -> dict: ...

@dataclass(frozen=True)
class Retrieval:
    records: list[dict]
    queries: list[dict]
    truncated: bool
    total_count: int | None
    errors: tuple[str, ...] = ()

class Registry(Protocol):
    def search(self, condition: str, max_records: int, *, priority_terms: str | None = None) -> Retrieval: ...

def request_json(url: str, *, headers=None, body=None, timeout=20):
    req = Request(url, data=body, headers=headers or {})
    with urlopen(req, timeout=timeout) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object")
    return result

class ClinicalTrialsRegistry:
    """Bounded broad and optional priority searches; no field projection or negative filter."""
    endpoint = "https://clinicaltrials.gov/api/v2/studies"

    def __init__(self, timeout=15, transport=request_json, page_size=100):
        self.timeout, self.transport = timeout, transport
        self.page_size = min(1000, max(1, page_size))

    def search(self, condition: str, max_records: int, *, priority_terms: str | None = None) -> Retrieval:
        if not priority_terms or max_records < 3:
            return self._search_source(condition,max_records)
        # Reserve part of the budget for positive terminology, never a negative
        # search operator. Still run the broad condition search. The priority
        # query is not a verified exclusion and cannot establish a match.
        priority = self._search_source(condition,max(1,max_records//3),priority_terms)
        broad = self._search_source(condition,max_records-len(priority.records))
        from .models import get_nct
        unique = {get_nct(r):r for r in priority.records}
        for record in broad.records:
            unique.setdefault(get_nct(record),record)
        return Retrieval(list(unique.values()),priority.queries+broad.queries,
                         broad.truncated or priority.truncated,
                         broad.total_count,tuple(dict.fromkeys(priority.errors+broad.errors)))

    def _search_source(self, condition: str, max_records: int, term: str | None = None) -> Retrieval:
        from .models import NCT, get_nct
        records, queries, seen, errors = [], [], set(), []
        token, total, truncated = None, None, False
        # Bounded even if an upstream registry produces duplicate/empty pages.
        max_pages = max(2, (max_records + self.page_size - 1)//self.page_size + 2)
        for _ in range(max_pages):
            params = {"query.cond": condition, "format": "json", "countTotal": "true",
                      "pageSize": min(self.page_size, max_records-len(records))}
            if term:
                params["query.term"] = term
            if token:
                params["pageToken"] = token
            queries.append(dict(params))
            try:
                page = self.transport(self.endpoint+"?"+urlencode(params),timeout=self.timeout)
            except Exception as exc:
                errors.append(f"Registry request failed ({type(exc).__name__}); coverage incomplete.")
                truncated = True
                break
            if isinstance(page.get("totalCount"),int):
                total = page["totalCount"]
            studies = page.get("studies")
            if not isinstance(studies, list):
                errors.append("Registry response did not contain a study list.")
                truncated = True
                break
            for record in studies:
                if not isinstance(record, dict):
                    errors.append("Invalid study record omitted.")
                    truncated=True
                    continue
                nct = get_nct(record)
                if not isinstance(nct,str) or not NCT.fullmatch(nct):
                    errors.append("Study without valid NCT identifier omitted.")
                    truncated=True
                    continue
                if nct not in seen:
                    seen.add(nct)
                    if len(records) >= max_records:
                        truncated=True
                        break
                    records.append(record)
            nxt = page.get("nextPageToken")
            if not nxt:
                truncated = truncated or (total is not None and total > len(records))
                break
            if len(records)>=max_records or nxt==token:
                truncated=True
                break
            token=nxt
        else:
            truncated=True
        return Retrieval(records,queries,truncated,total,tuple(dict.fromkeys(errors)))

class ProviderJSONModel:
    """Adapt the repository's existing LLM provider to the JSON model port."""
    def __init__(self, provider, model: str, max_tokens: int):
        self.provider, self.model, self.max_tokens = provider, model, max_tokens

    def complete(self, system: str, payload: dict) -> dict:
        try:
            content = self.provider.complete_json(
                [{"role": "system", "content": system},
                 {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}],
                model=self.model, max_tokens=self.max_tokens,
            )
        except LLMError as exc:
            raise ModelCallError(str(exc)) from None
        except Exception as exc:
            raise ModelCallError(
                f"Provider call failed ({type(exc).__name__}).") from None
        if not isinstance(content, dict):
            raise ValueError("Model output is not a JSON object")
        return content
