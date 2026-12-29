# Clinagent: auditable clinical-trial research

The default chat uses POST /research/chat for the evidence pipeline:
intent → at most two clarification probes → full ClinicalTrials.gov records →
constraint verification → immediate trial preview and persisted report and audit. Use **final result** or
**show audit** in chat to retrieve the saved answer without another LLM or registry call.

See [Evidence pipeline: audit, architecture, configuration, API and testing](docs/evidence-pipeline.md).
The evidence app uses the existing OpenRouter/OpenAI configuration and a local
SQLite research store; Redis/Celery are not needed for evidence execution.
Simple searches such as **Find clinical trials for acanthamoeba keratitis.** use a deterministic
condition lookup and verify registry condition and study-type fields directly; no LLM key or tokens are required.
Complex questions still use the structured planner and verifier. OpenRouter free-router HTTP 429 responses
retry at most once for a short delay and support optional explicit fallback model settings.
Fallback models may incur charges and are disabled by default.
With the server running, verify the live registry workflow with `python scripts/smoke_condition_lookup.py`.
Run python clinagent_mcp.py as before. The original POST /ask route and its
legacy documentation below remain unchanged. Do not enter patient-identifiable data.

---

An AI-powered search application that retrieves clinical trials from **ClinicalTrials.gov**, summarizes results using **LLMs**, and delivers fast, paginated insights through a **ChatGPT-like UI**.

Built for **low latency**, **scalability**, and **clean separation of concerns** using chunked summarization, background jobs, and Redis caching.

---

## ✨ Features

- 🔍 Natural-language clinical trial search
- 🧠 LLM-powered summarization (chunk + aggregate)
- 📄 Paginated, scrollable results
- ⚡ Fast initial response with background processing
- 🗂 Structured & normalized trial data
- 🧾 Markdown-ready output (ChatGPT / Perplexity style)
- 🔁 Context-aware follow-up questions
- 🧰 MCP-compatible tool orchestration

---

## 🏗️ Architecture Overview

```text
User Query
   ↓
/ask (legacy API)
   ↓
Query Normalizer (LLM)
   ↓
ClinicalTrials.gov API
   ↓
Chunking (5 studies per chunk)
   ↓
Chunk Summarizer (LLM, parallel)
   ↓
Redis Cache
   ↓
Frontend Pagination
   ↓
Aggregate Summarizer (background)
   ↓
Final Unified Summary
```

### Key Design Principles

- **Map–Reduce summarization**
- **Async background processing**
- **Stateless API + Redis state**
- **Frontend-driven pagination**
- **Model-agnostic orchestration**

---

## 🧩 Core Components

### Backend

- **Flask** – API server
- **Redis** – caching & job state
- **ClinicalTrials.gov v2 API** – data source
- **LLM provider** – OpenRouter by default; OpenAI can be selected in configuration

### LLM Roles

| Role                 | Model Type   |
| -------------------- | ------------ |
| Query refiner        | Fast / small |
| Chunk summarizer     | Fast / mid   |
| Aggregate summarizer | High-quality |

---

## 📦 Project Structure

```text
.
├── app.py                  # Flask entrypoint
├── routes/
│   ├── ask.py              # Search + job creation
│   ├── job_status.py       # Progress polling
│   ├── chunk.py            # Chunk pagination
│   └── final_summary.py    # Aggregate summary
├── services/
│   ├── trials_client.py    # ClinicalTrials API wrapper
│   ├── normalizer.py       # Field normalization
│   ├── chunker.py          # Chunk logic
│   ├── summarizer.py       # LLM prompts
│   └── background.py       # Async workers
├── cache/
│   └── redis.py
├── prompts/
│   ├── chunk_prompt.txt
│   └── aggregate_prompt.txt
├── frontend/               # UI (optional)
└── README.md
```

---

## ⚙️ Setup & Installation

### 1️⃣ Prerequisites

- Python **3.10+**
- Redis **6+**
- OpenRouter API key (or OpenAI API key when using the OpenAI provider)

---

### 2️⃣ Install Dependencies

```bash
pip install -r requirements.txt
```

---

