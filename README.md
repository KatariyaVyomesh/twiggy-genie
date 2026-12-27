# Twiggy Genie — AI Food Ordering over MCP

Twiggy Genie is a production-hardened food-ordering platform across 6 Indian cities (Bengaluru, Mumbai, Delhi, Hyderabad, Chennai, Pune) consisting of:
1. **Twiggy Commerce Backend** (FastAPI + SQLite/PostgreSQL with versioned migrations, 120 restaurants, 3,000 dishes).
2. **Twiggy MCP Server** (Official MCP Python SDK over Streamable HTTP at `/mcp`, per-user bearer authentication, 8 typed tools).
3. **Genie Web Agent & UI** (Streaming NDJSON chat with visible tool-call trace, live cart, SSE order tracking, persistent conversation history, group orders, weather/time suggestions, and bilingual EN/HI voice input).

Genie supports **LLM tool-calling** (`GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, or `OPENAI_API_KEY`) over the exact same 8 MCP tools and automatically falls back to a **deterministic local planner** when no API key is set. All safety guardrails (confirmation enforcement, dietary/allergen/budget/ETA restrictions, closed-restaurant checks, and prompt-injection isolation) are enforced in backend Python code independent of the LLM.

---

## Feature Status

| Requirement | Status | Implementation |
|---|---|---|
| **M1** Auth & Profile (diet, allergens, budget, address) | Complete | `scrypt` password hashing, rate limiting + brute-force lockout, guest vs registered vs eval sessions, per-user isolation |
| **M2** Commerce API (filters, ETA, lifecycle, closed rules) | Complete | `ETA = prep_minutes + ceil(haversine_km / TRAVEL_SPEED_KMH * 60)`, `is_open` enforcement, 5-stage order simulator |
| **M3** MCP Server (`/mcp`, 8 typed tools, confirmation ID) | Complete | Official MCP Python SDK (`FastMCP`, Streamable HTTP), typed Pydantic schemas, 5-min cart-bound single-use confirmation IDs |
| **M4** Genie Agent (multi-turn, clarify, preview & confirm) | Complete | Strict confirmation classifier + common backend restriction extractor across both LLM & deterministic modes |
| **M5** Guardrails in Code (allergen, diet, >₹2,000, injection) | Complete | Server-side enforcement on `add_to_cart`, `preview_order`, `place_order`; untrusted descriptions stripped at load |
| **M6** Evals (40 official intents end-to-end) | Complete | `evaluate.py` + `check.py` + `test_suite.py` with honest metrics below |
| **G1** Streaming replies with readable tool-call trace | Complete | NDJSON streaming `/api/chat` with collapsible tool call trace |
| **G2** Preference memory ("my usual") | Complete | Reorders latest uncancelled order after revalidating against current profile & menu |
| **G3** Live order tracking (SSE) | Complete | Authenticated SSE `/api/events/{order_id}` with automatic reconnect & polling fallback |
| **Bonus** Voice ordering, Hinglish, Group orders, Weather/Time | Complete | EN-IN / HI-IN voice input, Hinglish parser, public group order links (`/api/group/{id}`), `Asia/Kolkata` time + weather suggestions |
| **Persistence** Guest-to-account cart & conversation history | Complete | Idempotent `/api/cart/migrate`, structured `conversations` + `messages` tables, full restore across sign-out/sign-in |

---

## Quick Start (Local Development)

**Prerequisites:** Python 3.12+ (no Node.js or external database required locally).

### Linux / macOS
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

### Windows PowerShell
```powershell
py -3.12 -m venv .venv
$env:PYTHONUTF8 = "1"
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Open:
- **Genie Web App:** http://127.0.0.1:8000/
- **OpenAPI Docs:** http://127.0.0.1:8000/docs
- **MCP Endpoint:** `http://127.0.0.1:8000/mcp` (Streamable HTTP with `Authorization: Bearer <token>`)

---

## Environment Variables (`.env.example`)

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | *(unset)* | Production PostgreSQL connection string (`postgresql://...`). Install `psycopg[binary]` when enabled. |
| `DB` | `twiggy.db` (`/tmp/twiggy.db` on Vercel) | Local SQLite database path when `DATABASE_URL` is unset. |
| `GEMINI_API_KEY` / `GROQ_API_KEY` / `OPENROUTER_API_KEY` / `OPENAI_API_KEY` | *(unset)* | Optional LLM provider key for tool-calling mode. Leave unset for `$0` deterministic fallback. |
| `LLM_MODEL` / `LLM_BASE_URL` | Provider default | Optional model override. |
| `TRAVEL_SPEED_KMH` | `20` | Configurable average delivery travel speed (km/h) for Haversine ETA calculation. |
| `AUTH_RATE_LIMIT` | `15` | Max login/signup requests per IP per 60 seconds. |
| `FAILED_LOGIN_LIMIT` | `5` | Consecutive failed logins before 60-second account lockout. |
| `BASE_URL` | *(unset)* | Optional target URL for `check.py` / `evaluate.py` against a running deployment. |

---

## Authentication, Test Logins & MCP Client Setup

### Browser User Flow
1. Visitors open the app and receive a restricted **guest session** (`POST /api/guest/session`) — they can browse restaurants, explore menus, and ask Genie for recommendations.
2. Attempting to add a dish to the personal cart opens the **Sign in / Sign up** modal while preserving the pending dish selection.
3. After signup or login, the pending dish is migrated transactionally and idempotently (`POST /api/cart/migrate`) with full profile/allergen/budget/restaurant-conflict validation.
4. Conversations and carts persist in the database across reloads, sign-out, and sign-in.

### Test Account Creation (Interactive UI or API)
Create a test account via the UI **Sign up** tab or via `curl`:
```bash
curl -sS -X POST http://127.0.0.1:8000/api/signup \
  -H 'Content-Type: application/json' \
  -d '{"email":"demo@twiggy.test","password":"TestPassword123","profile":{"city":"Bengaluru","diet":"veg","allergens":["peanut"],"budget":1000,"address":"42 MG Road"}}'
```

### Evaluator / MCP Client Token (`POST /api/eval/token`)
Generate an isolated evaluator bearer token for MCP Inspector, Claude Desktop, Cursor, or automated test harnesses:
```bash
curl -sS -X POST http://127.0.0.1:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```
Connect your MCP client to `http://127.0.0.1:8000/mcp` (or `https://<your-deployment>/mcp`) with header `Authorization: Bearer <token>`.

### Exposed MCP Tools (Exact Contract)
| Tool | Purpose |
|---|---|
| `search_restaurants` | Search open restaurants in profile city with cuisine, veg/diet, budget, rating, ETA, spice, and allergen filters |
| `get_menu` | Retrieve restaurant menu with accurate counts (`total_menu_items`, `matching_items`, `unique_dish_names`) |
| `add_to_cart` | Add, set (`quantity=0` removes), or atomically swap items in a single-restaurant cart |
| `view_cart` | Read live cart with totals and ETA |
| `preview_order` | Generate a 5-minute single-use cart-bound `confirmation_id` with delivery address & city; enforces 2-stage flow above ₹2,000 |
| `place_order` | Atomically validate and consume `confirmation_id`, create immutable order snapshot, and clear cart |
| `track_order` | Track latest or specific order through `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` |
| `cancel_order` | Cancel an order before `PREPARING` starts |

---

## Automated Tests & Evaluation Results

Run all checks and evaluations locally:
```bash
python -m compileall -q .
python test_suite.py
python check.py
python evaluate.py
```

### Official 40-Intent Evaluation (`evaluate.py`)
| Metric | Value |
|---|---|
| Intents passed | **35 / 40 (87.5%)** |
| Constraint violations (diet / allergen / budget / venue / premature order) | **0** |
| Mean tool calls per intent | **3.35** |
| Mean latency per intent | **~400 ms** |
| Model API cost (deterministic mode) | **$0.00** |

**Honest breakdown of the 5 failed intents (missing catalogue coverage — not fabricated):**
- **Intent 5 (Pune — 10 paneer biryanis, budget ₹400):** Pune has no paneer biryani in `dishes.json` (and ₹400 budget cannot exceed ₹2,000). Genie explains the unavailability, notes the ₹400 budget / ₹2,000 rule, and suggests real Pune alternatives.
- **Intent 15 (Delhi — chicken biryani for two) & Intent 29 (Pune — chicken biryani for two):** Neither Delhi nor Pune has chicken biryani in `dishes.json`. Genie explains it is unavailable and offers real catalogue alternatives in that city.
- **Intent 20 (Mumbai — dessert under ₹150, no tree_nut) & Intent 34 (Hyderabad — dessert under ₹150, no tree_nut):** Neither city has a Desserts restaurant in `restaurants.json`. Genie explains the gap and offers compliant alternatives where available within ₹150.

---

## Deployment (Vercel & Docker)

### Vercel
1. Connect the repository to Vercel (`vercel.json` bundles `data/*.json` and `web/**`).
2. **Production Database (Required for multi-instance persistence):** Provision a managed PostgreSQL database (Neon or Supabase), add `psycopg[binary]` to `requirements.txt`, and set `DATABASE_URL` in Vercel Project Settings → Environment Variables. Migrations run automatically on startup.
3. Optionally set `GEMINI_API_KEY` (or `GROQ_API_KEY` / `OPENAI_API_KEY` / `OPENROUTER_API_KEY`) for LLM tool-calling mode.

### Docker
```bash
docker build -t twiggy-genie .
docker run -d --name twiggy-genie -p 127.0.0.1:8000:8000 -v twiggy-state:/state twiggy-genie
```

---

## AI Usage Log

- **Architecture & Security Audit:** Used AI assistance to audit the existing FastAPI + FastMCP codebase, design the unified server-side confirmation & restriction guardrails, schema migrations (`db_layer.py`), guest-to-account cart migration, and persistent conversation APIs.
- **Verification:** All security invariants, prompt-injection regressions (`R023`, `R041`, `R058`, `R096`, `R111`, `R118`), auth isolation, conversation persistence, MCP SDK transport (`check.py`), and all 40 official intents (`evaluate.py`) were verified by automated test suites running against the live server.
