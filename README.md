# Agent IDentity Explorer (AIDE)

**Agent IDentity Explorer (AIDE)** is an interactive dark-mode single-page web application (`aiohttp` + vanilla JavaScript) that demonstrates five Microsoft Entra ID identity, federation, and token-exchange scenarios for human users and AI agents accessing **Azure Database for PostgreSQL** (`world` sample database).

For each scenario, AIDE displays:
1. **Identity Federation & Token Exchange Diagram** — visual hop-by-hop diagram of every credential assertion, token exchange, and database/observability call.
2. **PostgreSQL Resource Perspective** — the active database session identity (`application`/`agent`, `database_user`, database, server address) and a random city/country record queried from the `world` database.
3. **Token Explorer** — decoded JWT header and payload claims of the final PostgreSQL access token, with key identity claim highlights and live claim filtering.
4. **LangChain Agent & Agent 365 Observability** (Scenarios 3–5) — executes a LangChain ReAct agent with the `@tool`-wrapped world record picker inside Microsoft OpenTelemetry (`use_microsoft_opentelemetry(..., a365_use_s2s_endpoint=True)`) and `BaggageBuilder`.

---

## Scenarios Overview

| # | Scenario | Access Type | PostgreSQL Scope | PostgreSQL `user` | LangChain + A365 OTel | `BaggageBuilder` Fields |
|---|---|---|---|---|---|---|
| **1** | **Client Credential Flow** | App-only | `https://ossrdbms-aad.database.windows.net/.default` | UAMI Entra role name | No | — |
| **2** | **Authorization Code Flow** | Delegated (Human) | `https://ossrdbms-aad.database.windows.net/user_impersonation` | Human User UPN | No | — |
| **3** | **Agent Identity Flow** | App-only | `https://ossrdbms-aad.database.windows.net/.default` | Agent Identity role name | Yes | `tenant_id`, `agent_blueprint_id`, `agent_id`, `agent_name` |
| **4** | **Agent User Flow** | Delegated (Agent User) | `https://ossrdbms-aad.database.windows.net/user_impersonation` | Agent User UPN | Yes | `tenant_id`, `agent_blueprint_id`, `agent_id`, `agent_name`, `agentic_user_id`, `agentic_user_email` |
| **5** | **Agent OBO Human User Flow** | Delegated (Human OBO) | `https://ossrdbms-aad.database.windows.net/user_impersonation` | Human User UPN | Yes | `tenant_id`, `agent_blueprint_id`, `agent_id`, `agent_name`, `user_id`, `user_email`, `user_name` |

