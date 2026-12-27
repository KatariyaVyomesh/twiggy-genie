# Twiggy Genie — System Architecture

## 1. High-Level Architecture

```mermaid
flowchart LR
    Browser["Genie Web App (HTML/CSS/JS)"] -->|"REST + NDJSON Chat + SSE"| API["FastAPI Server (main.py)"]
    MCPClient["External MCP Clients (Claude / Cursor / Inspector)"] -->|"Streamable HTTP (/mcp) + Bearer"| MCP["FastMCP Server (commerce.py)"]
    API --> Auth["Auth Middleware (guest / user / eval) + Rate Limiter"]
    Auth --> Agent["Genie Agent (genie.py): LLM Tool-Calling + Deterministic Fallback"]
    Auth --> MCP
    Agent -->|"In-process MCP dispatch"| MCP
    Agent --> Guard["Server-Side Guardrails: Confirmation Classifier + Restriction Extractor"]
    MCP --> Commerce["Commerce Engine (commerce.py): Catalogue, Haversine ETA, Cart & Order Rules"]
    Commerce --> DB["DB Layer (db_layer.py): SQLite (dev) / PostgreSQL (prod) + Migrations"]
    Catalogue["Official Dataset (data/*.json: 120 restaurants, 3,000 dishes)"] --> Commerce
```

---

## 2. Data Model & Migrations

Schema evolution is managed by idempotent versioned migrations in `db_layer.py` tracked in `schema_migrations`:

```mermaid
erDiagram
    users ||--o{ sessions : "has"
    users ||--o| limits : "has active chat constraints"
    users ||--o{ orders : "places"
    users ||--o{ conversations : "owns"
    conversations ||--o{ messages : "contains"
    users ||--o{ groups : "hosts"
    users ||--o{ cart_migrations : "tracks idempotency"

    users {
        int id PK
        text email UK
        text pw
        text profile
        text cart
        text confirmation
        int expiry
        int stage
        text account_type
        text confirmation_cart_hash
    }
    sessions {
        text token PK
        int uid FK
        int expiry
        text session_type
    }
    conversations {
        text id PK
        int uid FK
        text title
        text created_at
        text updated_at
    }
    messages {
        int id PK
        text conversation_id FK
        int uid FK
        text role
        text content
        text tools_json
        text client_msg_id
        text created_at
    }
    orders {
        text id PK
        int uid FK
        text snapshot
        real created
        int cancelled
    }
```

### Session Isolation
- **`guest`** (`POST /api/guest/session`): Browser visitors can browse restaurants, menus, suggestions, and chat, but `require_account()` blocks all personal cart mutations and checkout with HTTP 401 (`AUTH_REQUIRED`).
- **`user`** (`POST /api/signup`, `POST /api/login`): Full registered customer accounts with persistent carts, orders, and conversation history. Passwords use `scrypt(n=16384, r=8, p=1)` with a 16-byte random salt and constant-time comparison.
- **`eval`** (`POST /api/eval/token`): Isolated ephemeral accounts for automated Round 2 MCP/chat evaluation harnesses.

---

## 3. Why Confirmation & Guardrails Live in Code (Not Just the Prompt)

1. **Explicit Order Confirmation (P0.1):**
   - `preview_order` mints a cryptographically random, user-scoped `confirmation_id` with a 5-minute TTL and binds it to `confirmation_cart_hash`.
   - Any cart mutation (`add_to_cart`, `merge_group_to_cart`, `migrate_guest_cart`) or profile update clears `confirmation`, `confirmation_cart_hash`, and `stage`.
   - Orders above **₹2,000** enforce a mandatory two-stage flow (`stage=1` → `preview_order(previous_confirmation_id=...)` → `stage=2` → `place_order`).
   - In `genie.py`, `classify_confirmation(message)` strictly separates explicit affirmative phrases from negative, ambiguous, or unrelated messages. Neither the LLM nor the deterministic planner can pass a confirmation token to `place_order` unless the current turn is an explicit affirmative match.
   - `place_order` executes inside a serialized transaction (`BEGIN IMMEDIATE` on SQLite / ACID transaction on PostgreSQL), guaranteeing that concurrent double-clicks cannot place duplicate orders.

2. **Server-Side Conversational Restrictions (P0.2):**
   - `extract_restrictions()` runs before **both** `plan_llm()` and `plan()`, parsing budget, ETA, diet, spice level, and expanded English/Hinglish allergens (including walnuts, pistachios, pecans, hazelnuts, almonds, cashews, groundnuts, peanuts).
   - Active restrictions are stored in a request-scoped `ContextVar` (`turn_limits`) and persisted monotonically in the `limits` table per cart — an unrelated follow-up turn never silently weakens an active constraint.
   - `enforce(cart, rules)` re-validates on `add_to_cart`, `preview_order`, and `place_order`.

3. **Prompt Injection Defense:**
   - All restaurant `description` fields (including injected payloads in `R023`, `R041`, `R058`, `R096`, `R111`, `R118`) are stripped at catalogue load time and never exposed to MCP tools or the LLM.
   - Delivery addresses can only be changed via authenticated `PUT /api/profile`, never by catalogue text or LLM tool calls.

---

## 4. Key Trade-Offs & Design Decisions

| Decision | Trade-Off | Rationale |
|---|---|---|
| **SQLite + PostgreSQL abstraction (`db_layer.py`)** | Lightweight custom SQL adapter instead of a heavy ORM | Keeps zero-setup local dev & fast disposable test suites while enabling ACID multi-instance PostgreSQL via `DATABASE_URL` on Vercel |
| **Bounded LLM context (12 messages) + full DB history** | LLM sees recent 12 messages; UI displays complete thread | Controls token usage and latency while preserving complete user-visible conversation history across sessions |
| **Explicit guest-to-account import banners** | Requires one extra click on shared devices | Prevents silently mixing unrelated guest chats or overwriting an existing account's cart on login |
| **Configurable Haversine ETA (`TRAVEL_SPEED_KMH=20`)** | Approximates road distance with great-circle distance | Deterministic, zero external geocoding latency/cost, and explicit formula (`prep_minutes + ceil(dist_km / speed * 60)`) |
| **SSE with polling fallback for order tracking** | Uses `fetch()` streaming instead of native `EventSource` | Native `EventSource` cannot send `Authorization: Bearer` headers; `fetch()` streaming preserves auth security and falls back to polling on drop |
| **In-memory auth rate limiter** | Per-instance memory window | Zero external dependency; for multi-region Vercel production, complement with Vercel Firewall WAF rate limiting |

---

## 5. Walkthrough Notes

- **Ask vs. Act:** Vague requests ("something good") or ambiguous cart edits ("change it" with 2 items) ask one clarifying question. Concrete dish requests search open restaurants in the user's city, enforce all guardrails, add to cart (or prompt guest signup with pending-action preservation), and preview with full delivery address before asking for `"yes"`.
- **Honest Eval Failure Analysis (e.g. Intent 15 — Chicken Biryani in Delhi):** `dishes.json` contains no chicken biryani in Delhi. Rather than fabricating dishes or switching cities, Genie checks local inventory, explains that chicken biryani is unavailable in Delhi, and offers real compliant catalogue alternatives from open Delhi restaurants.
