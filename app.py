"""
Agent IDentity Explorer (AIDE) — Single-file aiohttp web application.

Illustrates five Microsoft Entra ID identity and access scenarios for AI agents
accessing Azure Database for PostgreSQL (world sample database), with:
  1. Client credential flow (UAMI -> PostgreSQL)
  2. Authorization code flow (Human user delegated via Client App + UAMI FIC -> PostgreSQL)
  3. Agent identity flow (Agent Blueprint -> Agent Identity -> PostgreSQL via LangChain)
  4. Agent user flow (Agent Blueprint -> Agent Identity -> Agent User impersonation -> PostgreSQL via LangChain)
  5. Agent on-behalf-of human user flow (Client App Auth Code + Agent Blueprint -> Human OBO -> PostgreSQL via LangChain)

Agentic connections use Microsoft 365 Agents SDK (`CONNECTIONS__SERVICE_CONNECTION__SETTINGS__*`),
and auth state / MSAL token caches are kept in memory; deploy ACA pinned to 1 replica.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jwt
import msal
import psycopg
from aiohttp import web
from azure.identity import ManagedIdentityCredential
from dotenv import load_dotenv
from langchain.chat_models import init_chat_model
from langchain_core.tools import tool
from langchain_openai import AzureChatOpenAI, ChatOpenAI
from opentelemetry import trace

try:
    from langchain.agents import create_agent as create_lc_agent
except ImportError:  # pragma: no cover - LangChain < 1.0 fallback
    from langgraph.prebuilt import create_react_agent as create_lc_agent  # type: ignore[no-redef]

# Microsoft 365 Agents SDK
from microsoft_agents.activity import load_configuration_from_env
from microsoft_agents.authentication.msal import MsalConnectionManager

# Microsoft OpenTelemetry Distro + Agent 365 Observability
from microsoft.opentelemetry import use_microsoft_opentelemetry
from microsoft.opentelemetry.a365.core import (
    AgentDetails,
    BaggageBuilder,
    InvokeAgentScope,
    InvokeAgentScopeDetails,
    Request as A365Request,
)

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("aide")

# ---------------------------------------------------------------------------
# Constants & Scopes
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = BASE_DIR / "index.html"

PG_RESOURCE = "https://ossrdbms-aad.database.windows.net"
PG_APP_SCOPE = f"{PG_RESOURCE}/.default"
PG_DELEGATED_SCOPE = f"{PG_RESOURCE}/user_impersonation"

FIC_EXCHANGE_SCOPE = "api://AzureADTokenExchange/.default"
OBSERVABILITY_S2S_SCOPE = "api://9b975845-388f-4429-889e-eab1ef63949c/.default"

SESSION_COOKIE_NAME = "aide_sid"

WORLD_RANDOM_RECORD_SQL = """
SELECT city.name AS city, country.name AS country, city.district, city.population
FROM city
JOIN country ON city.countrycode = country.code
ORDER BY RANDOM()
LIMIT 1;
""".strip()

PG_SESSION_INFO_SQL = """
SELECT
    current_user AS current_user,
    session_user AS session_user,
    current_database() AS database,
    inet_server_addr()::text AS server_addr,
    version() AS server_version;