```mermaid
flowchart LR
  subgraph S1["1. Client Credential (App-Only)"]
    direction TB
    S1_UAMI["AIDE App (UAMI)"]:::uami
    S1_ENTRA["Microsoft Entra ID<br/>IMDS / Managed Identity"]:::entra
    S1_PG[("Azure PostgreSQL<br/>PG user = UAMI Role")]:::pg

    S1_UAMI -->|"ossrdbms-aad/.default"| S1_ENTRA
    S1_ENTRA -->|"App-Only JWT"| S1_PG
  end

  subgraph S2["2. Auth Code (Human Delegated)"]
    direction TB
    S2_HUMAN["Human User<br/>Popup Login"]:::user
    S2_UAMI["UAMI (FIC)<br/>AzureADTokenExchange"]:::uami
    S2_CLIENT["Client App (MSAL)<br/>Auth Code + FIC"]:::bp
    S2_ENTRA["Microsoft Entra ID<br/>Delegated JWT"]:::entra
    S2_PG[("Azure PostgreSQL<br/>PG user = Human UPN")]:::pg

    S2_HUMAN -->|"Auth Code"| S2_CLIENT
    S2_UAMI -->|"FIC Assertion"| S2_CLIENT
    S2_CLIENT -->|"Code + FIC<br/>user_impersonation"| S2_ENTRA
    S2_ENTRA -->|"Delegated JWT"| S2_PG
  end

  subgraph S3["3. Agent Identity (App-Only)"]
    direction TB
    S3_UAMI["UAMI (FIC)"]:::uami
    S3_BP["Agent Blueprint<br/>FMI Token (T1)"]:::bp
    S3_AID["Agent Identity<br/>App-Only PG + S2S"]:::aid
    S3_LC["LangChain Agent<br/>@tool + Baggage"]:::lc
    S3_A365["Agent 365 OTel<br/>S2S Traces"]:::a365
    S3_PG[("Azure PostgreSQL<br/>PG user = Agent ID Role")]:::pg

    S3_UAMI -->|"FIC Assertion"| S3_BP
    S3_BP -->|"T1 (fmi_path=agent_id)"| S3_AID
    S3_AID -->|"ossrdbms-aad/.default"| S3_LC
    S3_AID -.->|"S2S Token"| S3_A365
    S3_LC -->|"@tool query"| S3_PG
  end

  subgraph S4["4. Agent User (Delegated)"]
    direction TB
    S4_UAMI["UAMI (FIC)"]:::uami
    S4_BP["Agent Blueprint<br/>FMI Token (T1)"]:::bp
    S4_AID["Agent Identity<br/>Exchange Token (T2)"]:::aid
    S4_AUSER["Agent User<br/>user_fic (T1 + T2)"]:::user
    S4_LC["LangChain Agent<br/>@tool + Baggage"]:::lc
    S4_A365["Agent 365 OTel<br/>S2S Traces"]:::a365
    S4_PG[("Azure PostgreSQL<br/>PG user = Agent User UPN")]:::pg

    S4_UAMI -->|"FIC Assertion"| S4_BP
    S4_BP -->|"T1 (FMI)"| S4_AID
    S4_AID -->|"T1 + T2 (user_fic)"| S4_AUSER
    S4_AID -.->|"S2S Token"| S4_A365
    S4_AUSER -->|"user_impersonation"| S4_LC
    S4_LC -->|"@tool query"| S4_PG
  end

  subgraph S5["5. Agent OBO Human (Delegated)"]
    direction TB
    S5_HUMAN["Human User<br/>Client App Auth Code"]:::user
    S5_UAMI["UAMI (FIC)<br/>Client App & Blueprint"]:::uami
    S5_DEL["User Delegation JWT<br/>access_agent_as_user"]:::user
    S5_BP["Agent Blueprint<br/>FMI Token (T1)"]:::bp
    S5_OBO["Agent Identity OBO<br/>T1 + User Assertion"]:::aid
    S5_LC["LangChain Agent<br/>@tool + Baggage"]:::lc
    S5_A365["Agent 365 OTel<br/>S2S Traces"]:::a365
    S5_PG[("Azure PostgreSQL<br/>PG user = Human UPN")]:::pg

    S5_HUMAN -->|"Auth Code"| S5_DEL
    S5_UAMI -->|"FIC (Client App)"| S5_DEL
    S5_UAMI -->|"FIC -> FMI (T1)"| S5_BP
    S5_DEL -->|"User Assertion"| S5_OBO
    S5_BP -->|"Client Assertion (T1)"| S5_OBO
    S5_OBO -->|"OBO JWT<br/>user_impersonation"| S5_LC
    S5_OBO -.->|"S2S Token"| S5_A365
    S5_LC -->|"@tool query"| S5_PG
  end

  S1 ~~~ S2 ~~~ S3 ~~~ S4 ~~~ S5

  classDef uami fill:#0c4a6e,stroke:#38bdf8,color:#f0f9ff
  classDef bp fill:#1e3a8a,stroke:#60a5fa,color:#eff6ff
  classDef entra fill:#312e81,stroke:#818cf8,color:#eef2ff
  classDef aid fill:#4c1d95,stroke:#a78bfa,color:#f5f3ff
  classDef user fill:#78350f,stroke:#fbbf24,color:#fffbeb
  classDef lc fill:#581c87,stroke:#c084fc,color:#faf5ff
  classDef a365 fill:#831843,stroke:#f472b6,color:#fdf2f8
  classDef pg fill:#064e3b,stroke:#34d399,color:#ecfdf5
```

### Token Exchange Chains

1. **Client Credential Flow (UAMI):**
   `UAMI` → IMDS/Managed Identity token for `ossrdbms-aad/.default` → `PostgreSQL`
2. **Authorization Code Flow (Human User Delegated):**
   `Human User` (popup login) + `Client App` (authenticated via `UAMI` FIC) → Auth Code exchange → `ossrdbms-aad/user_impersonation` → `PostgreSQL`
3. **Agent Identity Flow:**
   `UAMI` (FIC) → `Agent Blueprint` (`fmi_path=agent_id`) → Blueprint FMI token (`T1`) → `Agent Identity` → `ossrdbms-aad/.default` + A365 S2S token → `LangChain Agent (@tool)` → `PostgreSQL`
4. **Agent User Flow:**
   `UAMI` (FIC) → `Agent Blueprint` (`T1`) → `Agent Identity` exchange token (`T2`, `api://AzureADTokenExchange/.default`) → `user_fic` (`T1` + `T2`) → Agent User impersonation token (`ossrdbms-aad/user_impersonation`) → `LangChain Agent (@tool)` → `PostgreSQL`