### 3️⃣ Environment Variables

Copy `.env.example` to `.env` and add your OpenRouter key:

```env
LLM_PROVIDER=openrouter
OPENROUTER_API_KEY=your-openrouter-key
OPENROUTER_MODEL=openrouter/free
REDIS_URL=redis://localhost:6379/0
FLASK_ENV=development
```

The query parser, inline summarizer, and Celery workers all use this provider
configuration. To switch to OpenAI, set `LLM_PROVIDER=openai` and configure
`OPENAI_API_KEY`; `OPENAI_MODEL` defaults to `gpt-4.1-mini`. Optional
`FINAL_SUMMARIZER_MODEL` and `CHUNK_SUMMARIZER_MODEL` values override the model
per stage. Under OpenRouter, unqualified legacy model names are treated as
OpenAI model IDs; use `provider/model` to select a different OpenRouter provider.
`openrouter/free` lets OpenRouter choose an available free model for each
request. Stage-specific model overrides take precedence, so set them to
`openrouter/free` too (or remove them) to use the free router throughout. The
selected model must support tool/function calling for query parsing.
Do not commit `.env` or send patient-identifiable information to an LLM.

---

### 4️⃣ Start Redis

```bash
redis-server
```

---

### 5️⃣ Run the App

```bash
python clinagent_mcp.py
```

The server runs on:

```
http://127.0.0.1:5050
```

---

## 🔌 API Endpoints

### `/ask` — Legacy Submit Query

```http
POST /ask
```

```json
{
  "query": "breast cancer trials without chemotherapy"
}
```

Response:

```json
{
  "job_id": "query:729204d47061f731",
  "status": "processing",
  "pages": 4,
  "message": "Summarizing 20 studies in background..."
}
```

---

### `/job_status` — Poll Progress

```http
GET /job_status?job_id=xxx
```

```json
{
  "progress_pct": 50,
  "chunks_completed": 2,
  "total_chunks": 4,
  "status": "processing"
}
```

---

### `/job_chunk` — Paginated Results

```http
GET /job_chunk?job_id=xxx&page=1
```

Returns a **Markdown summary** for that chunk.

---

### `/final_summary` — Unified Summary

```http
GET /final_summary?job_id=xxx
```

Returns the **final aggregated Markdown summary**.

---

## 🖥️ Frontend UX Flow

1. User submits query
2. UI shows:
   - “Searching trials…”
   - “Summarizing page 1 of 4…”

3. Page 1 renders immediately
4. Additional pages load on scroll
5. Final summary appears when ready

---

## 🚀 Performance Optimizations

- ✔ Chunked summarization
- ✔ Parallel LLM calls
- ✔ Redis caching
- ✔ Field normalization
- ✔ Minimal token prompts
- ✔ Lazy loading UI

Typical response:

- First page: **3–6s**
- Full summary: **8–15s**

---

## 🔐 Data Integrity Rules

- No hallucinated fields
- Missing fields omitted
- NCTId used as primary key
- Consistent PascalCase normalization

---

## 🧠 Prompt Strategy

- **Chunk Prompt** → pagination-safe summaries
- **Aggregate Prompt** → deduplicated, structured insights
- Prompts live in `/prompts` for easy iteration

---

## 📈 Scalability Notes

- Horizontal scaling via stateless Flask
- Redis handles shared state
- Background workers can move to Celery/RQ
- Model selection is fully configurable

---

## 🛠️ Future Improvements

- Streaming summaries
- User-specific context memory
- Saved searches
- Export (PDF / CSV)
- Relevance scoring
- Auth & rate limiting

---

## 📜 License

MIT License

---

## 🤝 Contributing

PRs welcome.
Please:

- Keep prompts deterministic
- Avoid breaking API contracts
- Maintain Markdown-only summaries

---

## 💡 Inspiration

- ChatGPT
- Perplexity AI
- LangChain Map–Reduce
- MCP Tooling Pattern

---

If you want next:

- CONTRIBUTING.md
- Frontend README
- Architecture diagram (SVG)
- Deployment guide (Docker / Railway / Fly.io)

Just say the word 👌