""".strip()


# ---------------------------------------------------------------------------
# Microsoft 365 Agents SDK Configuration & Connection Manager
# ---------------------------------------------------------------------------

agents_sdk_config = load_configuration_from_env(os.environ)
_service_conn_settings: dict[str, Any] = (
    agents_sdk_config.get("CONNECTIONS", {})
    .get("SERVICE_CONNECTION", {})
    .get("SETTINGS", {})
)
connection_manager: MsalConnectionManager | None = None
token_provider: Any = None
if _service_conn_settings:
    connection_manager = MsalConnectionManager(**agents_sdk_config)
    token_provider = connection_manager.get_default_connection()

# Global in-memory MSAL token cache for agentic app-only & OBO exchanges
msal_token_cache = msal.SerializableTokenCache()


# ---------------------------------------------------------------------------
# Application Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AppConfig:
    port: int = int(os.getenv("PORT", "8080"))
    tenant_id: str = (
        _service_conn_settings.get("TENANTID") or os.getenv("TENANT_ID", "")
    )

    # User-Assigned Managed Identity (Scenario 1 direct + FIC for Client App/Blueprint + Foundry)
    uami_client_id: str = (
        os.getenv("UAMI_CLIENT_ID")
        or _service_conn_settings.get("FEDERATEDCLIENTID", "")
    )
    uami_pg_user: str = os.getenv("UAMI_PG_USER", "")

    # Client App for human user Authorization Code Flow (Scenarios 2 & 5)
    client_app_id: str = os.getenv("CLIENT_APP_ID", "")
    redirect_uri: str = os.getenv("REDIRECT_URI", "")

    # Agent Blueprint / Agent Identity / Agent User (Scenarios 3, 4, 5)
    agent_blueprint_client_id: str = (
        _service_conn_settings.get("CLIENTID")
        or os.getenv("AGENT_BLUEPRINT_CLIENT_ID", "")
    )
    agent_identity_client_id: str = (
        os.getenv("AGENTIC_INSTANCE_ID")
        or os.getenv("AGENT_IDENTITY_CLIENT_ID", "")
    )
    agent_identity_pg_user: str = os.getenv("AGENT_IDENTITY_PG_USER", "")
    agent_name: str = os.getenv("AGENT_NAME", "AIDE Explorer Agent")
    agent_user_id: str = (
        os.getenv("AGENTIC_USER_ID") or os.getenv("AGENT_USER_ID", "")
    )
    agent_user_upn: str = os.getenv("AGENT_USER_UPN", "")

    # Azure PostgreSQL
    pg_host: str = os.getenv("PG_HOST") or os.getenv("PGHOST", "")
    pg_port: int = int(os.getenv("PG_PORT") or os.getenv("PGPORT", "5432"))
    pg_database: str = os.getenv("PG_DATABASE") or os.getenv("PGDATABASE", "world")
    pg_sslmode: str = os.getenv("PG_SSLMODE") or os.getenv("PGSSLMODE", "require")

    # LLM configuration for LangChain Agent (Scenarios 3, 4, 5)
    foundry_project_endpoint: str = os.getenv("FOUNDRY_PROJECT_ENDPOINT", "")
    foundry_model: str = os.getenv("FOUNDRY_MODEL", "")
    azure_openai_endpoint: str = os.getenv("AZURE_OPENAI_ENDPOINT", "")
    azure_openai_api_key: str = os.getenv("AZURE_OPENAI_API_KEY", "")
    azure_openai_deployment: str = os.getenv("AZURE_OPENAI_DEPLOYMENT", "")
    azure_openai_api_version: str = os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21")
    azure_openai_use_uami: bool = (
        os.getenv("AZURE_OPENAI_USE_UAMI", "false").lower() in ("1", "true", "yes")
    )
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
    openai_model: str = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

    # Agent 365 Observability / Microsoft OpenTelemetry
    enable_a365_exporter: bool = (
        os.getenv("ENABLE_A365_OBSERVABILITY_EXPORTER", "true").lower()
        in ("1", "true", "yes")
    )
    a365_cluster_category: str = os.getenv("A365_CLUSTER_CATEGORY", "prod")

    @property
    def authority(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant_id}"

    @property
    def agent_delegation_scope(self) -> str:
        return f"api://{self.agent_blueprint_client_id}/access_agent_as_user"

    @property
    def llm_configured(self) -> bool:
        has_foundry = bool(self.foundry_project_endpoint and self.foundry_model)
        has_aoai = bool(
            self.azure_openai_endpoint
            and self.azure_openai_deployment
            and (self.azure_openai_api_key or self.azure_openai_use_uami)
        )
        has_openai = bool(self.openai_api_key)
        return has_foundry or has_aoai or has_openai


CONFIG = AppConfig()
_otel_initialized = False


# ---------------------------------------------------------------------------
# In-memory Session & Auth State (ACA pinned to 1 replica)
# ---------------------------------------------------------------------------


@dataclass
class UserSession:
    session_id: str
    token_cache: msal.SerializableTokenCache = field(
        default_factory=msal.SerializableTokenCache
    )
    user_info: dict[str, Any] | None = None
    cached_modes: set[str] = field(default_factory=set)
    created_at: float = field(default_factory=time.time)


SESSIONS: dict[str, UserSession] = {}
PENDING_AUTH_FLOWS: dict[str, dict[str, Any]] = {}


def get_or_create_session(request: web.Request) -> tuple[UserSession, bool]:
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if sid and sid in SESSIONS:
        return SESSIONS[sid], False
    new_sid = secrets.token_urlsafe(32)
    sess = UserSession(session_id=new_sid)
    SESSIONS[new_sid] = sess
    return sess, True


def attach_session_cookie(response: web.StreamResponse, session: UserSession) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        session.session_id,
        httponly=True,
        samesite="Lax",
        path="/",
    )


def resolve_redirect_uri(request: web.Request) -> str:
    if CONFIG.redirect_uri:
        return CONFIG.redirect_uri
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host)
    return f"{proto}://{host}/auth/callback"


# ---------------------------------------------------------------------------
# JWT Decoding & Validation Helpers
# ---------------------------------------------------------------------------


def parse_msal_response(msal_response: dict[str, Any] | None) -> str:
    access_token = (msal_response or {}).get("access_token")
    if access_token:
        return str(access_token)
    raise RuntimeError(f"MSAL token acquisition failed: {msal_response}")


def decode_jwt(token: str) -> dict[str, Any]:
    """Decode JWT header and payload without signature verification for Token Explorer UI."""
    try:
        header = jwt.get_unverified_header(token)
    except Exception:
        header = {}
    try:
        payload = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except Exception as exc:
        payload = {"decode_error": str(exc)}

    summary = {
        "aud": payload.get("aud"),
        "iss": payload.get("iss"),
        "sub": payload.get("sub"),
        "oid": payload.get("oid"),
        "tid": payload.get("tid"),
        "idtyp": payload.get("idtyp"),
        "appid": payload.get("appid") or payload.get("azp"),
        "scp": payload.get("scp"),
        "roles": payload.get("roles"),
        "upn": payload.get("upn") or payload.get("preferred_username"),
        "name": payload.get("name"),
        "xms_act_fct": payload.get("xms_act_fct"),
        "xms_sub_fct": payload.get("xms_sub_fct"),
        "xms_idrel": payload.get("xms_idrel"),
        "iat": payload.get("iat"),
        "exp": payload.get("exp"),
    }
    return {
        "header": header,
        "payload": payload,
        "summary": {k: v for k, v in summary.items() if v is not None},
    }


def _require_config(fields: list[tuple[str, str]]) -> None:
    missing = [name for name, val in fields if not val]
    if missing:
        raise ValueError(
            f"Missing required environment configuration: {', '.join(missing)}"
        )


def _require_token_provider() -> Any:
    if token_provider is None:
        raise ValueError(
            "Microsoft 365 Agents SDK service connection is not configured. "
            "Set CONNECTIONS__SERVICE_CONNECTION__SETTINGS__* environment variables."
        )
    return token_provider


# ---------------------------------------------------------------------------
# Token Acquisition Methods (Microsoft 365 Agents SDK + MSAL + Azure Identity)
# ---------------------------------------------------------------------------


def get_uami_token_sync(scope: str) -> str:
    """Scenario 1 / UAMI FIC: Acquire token directly from User-Assigned Managed Identity."""
    _require_config([("UAMI_CLIENT_ID", CONFIG.uami_client_id)])
    return ManagedIdentityCredential(client_id=CONFIG.uami_client_id).get_token(scope).token


def get_client_app_msal_app(
    token_cache: msal.TokenCache | None = None,
) -> msal.ConfidentialClientApplication:
    """Create Client App MSAL confidential client using UAMI FIC assertion (Scenarios 2 & 5)."""
    _require_config(
        [
            ("TENANT_ID", CONFIG.tenant_id),
            ("CLIENT_APP_ID", CONFIG.client_app_id),
            ("UAMI_CLIENT_ID", CONFIG.uami_client_id),
        ]
    )
    uami_token = get_uami_token_sync(FIC_EXCHANGE_SCOPE)
    return msal.ConfidentialClientApplication(
        client_id=CONFIG.client_app_id,
        client_credential={"client_assertion": lambda: uami_token},
        authority=CONFIG.authority,
        token_cache=token_cache if token_cache is not None else msal_token_cache,
    )


async def get_agent_id_msal_app() -> msal.ConfidentialClientApplication:
    """
    Create Agent Identity MSAL confidential client using the Agent Blueprint assertion
    acquired from Microsoft 365 Agents SDK (`token_provider.get_agentic_application_token`).
    Used for Scenario 3 (app-only PG), Scenario 5 (OBO), and Agent 365 S2S observability.
    """
    _require_config(
        [
            ("TENANT_ID", CONFIG.tenant_id),
            ("AGENTIC_INSTANCE_ID", CONFIG.agent_identity_client_id),
        ]
    )
    provider = _require_token_provider()
    agentbp_token = await provider.get_agentic_application_token(
        tenant_id=CONFIG.tenant_id,
        agent_app_instance_id=CONFIG.agent_identity_client_id,
    )
    if not agentbp_token:
        raise RuntimeError(
            "Failed to acquire Agent Blueprint application token via MsalConnectionManager."
        )
    return msal.ConfidentialClientApplication(
        client_id=CONFIG.agent_identity_client_id,
        client_credential={"client_assertion": lambda: agentbp_token},
        authority=CONFIG.authority,
        token_cache=msal_token_cache,
    )


async def get_observability_token() -> str:
    """Acquire Agent Identity S2S observability token for Microsoft Agent 365."""
    app_cca = await get_agent_id_msal_app()
    result = await asyncio.to_thread(
        app_cca.acquire_token_for_client,
        scopes=[OBSERVABILITY_S2S_SCOPE],
    )
    return parse_msal_response(result)


async def get_agent_user_token(scopes: list[str]) -> str:
    """Scenario 4: Acquire Agent User impersonation token via M365 Agents SDK `get_agentic_user_token`."""
    _require_config(
        [
            ("TENANT_ID", CONFIG.tenant_id),
            ("AGENTIC_INSTANCE_ID", CONFIG.agent_identity_client_id),
            ("AGENTIC_USER_ID", CONFIG.agent_user_id),
        ]
    )
    provider = _require_token_provider()
    token = await provider.get_agentic_user_token(
        tenant_id=CONFIG.tenant_id,
        agent_app_instance_id=CONFIG.agent_identity_client_id,
        agentic_user_id=CONFIG.agent_user_id,
        scopes=scopes,
    )
    if not token:
        raise RuntimeError("Failed to acquire Agent User token via get_agentic_user_token.")
    return str(token)


class LoginRequiredError(Exception):
    def __init__(self, login_mode: str, message: str) -> None:
        super().__init__(message)
        self.login_mode = login_mode


def _find_session_account(
    cca: msal.ConfidentialClientApplication, session: UserSession
) -> dict[str, Any] | None:
    accounts = cca.get_accounts()
    if not accounts:
        return None
    target_oid = (session.user_info or {}).get("oid")
    if target_oid:
        matched = next(
            (item for item in accounts if item.get("local_account_id") == target_oid),
            None,
        )
        if matched:
            return matched
    return accounts[0]


def acquire_human_silent_token_sync(
    session: UserSession, scopes: list[str], login_mode: str
) -> str:
    """Acquire delegated human user token silently from the session's MSAL token cache."""
    cca = get_client_app_msal_app(token_cache=session.token_cache)
    account = _find_session_account(cca, session)
    if not account:
        raise LoginRequiredError(
            login_mode,
            "Human user sign-in is required for this delegated scenario. Please sign in first.",
        )
    result = cca.acquire_token_silent_with_error(scopes, account=account)
    if not result or "access_token" not in result:
        raise LoginRequiredError(
            login_mode,
            f"No cached token for scope '{scopes[0]}'. Please sign in to grant/refresh delegation.",
        )
    return parse_msal_response(result)


