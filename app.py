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
import secrets
import sys
import time
import uuid
from dataclasses import dataclass, field
from os import environ
from pathlib import Path
from typing import Any

import jwt
import msal
import psycopg
from aiohttp.web import (
    Application,
    FileResponse,
    HTTPFound,
    Request,
    Response,
    StreamResponse,
    json_response,
    run_app,
)
from azure.identity import ManagedIdentityCredential
from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain.tools import tool
from microsoft_agents.activity import load_configuration_from_env
from microsoft_agents.authentication.msal import MsalConnectionManager
from microsoft.opentelemetry import use_microsoft_opentelemetry
from microsoft.opentelemetry.a365.core import (
    AgentDetails,
    BaggageBuilder,
    InvokeAgentScope,
    InvokeAgentScopeDetails,
    Request as A365Request,
)
from opentelemetry import trace

# Initialize logging
logging.basicConfig(level=logging.INFO, handlers=[logging.StreamHandler(sys.stdout)])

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
    current_setting('application_name') AS application_name,
    current_user AS database_user,
    current_database() AS database,
    inet_server_addr()::text AS server_addr,
    version() AS server_version;
""".strip()


# ---------------------------------------------------------------------------
# Microsoft 365 Agents SDK Configuration & Connection Manager
# ---------------------------------------------------------------------------

agents_sdk_config = load_configuration_from_env(environ)
connection_manager = MsalConnectionManager(**agents_sdk_config)
token_provider = connection_manager.get_default_connection()

tenant_id = agents_sdk_config["CONNECTIONS"]["SERVICE_CONNECTION"]["SETTINGS"]["TENANTID"]
agent_blueprint_client_id = agents_sdk_config["CONNECTIONS"]["SERVICE_CONNECTION"]["SETTINGS"]["CLIENTID"]
agent_id = environ["AGENTIC_INSTANCE_ID"]
agent_user = environ["AGENTIC_USER_ID"]

authority = f"https://login.microsoftonline.com/{tenant_id}"
agent_delegation_scope = f"api://{agent_blueprint_client_id}/access_agent_as_user"
DELEGATED_MODE_SCOPES: dict[str, list[str]] = {
    "pg_delegated": [PG_DELEGATED_SCOPE],
    "agent_obo": [agent_delegation_scope],
}

# Global in-memory MSAL token cache for agentic app-only & OBO exchanges
msal_token_cache = msal.SerializableTokenCache()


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


def get_or_create_session(request: Request) -> tuple[UserSession, bool]:
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if sid and sid in SESSIONS:
        return SESSIONS[sid], False
    new_sid = secrets.token_urlsafe(32)
    sess = UserSession(session_id=new_sid)
    SESSIONS[new_sid] = sess
    return sess, True


def attach_session_cookie(response: StreamResponse, session: UserSession) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        session.session_id,
        httponly=True,
        samesite="Lax",
        path="/",
    )


# ---------------------------------------------------------------------------
# JWT Decoding & Validation Helpers
# ---------------------------------------------------------------------------


def parse_msal_response(msal_response: dict[str, Any] | None) -> str:
    if msal_response and "access_token" in msal_response:
        return str(msal_response["access_token"])
    raise RuntimeError(f"MSAL token acquisition failed: {msal_response}")


def decode_jwt(token: str) -> dict[str, Any]:
    """Decode JWT header and payload without signature verification for Token Explorer UI."""
    header = jwt.get_unverified_header(token)
    payload = jwt.decode(
        token,
        options={
            "verify_signature": False,
            "verify_exp": False,
            "verify_aud": False,
            "verify_iss": False,
        },
    )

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


# ---------------------------------------------------------------------------
# Token Acquisition Methods (Microsoft 365 Agents SDK + MSAL + Azure Identity)
# ---------------------------------------------------------------------------


def get_uami_token_sync(scope: str) -> str:
    """Scenario 1 / UAMI FIC: Acquire token directly from User-Assigned Managed Identity."""
    return ManagedIdentityCredential(client_id=environ["UAMI_CLIENT_ID"]).get_token(scope).token


def get_client_app_msal_app(
    token_cache: msal.TokenCache | None = None,
) -> msal.ConfidentialClientApplication:
    """Create Client App MSAL confidential client using UAMI FIC assertion (Scenarios 2 & 5)."""
    uami_token = get_uami_token_sync(FIC_EXCHANGE_SCOPE)
    return msal.ConfidentialClientApplication(
        client_id=environ["CLIENT_APP_ID"],
        client_credential={"client_assertion": lambda: uami_token},
        authority=authority,
        token_cache=token_cache if token_cache is not None else msal_token_cache,
    )


async def get_agent_id_msal_app() -> msal.ConfidentialClientApplication:
    """
    Create Agent Identity MSAL confidential client using the Agent Blueprint assertion
    acquired from Microsoft 365 Agents SDK (`token_provider.get_agentic_application_token`).
    Used for Scenario 3 (app-only PG), Scenario 5 (OBO), and Agent 365 S2S observability.
    """
    agentbp_token = await token_provider.get_agentic_application_token(
        tenant_id=tenant_id,
        agent_app_instance_id=agent_id,
    )
    return msal.ConfidentialClientApplication(
        client_id=agent_id,
        client_credential={"client_assertion": lambda: agentbp_token},
        authority=authority,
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
    return await token_provider.get_agentic_user_token(
        tenant_id=tenant_id,
        agent_app_instance_id=agent_id,
        agentic_user_id=agent_user,
        scopes=scopes,
    )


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


def _warm_other_delegated_modes_sync(
    cca: msal.ConfidentialClientApplication,
    session: UserSession,
    completed_mode: str,
) -> None:
    """Silently acquire and cache the other delegated mode(s) using the session's refresh token."""
    session.cached_modes = {completed_mode}
    account = _find_session_account(cca, session)
    if not account:
        return
    for mode_name, mode_scopes in DELEGATED_MODE_SCOPES.items():
        if mode_name == completed_mode:
            continue
        try:
            silent_result = cca.acquire_token_silent(mode_scopes, account=account)
            if silent_result and "access_token" in silent_result:
                session.cached_modes.add(mode_name)
        except Exception as exc:
            logging.warning(
                "Silent token warm-up for mode '%s' failed: %s", mode_name, exc
            )