5. **Agent On-Behalf-Of (OBO) Human User Flow:**
   - Leg A: `Human User` (popup login) + `Client App` (`UAMI` FIC) → Human User Agent Delegation token (`api://<agent-blueprint-client-id>/access_agent_as_user`)
   - Leg B: `UAMI` (FIC) → `Agent Blueprint` (`T1`)
   - Exchange: `Agent Identity` (`T1` + Human User Delegation token) → OBO exchange → `ossrdbms-aad/user_impersonation` → `LangChain Agent (@tool)` → `PostgreSQL`

---

## Repository Contents

| File | Description |
|---|---|
| `app.py` | Single-file `aiohttp` backend: MSAL / Microsoft Agents SDK token flows, in-memory auth & token cache, PostgreSQL world picker (`@tool`), LangChain ReAct agent, and Microsoft OpenTelemetry A365 S2S instrumentation. |
| `index.html` | Dark-mode vanilla JavaScript SPA with mode selector, popup login/logout, SVG flow diagram illustrator, PostgreSQL result view, and JWT Token Explorer. |
| `pyproject.toml` | Python dependencies installed during container image build. |
| `Dockerfile` | Multi-layer slim Python 3.12 container image definition for ACR builds. |
| `containerapp.yaml` | Azure Container Apps manifest pinned to 1 replica, with UAMI for ACR pull & Entra FIC. |
| `world-db-port.py` | Utility script to download/convert the official MySQL `world` sample database into PostgreSQL SQL. |
| `world.sql` | Point-in-time PostgreSQL dump of the `world` database (`country`: 239 rows, `city`: 4,079 rows, `countrylanguage`: 984 rows). |

---

## Prerequisites & Setup

### 1. Azure Infrastructure

- **Virtual Network (VNet)** connecting both the **Azure Container Apps Environment (CAE)** and **Azure Database for PostgreSQL Flexible Server**, with a **Private DNS Zone** (`*.private.postgres.database.azure.com`) so ACA resolves the PostgreSQL private endpoint.
- **User-Assigned Managed Identity (UAMI)** assigned to the Container App:
  - Granted `AcrPull` on the **Azure Container Registry (ACR)** so ACA pulls the image without registry credentials.
  - Used directly in Scenario 1 and as the **Federated Identity Credential (FIC)** for both the Client App and the Agent Blueprint in Scenarios 2–5.
- **ACA Replica Pinning:** Because OAuth2 `state` and MSAL token caches are kept in memory in `app.py`, `containerapp.yaml` pins `minReplicas: 1` and `maxReplicas: 1` so `/auth/callback` always hits the same replica.

### 2. Microsoft Entra ID Configuration

1. **Client App Registration** (for Human User Auth Code Flow in Scenarios 2 & 5):
   - Add Web Redirect URI: `https://<ACA_FQDN>/auth/callback`
   - Configure the **UAMI** as a Federated Identity Credential (FIC) on the Client App.
   - Add **Delegated API Permissions** (and grant admin consent):
     - Azure OSSRDBMS Database (`ossrdbms-aad`): `https://ossrdbms-aad.database.windows.net/user_impersonation`
     - Agent Blueprint scope: `api://<AGENT_BLUEPRINT_CLIENT_ID>/access_agent_as_user`

2. **Agent Blueprint, Agent Identity & Agent User**:
   - Configure the **UAMI** as a Federated Identity Credential (FIC) on the **Agent Blueprint**.
   - Via Microsoft Graph API, configure the Agent Blueprint's `identifierUris` (`api://<AGENT_BLUEPRINT_CLIENT_ID>`) and `oauth2PermissionScopes` (`access_agent_as_user`).
   - Grant the Agent Blueprint delegated permission `https://ossrdbms-aad.database.windows.net/user_impersonation` with consent for **`AllPrincipals`** (so both Human Users and Agent Users are covered).
   - Register the Agent Identity instance with **Agent 365** to enable permissionless S2S observability trace export to `api://9b975845-388f-4429-889e-eab1ef63949c/.default`.

### 3. Stage the PostgreSQL `world` Database & Entra Roles

1. Load `world.sql` into your Azure Database for PostgreSQL `world` database (as an Entra admin):

```bash
psql "host=<PG_SERVER>.postgres.database.azure.com dbname=world user=<PG_ADMIN> sslmode=require" -f world.sql
```

*(Optional)* Regenerate `world.sql` from the latest official MySQL `world` sample database:

```bash
python3 world-db-port.py --output world.sql
```

2. Create Entra ID database roles for each of the four ultimate accessors and grant `SELECT` on the `world` tables:

```sql
-- 1. UAMI (Scenario 1)
SELECT * FROM pgaadauth_create_principal('<UAMI_PG_ENTRA_ROLE_NAME>', false, false);

-- 2. Human User (Scenarios 2 & 5)
SELECT * FROM pgaadauth_create_principal('<HUMAN_USER_UPN>', false, false);

-- 3. Agent Identity (Scenario 3 — map the Agent Identity, NOT the Blueprint)
SELECT * FROM pgaadauth_create_principal('<AGENT_IDENTITY_PG_ENTRA_ROLE_NAME>', false, false);

-- 4. Agent User (Scenario 4)
SELECT * FROM pgaadauth_create_principal('<AGENT_USER_UPN>', false, false);

-- Grant read-only access to the world tables
GRANT SELECT ON TABLE city, country, countrylanguage
  TO "<UAMI_PG_ENTRA_ROLE_NAME>",
     "<HUMAN_USER_UPN>",
     "<AGENT_IDENTITY_PG_ENTRA_ROLE_NAME>",
     "<AGENT_USER_UPN>";
```

---

## Build & Deploy to Azure Container Apps

1. Build the container image directly in Azure Container Registry (ACR):

```bash
az acr build \
  --registry <ACR_NAME> \
  --image agent-id-explorer:latest \
  .
```

2. Update placeholders in `containerapp.yaml` and deploy to ACA:

```bash
az containerapp create \
  --name aide \
  --resource-group <RESOURCE_GROUP> \
  --yaml containerapp.yaml
```

For subsequent updates:

```bash
az containerapp update \
  --name aide \
  --resource-group <RESOURCE_GROUP> \
  --yaml containerapp.yaml
```

---

## SPA API Reference

| Method & Path | Description |
|---|---|
| `GET /` | Serves `index.html` (initializes `aide_sid` session cookie). |
| `GET /api/health` | Liveness/readiness probe for ACA. |
| `GET /api/config` | Returns non-secret runtime metadata (scopes, DB name, LLM & OTel status). |
| `GET /api/auth/me` | Returns current human user session state and cached delegation modes. |
| `GET /api/auth/login?mode=pg_delegated\|agent_obo` | Initiates MSAL Auth Code Flow inside a popup window so SPA state is preserved. |
| `GET /auth/callback` | Entra ID redirect URI; exchanges auth code, caches token in memory, posts result to `window.opener`, and closes popup. |
| `POST /api/auth/logout` | Clears the session's in-memory MSAL token cache and user state. |
| `POST /api/scenarios/{1..5}/execute` | Executes the selected scenario and returns hop telemetry, PostgreSQL session + random world record, LangChain/A365 trace details, and decoded JWT claims. |

---

## Environment Variables

| Variable | Required For | Description |
|---|---|---|
| `PORT` | All | HTTP port (default `8080`). |
| `UAMI_CLIENT_ID` | Scenarios 1–5 | User-Assigned Managed Identity Client ID (used directly, as FIC, and for Foundry auth). |
| `UAMI_PG_USER` | Scenario 1 | PostgreSQL Entra role name for the UAMI. |
| `CLIENT_APP_ID` | Scenarios 2, 5 | Client App registration Client ID. |
| `CLIENT_APP_NAME` | Scenario 2 | Client App display name (optional; falls back to JWT `app_displayname` or `CLIENT_APP_ID`). |
| `REDIRECT_URI` | Scenarios 2, 5 | Auth callback URL (`https://<ACA_FQDN>/auth/callback`). |
| `CONNECTIONS__SERVICE_CONNECTION__SETTINGS__*` | Scenarios 3–5 | Microsoft 365 Agents SDK service connection (`AUTHORITY`, `AUTHTYPE=FederatedCredentials`, `CLIENTID` = Agent Blueprint Client ID, `FEDERATEDCLIENTID` = UAMI Client ID, `TENANTID`). |
| `AGENTIC_INSTANCE_ID` | Scenarios 3–5 | Agent Identity (instance) Client ID. |
| `AGENT_IDENTITY_PG_USER` | Scenario 3 | PostgreSQL Entra role name for the Agent Identity. |
| `AGENT_NAME` | Scenarios 3–5 | Agent display name for `BaggageBuilder`. |
| `AGENTIC_USER_ID` | Scenario 4 | Agentic User Entra Object ID (`oid`). |
| `AGENT_USER_UPN` | Scenario 4 | Agentic User UPN / email (also used as PG `user`). |
| `PG_HOST`, `PG_PORT`, `PG_DATABASE`, `PG_SSLMODE` | All | Azure PostgreSQL connection settings (`world`, `5432`, `require`). |
| `FOUNDRY_PROJECT_ENDPOINT`, `FOUNDRY_MODEL` | Scenarios 3–5 | Azure AI Foundry project endpoint and model name (authenticated via `UAMI_CLIENT_ID`). |