async def get_obo_token(
    session: UserSession, scopes: list[str]
) -> tuple[str, str]:
    """
    Scenario 5: Acquire human user delegation token (`api://<blueprint>/access_agent_as_user`)
    from Client App MSAL cache, then exchange via Agent Identity OBO for downstream scopes.

    Returns (obo_access_token, user_delegation_token).
    """
    _require_config([("AGENT_BLUEPRINT_CLIENT_ID", CONFIG.agent_blueprint_client_id)])
    user_assertion = await asyncio.to_thread(
        acquire_human_silent_token_sync,
        session,
        [CONFIG.agent_delegation_scope],
        "agent_obo",
    )
    agent_cca = await get_agent_id_msal_app()
    result = await asyncio.to_thread(
        agent_cca.acquire_token_on_behalf_of,
        user_assertion=user_assertion,
        scopes=scopes,
    )
    return parse_msal_response(result), user_assertion


# ---------------------------------------------------------------------------
# Microsoft OpenTelemetry & Agent 365 S2S Observability Setup
# ---------------------------------------------------------------------------


def init_observability() -> None:
    """Initialize Microsoft OpenTelemetry distro with Agent 365 S2S endpoint."""
    global _otel_initialized
    if _otel_initialized:
        return

    try:
        use_microsoft_opentelemetry(
            enable_a365=True,
            a365_token_resolver=lambda agent_id, tenant_id: asyncio.run(
                get_observability_token()
            ),
            a365_use_s2s_endpoint=True,
            a365_enable_observability_exporter=CONFIG.enable_a365_exporter,
            a365_cluster_category=CONFIG.a365_cluster_category,
            instrumentation_options={
                # Disable OpenAI and MAF instrumentations because they are enabled by default
                # and cause module-not-found errors when not installed.
                "openai_agents": {"enabled": False},
                "agent_framework": {"enabled": False},
            },
        )
        _otel_initialized = True
        logger.info(
            "Initialized Microsoft OpenTelemetry (a365_use_s2s_endpoint=True, exporter=%s, cluster=%s)",
            CONFIG.enable_a365_exporter,
            CONFIG.a365_cluster_category,
        )
    except Exception as exc:
        logger.warning("Microsoft OpenTelemetry initialization failed: %s", exc)


# ---------------------------------------------------------------------------
# World Data Random Record Picker (standalone function + LangChain @tool)
# ---------------------------------------------------------------------------