def acquire_human_silent_token_sync(
    session: UserSession, scopes: list[str], login_mode: str
) -> str:
    """Acquire delegated human user token silently from the session's MSAL token cache."""
    cca = get_client_app_msal_app(token_cache=session.token_cache)
    account = _find_session_account(cca, session)
    if not account:
        session.cached_modes.discard(login_mode)
        raise LoginRequiredError(
            login_mode,
            "Human user sign-in is required for this delegated scenario. Please sign in first.",
        )
    result = cca.acquire_token_silent_with_error(scopes, account=account)
    if not result or "access_token" not in result:
        session.cached_modes.discard(login_mode)
        raise LoginRequiredError(
            login_mode,
            f"No cached token for scope '{scopes[0]}'. Please sign in to grant/refresh delegation.",
        )
    session.cached_modes.add(login_mode)
    return parse_msal_response(result)


async def get_obo_token(
    session: UserSession, scopes: list[str]
) -> tuple[str, str]:
    """
    Scenario 5: Acquire human user delegation token (`api://<blueprint>/access_agent_as_user`)
    from Client App MSAL cache, then exchange via Agent Identity OBO for downstream scopes.

    Returns (obo_access_token, user_delegation_token).
    """
    user_assertion = await asyncio.to_thread(
        acquire_human_silent_token_sync,
        session,
        [agent_delegation_scope],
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
# World Data Random Record Picker (standalone function + LangChain @tool)
# ---------------------------------------------------------------------------


def pick_random_world_record(
    pg_user: str, access_token: str, application_name: str | None = None
) -> dict[str, Any]:
    """
    Connect to Azure Database for PostgreSQL using an Entra ID access token as the password,
    query the current PostgreSQL user/session info, and pick a random record from the
    `world` database (`city` joined with `country`).
    """
    t0 = time.perf_counter()
    conn_kwargs: dict[str, Any] = {
        "host": environ["PG_HOST"],
        "port": int(environ["PG_PORT"]),
        "dbname": environ["PG_DATABASE"],
        "user": pg_user,
        "password": access_token,
        "sslmode": environ["PG_SSLMODE"],
        "connect_timeout": 15,
    }
    if application_name:
        conn_kwargs["application_name"] = application_name
    with psycopg.connect(**conn_kwargs) as conn:
        with conn.cursor() as cur:
            cur.execute(PG_SESSION_INFO_SQL)
            sess_row = cur.fetchone()
            cur.execute(WORLD_RANDOM_RECORD_SQL)
            world_row = cur.fetchone()

    query_ms = round((time.perf_counter() - t0) * 1000, 1)

    session_info = {
        "requested_pg_user": pg_user,
        "application_name": application_name or sess_row[0],
        "database_user": sess_row[1],
        "database": sess_row[2],
        "server_addr": sess_row[3],
        "server_version": sess_row[4],
    }
    record = {
        "city": world_row[0],
        "country": world_row[1],
        "district": world_row[2],
        "population": int(world_row[3]),
    }
    return {
        "session": session_info,
        "record": record,
        "query_ms": query_ms,
        "sql": WORLD_RANDOM_RECORD_SQL,
    }


def make_world_picker_tool(
    pg_user: str,
    access_token: str,
    capture: dict[str, Any],
    application_name: str | None = None,
):
    """Wrap `pick_random_world_record` as a LangChain `@tool` bound to the scenario's PG token."""

    @tool("pick_random_world_record")
    def pick_random_world_record_tool() -> str:
        """Query the PostgreSQL world database to retrieve the current database user/session and a random city/country record."""
        result = pick_random_world_record(
            pg_user=pg_user,
            access_token=access_token,
            application_name=application_name,
        )
        capture["db_result"] = result
        return json.dumps(result, ensure_ascii=False)

    return pick_random_world_record_tool


def get_agent(picker_tool):
    return create_agent(
        model=init_chat_model(
            f"azure_ai:{environ['FOUNDRY_MODEL']}",
            project_endpoint=environ["FOUNDRY_PROJECT_ENDPOINT"],
            credential=ManagedIdentityCredential(client_id=environ["UAMI_CLIENT_ID"]),
        ),
        tools=[picker_tool],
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
    picker_tool = make_world_picker_tool(
        pg_user,
        pg_access_token,
        capture,
        application_name=baggage_fields["agent_name"],
    )
    agent = get_agent(picker_tool)

    prompt = (
        f"You are executing AIDE Scenario {scenario_id} ({scenario_label}). "
        "Call the `pick_random_world_record` tool exactly once to query the PostgreSQL "
        "world database, then briefly report the active PostgreSQL `database_user` and "
        "the random city, country, district, and population returned."
    )

    session_id = f"aide-s{scenario_id}-{uuid.uuid4().hex[:8]}"
    baggage_applied: dict[str, str] = {k: v for k, v in baggage_fields.items() if v}

    async def _invoke() -> tuple[str, str | None]:
        res = await agent.ainvoke({"messages": [{"role": "user", "content": prompt}]})
        last = res["messages"][-1]
        final_text = last.text if hasattr(last, "text") else str(last.content)
        span = trace.get_current_span()
        ctx = span.get_span_context()
        trace_id = f"{ctx.trace_id:032x}" if ctx.is_valid else None
        return final_text, trace_id

    builder = (
        BaggageBuilder()
        .tenant_id(baggage_fields["tenant_id"])
        .agent_blueprint_id(baggage_fields["agent_blueprint_id"])
        .agent_id(baggage_fields["agent_id"])
        .agent_name(baggage_fields["agent_name"])
        .session_id(session_id)
    )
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
            agent_id=agent_id,
            agent_name=environ["AGENT_NAME"],
            agent_blueprint_id=agent_blueprint_client_id,
            tenant_id=tenant_id,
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
            active_ctx = trace.get_current_span().get_span_context()
            if active_ctx.is_valid:
                trace_id = f"{active_ctx.trace_id:032x}"

    agent_ms = round((time.perf_counter() - t0) * 1000, 1)
    db_result = capture["db_result"]

    agent_result = {
        "ran": True,
        "model": f"Azure AI Foundry ({environ['FOUNDRY_MODEL']})",
        "tool_invoked": True,
        "output": output_text,
        "agent_ms": agent_ms,
        "session_id": session_id,
        "trace_id": trace_id,
        "baggage": baggage_applied,
        "otel_enabled": True,
        "observability_s2s": {
            "acquired": True,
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
    uami_pg_user = environ["UAMI_PG_USER"]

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
        pick_random_world_record, uami_pg_user, pg_token, uami_pg_user
    )
    hops.append(
        {
            "id": "pg_query",
            "label": "PostgreSQL Query (World DB)",
            "protocol": "PG Wire + Entra Bearer",
            "pg_user": uami_pg_user,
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
        or decoded["payload"]["preferred_username"]
    )
    client_app_name = (
        environ.get("CLIENT_APP_NAME")
        or decoded["payload"].get("app_displayname")
        or environ["CLIENT_APP_ID"]
    )

    t1 = time.perf_counter()
    db_result = await asyncio.to_thread(
        pick_random_world_record, human_upn, pg_token, client_app_name
    )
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
    agent_identity_pg_user = environ["AGENT_IDENTITY_PG_USER"]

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
            "status": "ok",
        }
    )

    baggage_fields = {
        "tenant_id": tenant_id,
        "agent_blueprint_id": agent_blueprint_client_id,
        "agent_id": agent_id,
        "agent_name": environ["AGENT_NAME"],
    }
    t2 = time.perf_counter()
    db_result, agent_result = await run_langchain_agent(
        3,
        "Agent Identity Flow",
        agent_identity_pg_user,
        agent_pg_token,
        baggage_fields,
    )
    hops.append(
        {
            "id": "langchain_pg_query",
            "label": "LangChain Agent -> PostgreSQL Tool",
            "protocol": "LangChain @tool + A365 OTel",
            "pg_user": agent_identity_pg_user,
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
    pg_user = environ["AGENT_USER_UPN"]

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
                "status": "ok",
            },
        ]
    )

    decoded = decode_jwt(agent_user_token)
    baggage_fields = {
        "tenant_id": tenant_id,
        "agent_blueprint_id": agent_blueprint_client_id,
        "agent_id": agent_id,
        "agent_name": environ["AGENT_NAME"],
        "agentic_user_id": agent_user,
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
                "scope": agent_delegation_scope,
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
                "status": "ok",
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
        or obo_decoded["payload"]["preferred_username"]
    )
    human_name = del_payload.get("name") or obo_decoded["payload"].get("name")

    baggage_fields = {
        "tenant_id": tenant_id,
        "agent_blueprint_id": agent_blueprint_client_id,
        "agent_id": agent_id,
        "agent_name": environ["AGENT_NAME"],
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


async def handle_index(request: Request) -> StreamResponse:
    session, is_new = get_or_create_session(request)
    resp = FileResponse(INDEX_HTML_PATH)
    if is_new:
        attach_session_cookie(resp, session)
    return resp


async def handle_health(_request: Request) -> Response:
    return json_response({"status": "ok", "otel_initialized": True})


async def handle_config(request: Request) -> Response:
    session, is_new = get_or_create_session(request)
    payload = {
        "tenant_id": tenant_id,
        "uami_client_id": environ["UAMI_CLIENT_ID"],
        "uami_pg_user": environ["UAMI_PG_USER"],
        "client_app_id": environ["CLIENT_APP_ID"],
        "client_app_name": environ.get("CLIENT_APP_NAME"),
        "agent_blueprint_client_id": agent_blueprint_client_id,
        "agent_identity_client_id": agent_id,
        "agent_identity_pg_user": environ["AGENT_IDENTITY_PG_USER"],
        "agent_user_id": agent_user,
        "agent_user_upn": environ["AGENT_USER_UPN"],
        "agent_name": environ["AGENT_NAME"],
        "pg_host": environ["PG_HOST"],
        "pg_database": environ["PG_DATABASE"],
        "scopes": {
            "pg_app": PG_APP_SCOPE,
            "pg_delegated": PG_DELEGATED_SCOPE,
            "fic_exchange": FIC_EXCHANGE_SCOPE,
            "agent_delegation": agent_delegation_scope,
            "observability_s2s": OBSERVABILITY_S2S_SCOPE,
        },
        "llm_configured": True,
        "a365_exporter_enabled": True,
        "otel_initialized": True,
    }
    resp = json_response(payload)
    if is_new:
        attach_session_cookie(resp, session)
    return resp


async def handle_auth_me(request: Request) -> Response:
    session, is_new = get_or_create_session(request)
    resp = json_response(
        {
            "authenticated": session.user_info is not None,
            "user": session.user_info,
            "cached_modes": sorted(session.cached_modes),
        }
    )
    if is_new:
        attach_session_cookie(resp, session)
    return resp


async def handle_auth_login(request: Request) -> StreamResponse:
    """Start MSAL Authorization Code Flow in a popup window so SPA state is preserved."""
    session, _ = get_or_create_session(request)
    mode = request.query.get("mode", "pg_delegated")
    if mode not in DELEGATED_MODE_SCOPES:
        mode = "pg_delegated"
    scopes = DELEGATED_MODE_SCOPES[mode]

    cca = await asyncio.to_thread(get_client_app_msal_app, session.token_cache)
    flow = await asyncio.to_thread(
        cca.initiate_auth_code_flow,
        scopes=scopes,
        redirect_uri=environ["REDIRECT_URI"],
    )

    state = flow["state"]
    PENDING_AUTH_FLOWS[state] = {
        "flow": flow,
        "session_id": session.session_id,
        "mode": mode,
        "created_at": time.time(),
    }

    resp = HTTPFound(location=flow["auth_uri"])
    attach_session_cookie(resp, session)
    return resp


async def handle_auth_callback(request: Request) -> Response:
    """OAuth2 redirect URI callback for the Client App (supports both GET query and POST form_post)."""
    auth_response = dict(
        await request.post() if request.method == "POST" else request.query
    )
    pending = PENDING_AUTH_FLOWS.pop(auth_response["state"])
    session = SESSIONS[pending["session_id"]]

    cca = await asyncio.to_thread(get_client_app_msal_app, session.token_cache)
    result = await asyncio.to_thread(
        cca.acquire_token_by_auth_code_flow,
        pending["flow"],
        auth_response,
    )
    access_token = parse_msal_response(result)

    id_claims = result.get("id_token_claims") or {}
    access_payload = decode_jwt(access_token)["payload"]
    session.user_info = {
        "name": id_claims.get("name") or access_payload.get("name") or "Signed-in User",
        "upn": id_claims.get("preferred_username")
        or id_claims.get("upn")
        or access_payload.get("upn")
        or access_payload.get("preferred_username"),
        "oid": id_claims.get("oid") or access_payload.get("oid"),
        "tid": id_claims.get("tid") or access_payload.get("tid") or tenant_id,
    }
    await asyncio.to_thread(
        _warm_other_delegated_modes_sync, cca, session, pending["mode"]
    )

    resp = Response(
        text=_popup_result_html(
            ok=True,
            user=session.user_info,
            mode=pending["mode"],
        ),
        content_type="text/html",
    )
    attach_session_cookie(resp, session)
    return resp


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


async def handle_auth_logout(request: Request) -> Response:
    session, _ = get_or_create_session(request)
    session.token_cache = msal.SerializableTokenCache()
    session.user_info = None
    session.cached_modes.clear()
    return json_response({"ok": True, "authenticated": False})


async def handle_execute_scenario(request: Request) -> Response:
    session, is_new = get_or_create_session(request)
    scenario_id = int(request.match_info["scenario_id"])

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
            return json_response(
                {"error": f"Unknown scenario {scenario_id}. Expected 1-5."}, status=404
            )
    except LoginRequiredError as exc:
        resp = json_response(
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
        resp = json_response(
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
    resp = json_response(result)
    if is_new:
        attach_session_cookie(resp, session)
    return resp


# ---------------------------------------------------------------------------
# Application Factory & Entrypoint
# ---------------------------------------------------------------------------


def create_app() -> Application:
    app = Application()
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


def main() -> None:
    use_microsoft_opentelemetry(
        enable_a365=True,
        a365_token_resolver=lambda _aid, _tid: asyncio.run(get_observability_token()),
        a365_use_s2s_endpoint=True,
        a365_enable_observability_exporter=True,
        instrumentation_options={
            # Disable OpenAI and MAF instrumentations because they are enabled by default and causes module not found errors since they are not installed.
            "openai_agents": {"enabled": False},
            "agent_framework": {"enabled": False},
        },
    )

    app = create_app()
    host = environ.get("HOST", "0.0.0.0")
    port = int(environ.get("PORT", "8080"))
    run_app(app, host=host, port=port)


if __name__ == "__main__":
    main()