def pick_random_world_record(pg_user: str, access_token: str) -> dict[str, Any]:
    """
    Connect to Azure Database for PostgreSQL using an Entra ID access token as the password,
    query the current PostgreSQL user/session info, and pick a random record from the
    `world` database (`city` joined with `country`).
    """
    _require_config([("PG_HOST", CONFIG.pg_host), ("PG_DATABASE", CONFIG.pg_database)])
    if not pg_user:
        raise ValueError("PostgreSQL user / Entra role name is empty.")

    t0 = time.perf_counter()
    conn_kwargs: dict[str, Any] = {
        "host": CONFIG.pg_host,
        "port": CONFIG.pg_port,
        "dbname": CONFIG.pg_database,
        "user": pg_user,
        "password": access_token,
        "sslmode": CONFIG.pg_sslmode,
        "connect_timeout": 15,
    }
    with psycopg.connect(**conn_kwargs) as conn:
        with conn.cursor() as cur:
            cur.execute(PG_SESSION_INFO_SQL)
            sess_row = cur.fetchone()
            cur.execute(WORLD_RANDOM_RECORD_SQL)
            world_row = cur.fetchone()

    query_ms = round((time.perf_counter() - t0) * 1000, 1)

    session_info = {
        "requested_pg_user": pg_user,
        "current_user": sess_row[0] if sess_row else None,
        "session_user": sess_row[1] if sess_row else None,
        "database": sess_row[2] if sess_row else CONFIG.pg_database,
        "server_addr": sess_row[3] if sess_row else None,
        "server_version": sess_row[4] if sess_row else None,
    }
    record = (
        {
            "city": world_row[0],
            "country": world_row[1],
            "district": world_row[2],
            "population": int(world_row[3]) if world_row[3] is not None else 0,
        }
        if world_row
        else None
    )
    return {
        "session": session_info,
        "record": record,
        "query_ms": query_ms,
        "sql": WORLD_RANDOM_RECORD_SQL,
    }


def make_world_picker_tool(
    pg_user: str, access_token: str, capture: dict[str, Any]
):
    """Wrap `pick_random_world_record` as a LangChain `@tool` bound to the scenario's PG token."""

    @tool("pick_random_world_record")
    def pick_random_world_record_tool() -> str:
        """Query the PostgreSQL world database to retrieve the current database user/session and a random city/country record."""
        result = pick_random_world_record(pg_user=pg_user, access_token=access_token)
        capture["db_result"] = result
        return json.dumps(result, ensure_ascii=False)

    return pick_random_world_record_tool


def build_langchain_llm():
    """Instantiate Azure AI Foundry (UAMI), AzureChatOpenAI, or ChatOpenAI from environment configuration."""
    if CONFIG.foundry_project_endpoint and CONFIG.foundry_model:
        cred_kwargs: dict[str, Any] = {}
        if CONFIG.uami_client_id:
            cred_kwargs["client_id"] = CONFIG.uami_client_id
        return init_chat_model(
            f"azure_ai:{CONFIG.foundry_model}",
            project_endpoint=CONFIG.foundry_project_endpoint,
            credential=ManagedIdentityCredential(**cred_kwargs),
            temperature=0,
        )
    if CONFIG.azure_openai_endpoint and CONFIG.azure_openai_deployment:
        if CONFIG.azure_openai_use_uami:
            return AzureChatOpenAI(
                azure_endpoint=CONFIG.azure_openai_endpoint,
                azure_deployment=CONFIG.azure_openai_deployment,
                api_version=CONFIG.azure_openai_api_version,
                azure_ad_token_provider=lambda: get_uami_token_sync(
                    "https://cognitiveservices.azure.com/.default"
                ),
                temperature=0,
            )
        return AzureChatOpenAI(
            azure_endpoint=CONFIG.azure_openai_endpoint,
            azure_deployment=CONFIG.azure_openai_deployment,
            api_version=CONFIG.azure_openai_api_version,
            api_key=CONFIG.azure_openai_api_key,
            temperature=0,
        )
    if CONFIG.openai_api_key:
        return ChatOpenAI(
            model=CONFIG.openai_model,
            api_key=CONFIG.openai_api_key,
            temperature=0,
        )
    raise ValueError(
        "LLM not configured. Set FOUNDRY_PROJECT_ENDPOINT + FOUNDRY_MODEL, "
        "AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_DEPLOYMENT, or OPENAI_API_KEY."
    )


async def run_langchain_agent(
    scenario_id: int,
    scenario_label: str,
    pg_user: str,
    pg_access_token: str,
    baggage_fields: dict[str, str | None],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Run a LangChain agent with embedded instruction to invoke `pick_random_world_record`,
    wrapped in Microsoft Agent 365 `BaggageBuilder` and `InvokeAgentScope` for OpenTelemetry tracing.
    """
    capture: dict[str, Any] = {}
    picker_tool = make_world_picker_tool(pg_user, pg_access_token, capture)
    llm = build_langchain_llm()
    agent = create_lc_agent(model=llm, tools=[picker_tool])

    prompt = (
        f"You are executing AIDE Scenario {scenario_id} ({scenario_label}). "
        "Call the `pick_random_world_record` tool exactly once to query the PostgreSQL "
        "world database, then briefly report the active PostgreSQL `current_user` and "
        "the random city, country, district, and population returned."
    )

    session_id = f"aide-s{scenario_id}-{uuid.uuid4().hex[:8]}"
    baggage_applied: dict[str, str] = {k: v for k, v in baggage_fields.items() if v}

    async def _invoke() -> tuple[str, str | None]:
        res = await agent.ainvoke({"messages": [{"role": "user", "content": prompt}]})
        messages = res.get("messages", [])
        final_text = ""
        if messages:
            last = messages[-1]
            final_text = (
                getattr(last, "text", None)
                or (last.content if isinstance(last.content, str) else str(last.content))
            )
        span = trace.get_current_span()
        ctx = span.get_span_context() if span else None
        trace_id = f"{ctx.trace_id:032x}" if (ctx and ctx.is_valid) else None
        return final_text, trace_id

    builder = (
        BaggageBuilder()
        .tenant_id(baggage_fields.get("tenant_id"))
        .agent_blueprint_id(baggage_fields.get("agent_blueprint_id"))
        .agent_id(baggage_fields.get("agent_id"))
        .session_id(session_id)
    )
    if baggage_fields.get("agent_name"):
        builder.agent_name(baggage_fields["agent_name"])
    if baggage_fields.get("agentic_user_id"):
        builder.agentic_user_id(baggage_fields["agentic_user_id"])
    if baggage_fields.get("agentic_user_email"):
        builder.agentic_user_email(baggage_fields["agentic_user_email"])
    if baggage_fields.get("user_id"):
        builder.user_id(baggage_fields["user_id"])
    if baggage_fields.get("user_email"):
        builder.user_email(baggage_fields["user_email"])
    if baggage_fields.get("user_name"):
        builder.user_name(baggage_fields["user_name"])

    t0 = time.perf_counter()
    with builder.build():
        agent_details = AgentDetails(
            agent_id=CONFIG.agent_identity_client_id,
            agent_name=CONFIG.agent_name,
            agent_blueprint_id=CONFIG.agent_blueprint_client_id,
            tenant_id=CONFIG.tenant_id,
            agentic_user_id=baggage_fields.get("agentic_user_id"),
            agentic_user_email=baggage_fields.get("agentic_user_email"),
        )
        a365_req = A365Request(content=prompt, session_id=session_id)
        with InvokeAgentScope.start(
            request=a365_req,
            scope_details=InvokeAgentScopeDetails(),
            agent_details=agent_details,
        ) as scope:
            scope.record_input_messages([prompt])
            output_text, trace_id = await _invoke()
            scope.record_output_messages([output_text])
            active_span = trace.get_current_span()
            if active_span and active_span.get_span_context().is_valid:
                trace_id = f"{active_span.get_span_context().trace_id:032x}"

    agent_ms = round((time.perf_counter() - t0) * 1000, 1)

    db_result = capture.get("db_result")
    tool_invoked = db_result is not None
    if db_result is None:
        db_result = await asyncio.to_thread(
            pick_random_world_record, pg_user, pg_access_token
        )

    model_label = (
        f"Azure AI Foundry ({CONFIG.foundry_model})"
        if (CONFIG.foundry_project_endpoint and CONFIG.foundry_model)
        else (
            f"Azure OpenAI ({CONFIG.azure_openai_deployment})"
            if CONFIG.azure_openai_endpoint
            else f"OpenAI ({CONFIG.openai_model})"
        )
    )

    agent_result = {
        "ran": True,
        "model": model_label,
        "tool_invoked": tool_invoked,
        "output": output_text,
        "agent_ms": agent_ms,
        "session_id": session_id,
        "trace_id": trace_id,
        "baggage": baggage_applied,
        "otel_enabled": _otel_initialized,
        "observability_s2s": {
            "acquired": _otel_initialized and CONFIG.enable_a365_exporter,
            "scope": OBSERVABILITY_S2S_SCOPE,
        },
    }
    return db_result, agent_result


# ---------------------------------------------------------------------------
# Scenario Executors (1 through 5)
# ---------------------------------------------------------------------------


async def execute_scenario_1() -> dict[str, Any]:
    """Scenario 1: Client credential flow (UAMI -> PostgreSQL)."""
    hops: list[dict[str, Any]] = []
    _require_config(
        [("UAMI_CLIENT_ID", CONFIG.uami_client_id), ("UAMI_PG_USER", CONFIG.uami_pg_user)]
    )

    t0 = time.perf_counter()
    pg_token = await asyncio.to_thread(get_uami_token_sync, PG_APP_SCOPE)
    hops.append(
        {
            "id": "uami_to_pg_token",
            "label": "UAMI Managed Identity Token",
            "protocol": "IMDS / ManagedIdentityCredential",
            "scope": PG_APP_SCOPE,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    )

    t1 = time.perf_counter()
    db_result = await asyncio.to_thread(
        pick_random_world_record, CONFIG.uami_pg_user, pg_token
    )
    hops.append(
        {
            "id": "pg_query",
            "label": "PostgreSQL Query (World DB)",
            "protocol": "PG Wire + Entra Bearer",
            "pg_user": CONFIG.uami_pg_user,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t1) * 1000, 1),
        }
    )

    return {
        "scenario_id": 1,
        "scenario_name": "Client Credential Flow (UAMI)",
        "flow_type": "app-only",
        "scope": PG_APP_SCOPE,
        "hops": hops,
        "db_result": db_result,
        "agent_result": {"ran": False},
        "token": decode_jwt(pg_token),
    }


async def execute_scenario_2(session: UserSession) -> dict[str, Any]:
    """Scenario 2: Authorization code flow (Human user delegated via Client App + UAMI FIC)."""
    hops: list[dict[str, Any]] = []

    t0 = time.perf_counter()
    pg_token = await asyncio.to_thread(
        acquire_human_silent_token_sync,
        session,
        [PG_DELEGATED_SCOPE],
        "pg_delegated",
    )
    decoded = decode_jwt(pg_token)
    hops.append(
        {
            "id": "uami_fic",
            "label": "UAMI FIC Assertion for Client App",
            "protocol": "Federated Identity Credential",
            "scope": FIC_EXCHANGE_SCOPE,
            "status": "ok",
            "duration_ms": 0,
        }
    )
    hops.append(
        {
            "id": "auth_code_pg_token",
            "label": "Human Delegated PG Access Token",
            "protocol": "OAuth2 Auth Code + MSAL Cache",
            "scope": PG_DELEGATED_SCOPE,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    )

    human_upn = (
        decoded["payload"].get("upn")
        or decoded["payload"].get("preferred_username")
        or (session.user_info or {}).get("upn")
        or ""
    )
    if not human_upn:
        raise ValueError(
            "Unable to determine human user UPN from delegated access token."
        )

    t1 = time.perf_counter()
    db_result = await asyncio.to_thread(pick_random_world_record, human_upn, pg_token)
    hops.append(
        {
            "id": "pg_query",
            "label": "PostgreSQL Query (World DB)",
            "protocol": "PG Wire + Entra Bearer",
            "pg_user": human_upn,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t1) * 1000, 1),
        }
    )

    return {
        "scenario_id": 2,
        "scenario_name": "Authorization Code Flow (Human User Delegated)",
        "flow_type": "delegated",
        "scope": PG_DELEGATED_SCOPE,
        "hops": hops,
        "db_result": db_result,
        "agent_result": {"ran": False},
        "token": decoded,
    }


async def execute_scenario_3() -> dict[str, Any]:
    """Scenario 3: Agent identity flow (Blueprint FMI -> Agent Identity -> PG via LangChain)."""
    hops: list[dict[str, Any]] = []
    _require_config([("AGENT_IDENTITY_PG_USER", CONFIG.agent_identity_pg_user)])

    t0 = time.perf_counter()
    agent_cca = await get_agent_id_msal_app()
    hops.append(
        {
            "id": "uami_fic_blueprint",
            "label": "UAMI FIC -> Agent Blueprint Token (M365 Agents SDK)",
            "protocol": "get_agentic_application_token",
            "scope": FIC_EXCHANGE_SCOPE,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    )

    t1 = time.perf_counter()
    pg_result = await asyncio.to_thread(
        agent_cca.acquire_token_for_client,
        scopes=[PG_APP_SCOPE],
    )
    agent_pg_token = parse_msal_response(pg_result)
    hops.append(
        {
            "id": "agent_identity_pg_token",
            "label": "Agent Identity PG Access Token",
            "protocol": "MSAL acquire_token_for_client",
            "scope": PG_APP_SCOPE,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t1) * 1000, 1),
        }
    )

    hops.append(
        {
            "id": "a365_s2s_token",
            "label": "Agent 365 S2S Observability Resolver",
            "protocol": "get_observability_token (S2S)",
            "scope": OBSERVABILITY_S2S_SCOPE,
            "status": "ok" if (_otel_initialized and CONFIG.enable_a365_exporter) else "warn",
        }
    )

    baggage_fields = {
        "tenant_id": CONFIG.tenant_id,
        "agent_blueprint_id": CONFIG.agent_blueprint_client_id,
        "agent_id": CONFIG.agent_identity_client_id,
        "agent_name": CONFIG.agent_name,
    }
    t2 = time.perf_counter()
    db_result, agent_result = await run_langchain_agent(
        3,
        "Agent Identity Flow",
        CONFIG.agent_identity_pg_user,
        agent_pg_token,
        baggage_fields,
    )
    hops.append(
        {
            "id": "langchain_pg_query",
            "label": "LangChain Agent -> PostgreSQL Tool",
            "protocol": "LangChain @tool + A365 OTel",
            "pg_user": CONFIG.agent_identity_pg_user,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t2) * 1000, 1),
        }
    )

    return {
        "scenario_id": 3,
        "scenario_name": "Agent Identity Flow",
        "flow_type": "app-only",
        "scope": PG_APP_SCOPE,
        "hops": hops,
        "db_result": db_result,
        "agent_result": agent_result,
        "token": decode_jwt(agent_pg_token),
    }


async def execute_scenario_4() -> dict[str, Any]:
    """Scenario 4: Agent user flow via M365 Agents SDK `get_agentic_user_token`."""
    hops: list[dict[str, Any]] = []
    _require_config([("AGENT_USER_UPN", CONFIG.agent_user_upn)])

    t0 = time.perf_counter()
    agent_user_token = await get_agent_user_token([PG_DELEGATED_SCOPE])
    token_ms = round((time.perf_counter() - t0) * 1000, 1)

    hops.extend(
        [
            {
                "id": "uami_fic_blueprint",
                "label": "UAMI FIC -> Agent Blueprint Token",
                "protocol": "M365 Agents SDK",
                "scope": FIC_EXCHANGE_SCOPE,
                "status": "ok",
            },
            {
                "id": "agent_identity_exchange_token",
                "label": "Agent Identity Token Exchange Token",
                "protocol": "M365 Agents SDK",
                "scope": FIC_EXCHANGE_SCOPE,
                "status": "ok",
            },
            {
                "id": "agent_user_token",
                "label": "Agent User Impersonation Token",
                "protocol": "get_agentic_user_token",
                "scope": PG_DELEGATED_SCOPE,
                "status": "ok",
                "duration_ms": token_ms,
            },
            {
                "id": "a365_s2s_token",
                "label": "Agent 365 S2S Observability Resolver",
                "protocol": "get_observability_token (S2S)",
                "scope": OBSERVABILITY_S2S_SCOPE,
                "status": "ok" if (_otel_initialized and CONFIG.enable_a365_exporter) else "warn",
            },
        ]
    )

    decoded = decode_jwt(agent_user_token)
    pg_user = (
        CONFIG.agent_user_upn
        or decoded["payload"].get("upn")
        or decoded["payload"].get("preferred_username")
        or ""
    )
    agentic_user_id = CONFIG.agent_user_id or decoded["payload"].get("oid")

    baggage_fields = {
        "tenant_id": CONFIG.tenant_id,
        "agent_blueprint_id": CONFIG.agent_blueprint_client_id,
        "agent_id": CONFIG.agent_identity_client_id,
        "agent_name": CONFIG.agent_name,
        "agentic_user_id": agentic_user_id,
        "agentic_user_email": pg_user,
    }
    t1 = time.perf_counter()
    db_result, agent_result = await run_langchain_agent(
        4,
        "Agent User Flow",
        pg_user,
        agent_user_token,
        baggage_fields,
    )
    hops.append(
        {
            "id": "langchain_pg_query",
            "label": "LangChain Agent -> PostgreSQL Tool",
            "protocol": "LangChain @tool + A365 OTel",
            "pg_user": pg_user,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t1) * 1000, 1),
        }
    )

    return {
        "scenario_id": 4,
        "scenario_name": "Agent User Flow",
        "flow_type": "delegated",
        "scope": PG_DELEGATED_SCOPE,
        "hops": hops,
        "db_result": db_result,
        "agent_result": agent_result,
        "token": decoded,
    }


async def execute_scenario_5(session: UserSession) -> dict[str, Any]:
    """Scenario 5: Agent on-behalf-of (OBO) human user flow."""
    hops: list[dict[str, Any]] = []

    t0 = time.perf_counter()
    obo_pg_token, delegation_token = await get_obo_token(session, [PG_DELEGATED_SCOPE])
    obo_ms = round((time.perf_counter() - t0) * 1000, 1)

    hops.extend(
        [
            {
                "id": "human_agent_delegation",
                "label": "Human User Agent Delegation Token",
                "protocol": "Client App MSAL Cache",
                "scope": CONFIG.agent_delegation_scope,
                "status": "ok",
            },
            {
                "id": "uami_fic_blueprint",
                "label": "UAMI FIC -> Agent Blueprint Token",
                "protocol": "get_agentic_application_token",
                "scope": FIC_EXCHANGE_SCOPE,
                "status": "ok",
            },
            {
                "id": "agent_obo_pg_token",
                "label": "Human OBO PG Access Token",
                "protocol": "MSAL acquire_token_on_behalf_of",
                "scope": PG_DELEGATED_SCOPE,
                "status": "ok",
                "duration_ms": obo_ms,
            },
            {
                "id": "a365_s2s_token",
                "label": "Agent 365 S2S Observability Resolver",
                "protocol": "get_observability_token (S2S)",
                "scope": OBSERVABILITY_S2S_SCOPE,
                "status": "ok" if (_otel_initialized and CONFIG.enable_a365_exporter) else "warn",
            },
        ]
    )

    delegation_decoded = decode_jwt(delegation_token)
    obo_decoded = decode_jwt(obo_pg_token)
    del_payload = delegation_decoded["payload"]
    human_oid = del_payload.get("oid") or obo_decoded["payload"].get("oid")
    human_upn = (
        del_payload.get("upn")
        or del_payload.get("preferred_username")
        or obo_decoded["payload"].get("upn")
        or obo_decoded["payload"].get("preferred_username")
        or (session.user_info or {}).get("upn")
        or ""
    )
    human_name = (
        del_payload.get("name")
        or obo_decoded["payload"].get("name")
        or (session.user_info or {}).get("name")
    )
    if not human_upn:
        raise ValueError("Unable to determine human user UPN from OBO/delegation token.")

    baggage_fields = {
        "tenant_id": CONFIG.tenant_id,
        "agent_blueprint_id": CONFIG.agent_blueprint_client_id,
        "agent_id": CONFIG.agent_identity_client_id,
        "agent_name": CONFIG.agent_name,
        "user_id": human_oid,
        "user_email": human_upn,
        "user_name": human_name,
    }
    t1 = time.perf_counter()
    db_result, agent_result = await run_langchain_agent(
        5,
        "Agent OBO Human User Flow",
        human_upn,
        obo_pg_token,
        baggage_fields,
    )
    hops.append(
        {
            "id": "langchain_pg_query",
            "label": "LangChain Agent -> PostgreSQL Tool",
            "protocol": "LangChain @tool + A365 OTel",
            "pg_user": human_upn,
            "status": "ok",
            "duration_ms": round((time.perf_counter() - t1) * 1000, 1),
        }
    )

    return {
        "scenario_id": 5,
        "scenario_name": "Agent On-Behalf-Of (OBO) Human User Flow",
        "flow_type": "delegated",
        "scope": PG_DELEGATED_SCOPE,
        "hops": hops,
        "db_result": db_result,
        "agent_result": agent_result,
        "token": obo_decoded,
    }


# ---------------------------------------------------------------------------
# HTTP Handlers
# ---------------------------------------------------------------------------


async def handle_index(request: web.Request) -> web.StreamResponse:
    session, is_new = get_or_create_session(request)
    if not INDEX_HTML_PATH.exists():
        return web.Response(text="index.html not found", status=404)
    resp = web.FileResponse(INDEX_HTML_PATH)
    if is_new:
        attach_session_cookie(resp, session)
    return resp


async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "otel_initialized": _otel_initialized})


async def handle_config(request: web.Request) -> web.Response:
    session, is_new = get_or_create_session(request)
    payload = {
        "tenant_id": CONFIG.tenant_id,
        "uami_client_id": CONFIG.uami_client_id,
        "uami_pg_user": CONFIG.uami_pg_user,
        "client_app_id": CONFIG.client_app_id,
        "agent_blueprint_client_id": CONFIG.agent_blueprint_client_id,
        "agent_identity_client_id": CONFIG.agent_identity_client_id,
        "agent_identity_pg_user": CONFIG.agent_identity_pg_user,
        "agent_user_id": CONFIG.agent_user_id,
        "agent_user_upn": CONFIG.agent_user_upn,
        "agent_name": CONFIG.agent_name,
        "pg_host": CONFIG.pg_host,
        "pg_database": CONFIG.pg_database,
        "scopes": {
            "pg_app": PG_APP_SCOPE,
            "pg_delegated": PG_DELEGATED_SCOPE,
            "fic_exchange": FIC_EXCHANGE_SCOPE,
            "agent_delegation": CONFIG.agent_delegation_scope
            if CONFIG.agent_blueprint_client_id
            else "api://<agent-blueprint-client-id>/access_agent_as_user",
            "observability_s2s": OBSERVABILITY_S2S_SCOPE,
        },
        "llm_configured": CONFIG.llm_configured,
        "a365_exporter_enabled": CONFIG.enable_a365_exporter,
        "otel_initialized": _otel_initialized,
    }
    resp = web.json_response(payload)
    if is_new:
        attach_session_cookie(resp, session)
    return resp


async def handle_auth_me(request: web.Request) -> web.Response:
    session, is_new = get_or_create_session(request)
    resp = web.json_response(
        {
            "authenticated": session.user_info is not None,
            "user": session.user_info,
            "cached_modes": sorted(session.cached_modes),
        }
    )
    if is_new:
        attach_session_cookie(resp, session)
    return resp


async def handle_auth_login(request: web.Request) -> web.StreamResponse:
    """Start MSAL Authorization Code Flow in a popup window so SPA state is preserved."""
    session, _ = get_or_create_session(request)
    mode = request.query.get("mode", "pg_delegated")
    if mode == "agent_obo":
        _require_config([("AGENT_BLUEPRINT_CLIENT_ID", CONFIG.agent_blueprint_client_id)])
        scopes = [CONFIG.agent_delegation_scope]
    else:
        mode = "pg_delegated"
        scopes = [PG_DELEGATED_SCOPE]

    redirect_uri = resolve_redirect_uri(request)
    try:
        cca = await asyncio.to_thread(get_client_app_msal_app, session.token_cache)
        flow = await asyncio.to_thread(
            cca.initiate_auth_code_flow,
            scopes=scopes,
            redirect_uri=redirect_uri,
        )
    except Exception as exc:
        return web.Response(
            text=_popup_result_html(ok=False, error=str(exc)),
            content_type="text/html",
            status=400,
        )

    state = flow.get("state")
    if not state:
        return web.Response(
            text=_popup_result_html(
                ok=False, error="MSAL did not return a state parameter."
            ),
            content_type="text/html",
            status=500,
        )

    PENDING_AUTH_FLOWS[state] = {
        "flow": flow,
        "session_id": session.session_id,
        "mode": mode,
        "created_at": time.time(),
    }

    resp = web.HTTPFound(location=flow["auth_uri"])
    attach_session_cookie(resp, session)
    return resp


async def handle_auth_callback(request: web.Request) -> web.Response:
    """OAuth2 redirect URI callback for the Client App (supports both GET query and POST form_post)."""
    auth_response = dict(
        await request.post() if request.method == "POST" else request.query
    )
    state = auth_response.get("state", "")
    pending = PENDING_AUTH_FLOWS.pop(state, None)
    if not pending:
        return web.Response(
            text=_popup_result_html(
                ok=False,
                error="Invalid or expired auth state. Ensure ACA is pinned to 1 replica.",
            ),
            content_type="text/html",
            status=400,
        )

    session = SESSIONS.get(pending["session_id"])
    if session is None:
        return web.Response(
            text=_popup_result_html(
                ok=False, error="Session expired. Please retry sign-in."
            ),
            content_type="text/html",
            status=400,
        )

    try:
        cca = await asyncio.to_thread(get_client_app_msal_app, session.token_cache)
        result = await asyncio.to_thread(
            cca.acquire_token_by_auth_code_flow,
            pending["flow"],
            auth_response,
        )
        if "error" in result:
            err_msg = f"{result.get('error')}: {result.get('error_description', '')}"
            return web.Response(
                text=_popup_result_html(ok=False, error=err_msg),
                content_type="text/html",
                status=400,
            )

        id_claims = result.get("id_token_claims") or {}
        access_payload = (
            decode_jwt(result["access_token"])["payload"]
            if "access_token" in result
            else {}
        )
        session.user_info = {
            "name": id_claims.get("name") or access_payload.get("name") or "Signed-in User",
            "upn": id_claims.get("preferred_username")
            or id_claims.get("upn")
            or access_payload.get("upn")
            or access_payload.get("preferred_username")
            or "",
            "oid": id_claims.get("oid") or access_payload.get("oid") or "",
            "tid": id_claims.get("tid") or access_payload.get("tid") or CONFIG.tenant_id,
        }
        session.cached_modes.add(pending["mode"])

        resp = web.Response(
            text=_popup_result_html(
                ok=True,
                user=session.user_info,
                mode=pending["mode"],
            ),
            content_type="text/html",
        )
        attach_session_cookie(resp, session)
        return resp
    except Exception as exc:
        logger.exception("Auth callback failed")
        return web.Response(
            text=_popup_result_html(ok=False, error=str(exc)),
            content_type="text/html",
            status=500,
        )


def _popup_result_html(
    ok: bool,
    user: dict[str, Any] | None = None,
    mode: str | None = None,
    error: str | None = None,
) -> str:
    payload = json.dumps(
        {
            "type": "aide-auth-complete",
            "ok": ok,
            "user": user,
            "mode": mode,
            "error": error,
        }
    )
    msg = (
        "Authentication complete. You can close this window."
        if ok
        else f"Authentication failed: {error}"
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>AIDE Sign-In</title>
<style>
  body {{ background:#0d1117; color:#e6edf3; font-family:system-ui,sans-serif;
         display:flex; align-items:center; justify-content:center; height:100vh; margin:0; }}
  .box {{ background:#161b22; border:1px solid #30363d; border-radius:10px; padding:24px 28px; max-width:440px; text-align:center; }}
  .err {{ color:#f85149; }}
</style>
</head>
<body>
  <div class="box">
    <p class="{'' if ok else 'err'}">{msg}</p>
  </div>
  <script>
    (function() {{
      const payload = {payload};
      if (window.opener) {{
        window.opener.postMessage(payload, window.location.origin);
        if (payload.ok) {{ window.close(); }}
      }}
    }})();
  </script>
</body>
</html>"""


async def handle_auth_logout(request: web.Request) -> web.Response:
    session, _ = get_or_create_session(request)
    session.token_cache = msal.SerializableTokenCache()
    session.user_info = None
    session.cached_modes.clear()
    return web.json_response({"ok": True, "authenticated": False})


async def handle_execute_scenario(request: web.Request) -> web.Response:
    session, is_new = get_or_create_session(request)
    try:
        scenario_id = int(request.match_info["scenario_id"])
    except ValueError:
        return web.json_response({"error": "Invalid scenario_id"}, status=400)

    t0 = time.perf_counter()
    try:
        if scenario_id == 1:
            result = await execute_scenario_1()
        elif scenario_id == 2:
            result = await execute_scenario_2(session)
        elif scenario_id == 3:
            result = await execute_scenario_3()
        elif scenario_id == 4:
            result = await execute_scenario_4()
        elif scenario_id == 5:
            result = await execute_scenario_5(session)
        else:
            return web.json_response(
                {"error": f"Unknown scenario {scenario_id}. Expected 1-5."}, status=404
            )
    except LoginRequiredError as exc:
        resp = web.json_response(
            {
                "status": "login_required",
                "requires_login": True,
                "login_mode": exc.login_mode,
                "error": str(exc),
            },
            status=401,
        )
        if is_new:
            attach_session_cookie(resp, session)
        return resp
    except Exception as exc:
        logger.exception("Scenario %s execution failed", scenario_id)
        resp = web.json_response(
            {
                "status": "error",
                "scenario_id": scenario_id,
                "error": str(exc),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            },
            status=500,
        )
        if is_new:
            attach_session_cookie(resp, session)
        return resp

    result["status"] = "success"
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    resp = web.json_response(result)
    if is_new:
        attach_session_cookie(resp, session)
    return resp


# ---------------------------------------------------------------------------
# Application Factory & Entrypoint
# ---------------------------------------------------------------------------


def create_app() -> web.Application:
    init_observability()
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/config", handle_config)
    app.router.add_get("/api/auth/me", handle_auth_me)
    app.router.add_get("/api/auth/login", handle_auth_login)
    app.router.add_get("/auth/callback", handle_auth_callback)
    app.router.add_post("/auth/callback", handle_auth_callback)
    app.router.add_post("/api/auth/logout", handle_auth_logout)
    app.router.add_post("/api/scenarios/{scenario_id}/execute", handle_execute_scenario)
    return app


if __name__ == "__main__":
    web.run_app(
        create_app(),
        host=os.getenv("HOST", "0.0.0.0"),
        port=CONFIG.port,
    )
