import base64
import hashlib
import logging
import os
import re
import secrets
from datetime import datetime
from typing import Iterator, List, Optional, Tuple
import json
from contextlib import asynccontextmanager
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import (Depends, FastAPI, File, Header, HTTPException, Query,
                     Request, UploadFile)
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import bindparam, create_engine, text, event
from sqlalchemy.engine import Engine, URL
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.exc import IntegrityError

import osticket_client
from models import (AttachmentResponse, CloseResponse, CreatedEventCreate, CreatedEventResponse, DepartmentResponse, LastUpdateResponse, TeamResponse,
                    HealthResponse, MessageCreate, MessageResponse, NoteCreate, NoteResponse, PaginatedTicketResponse, StatusResponse,
                    TicketCreate, TicketCreateResponse, TopicResponse, UserCreate, UserResponse, PaginatedUserResponse, TicketItem, MessagesResponse,
                    StatusUpdateRequest, DepartmentUpdateRequest, TeamUpdateRequest, MessageUpdateRequest,
                    UpdateResponse, AttachmentsResponse)
from utils import build_pagination_urls, CommaSeparatedInts

logger = logging.getLogger(__name__)

MAX_UPLOAD_MB: int = 10
MAX_UPLOAD_BYTES: int = MAX_UPLOAD_MB * 1024 * 1024

engine: Optional[Engine] = None
_supports_json_functions: Optional[bool] = None

DEFAULT_TABLE_PREFIX = "ost_"
TABLE_PREFIX: str = DEFAULT_TABLE_PREFIX
_TABLE_PREFIX_RE = re.compile(r"[A-Za-z0-9_]+")
_CANONICAL_PREFIX_RE = re.compile(r"\bost_")


def _resolve_table_prefix(value: Optional[str]) -> str:
    """
    The osTicket table prefix (osTicket's own TABLE_PREFIX in ost-config.php).

    Unset or blank falls back to `ost_`. The prefix is interpolated into SQL as part of
    table names, which cannot be bound parameters, so anything but letters, digits and
    underscores is rejected outright.
    """
    prefix = (value or "").strip() or DEFAULT_TABLE_PREFIX
    if not _TABLE_PREFIX_RE.fullmatch(prefix):
        raise ValueError("TABLE_PREFIX may only contain letters, digits and underscores.")
    return prefix


def _sql(query: str) -> TextClause:
    """
    Builds a SQLAlchemy text() clause, rewriting the canonical `ost_` table prefix used
    throughout this module's SQL to the configured TABLE_PREFIX. Always use this instead
    of text() for queries that touch osTicket tables.
    """
    if TABLE_PREFIX != DEFAULT_TABLE_PREFIX:
        query = _CANONICAL_PREFIX_RE.sub(lambda _: TABLE_PREFIX, query)
    return text(query)


def _get_engine() -> Engine:
    if engine is None:
        raise RuntimeError("Database engine is not initialized.")
    return engine


def _server_supports_json_functions(version_string: str) -> bool:
    """
    Whether the connected server supports JSON_EXTRACT/JSON_UNQUOTE, used to
    unwrap JSON-encoded custom field values when filtering GET /tickets.

    MariaDB added these functions in 10.2; MySQL in 5.7.8. Older MariaDB
    builds report a "5.5.5-10.11.5-MariaDB..." compatibility-prefixed
    version string, where the real version follows the "5.5.5-" prefix.
    """
    is_mariadb = "MariaDB" in version_string
    version_part = version_string.split("-MariaDB")[0] if is_mariadb else version_string.split("-")[0]
    if is_mariadb and version_part.startswith("5.5.5-"):
        version_part = version_part[len("5.5.5-"):]
    try:
        numeric_version = tuple(int(p) for p in version_part.split(".")[:3])
    except ValueError:
        return True  # Unrecognized format — assume a modern server rather than degrading filters.
    return numeric_version >= ((10, 2) if is_mariadb else (5, 7, 8))


def _json_functions_supported(conn) -> bool:
    """Lazily detects and caches JSON function support for the connected server."""
    global _supports_json_functions
    if _supports_json_functions is None:
        server_version = conn.execute(_sql("SELECT VERSION()")).scalar_one()
        _supports_json_functions = _server_supports_json_functions(server_version)
    return _supports_json_functions


def _get_status_id(conn, state: str) -> int:
    status_id = conn.execute(
        _sql("SELECT id FROM ost_ticket_status WHERE state = :state LIMIT 1"),
        {"state": state}
    ).scalar_one_or_none()
    if not status_id:
        raise HTTPException(status_code=500, detail=f"No '{state}' status configured in osTicket.")
    return status_id


def _parse_custom_field_value(raw_value):
    """
    Parses a custom field's raw stored value, unwrapping JSON-encoded choice
    fields (e.g. dropdowns stored as {"14": "Value"}) to their user-friendly value.
    """
    try:
        parsed_val = json.loads(raw_value)
    except (json.JSONDecodeError, TypeError):
        return raw_value
    if isinstance(parsed_val, dict) and parsed_val:
        return next(iter(parsed_val.values()))
    return parsed_val


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """
    Manages the application's lifespan events.

    On startup, it loads environment variables, establishes a database connection pool,
    and sets up an event listener to ensure all new connections use UTF-8.
    On shutdown, it disposes of the database connection pool.
    """
    # This code runs on startup
    global engine, MAX_UPLOAD_MB, MAX_UPLOAD_BYTES, TABLE_PREFIX

    MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "10"))
    MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

    TABLE_PREFIX = _resolve_table_prefix(os.getenv("TABLE_PREFIX"))

    db_user = os.getenv("DB_USER")
    db_password = os.getenv("DB_PASSWORD")
    db_host = os.getenv("DB_HOST")
    db_name = os.getenv("DB_NAME")
    db_port = os.getenv("DB_PORT", "3306")

    if not all([db_user, db_password, db_host, db_name]):
        raise ValueError("Database environment variables are not fully set.")

    db_url = URL.create(
        drivername="mysql+mysqldb",
        username=db_user,
        password=db_password,
        host=db_host,
        port=int(db_port),
        database=db_name,
        query={"charset": "utf8mb4"},
    )
    engine = create_engine(db_url, pool_pre_ping=True)

    # This event listener ensures that every connection uses the correct UTF-8 encoding and collation.
    # This is crucial for correctly handling special characters like 'é' in searches.
    @event.listens_for(engine, "connect")
    def connect(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("SET NAMES 'utf8mb4' COLLATE 'utf8mb4_unicode_ci'")
        cursor.close()

    osticket_client.init(
        base_url=os.getenv("OSTICKET_BASE_URL"),
        secret_salt=os.getenv("OSTICKET_SECRET_SALT"),
        staff_username=os.getenv("OSTICKET_STAFF_USERNAME"),
        staff_password=os.getenv("OSTICKET_STAFF_PASSWORD"),
    )

    yield
    # This code runs on shutdown
    engine.dispose()


# --- SECURITY (Dependency Injection) ---
async def verify_token(x_api_key: str = Header(...)):
    """
    Verify an API key provided in the `X-API-Key` header.

    This security dependency checks the key against the `ost_api_key` table for:
    - Existence
    - Active status (`isactive` flag)

    Raises an HTTPException with status 401 or 403 if validation fails.
    """
    with _get_engine().connect() as conn:
        query = _sql("SELECT `id`, `apikey`, `isactive` FROM `ost_api_key` WHERE `apikey` = :apikey")
        result = conn.execute(query, {"apikey": x_api_key}).mappings().first()

        if not result:
            raise HTTPException(status_code=401, detail="Invalid API Key")

        if not result["isactive"]:
            raise HTTPException(status_code=403, detail="API Key is not active")

app = FastAPI(
    title="osTicket Ultimate Python API", version="0.17.0-dev", lifespan=lifespan
)


# --- HEALTH CHECK ---
@app.get("/health", tags=["Health Check"], response_model=HealthResponse)
def health_check():
    """
    Checks the health of the API and its database connection.

    Always returns HTTP 200, even when the database is unreachable: the
    process itself is fine in that case, and this endpoint doubles as Cloud
    Run's Startup probe. A non-2xx status here makes Cloud Run treat a
    database outage as "this container is broken" and refuse to start/route
    traffic to it - restarting the container won't fix an external database
    outage. Check the `database` field in the body for the real status; the
    underlying error, if any, goes to the logs rather than the response body
    since this endpoint requires no authentication.
    """
    try:
        with _get_engine().connect() as conn:
            conn.execute(_sql("SELECT 1"))
        return {"status": "ok", "database": "ok"}
    except Exception as e:
        logger.warning("Health check: database unreachable: %s", e)
        return {"status": "degraded", "database": "error"}


# --- AUXILIARY LISTING ENDPOINTS ---

# osTicket's Topic::FLAG_ACTIVE bit in ost_help_topic.flags
TOPIC_FLAG_ACTIVE = 0x0002


def _help_topic_has_isactive(conn) -> bool:
    """
    Older osTicket schemas track topic status in `ost_help_topic.isactive`; newer ones dropped
    that column and use the FLAG_ACTIVE bit in `flags` instead.
    """
    return conn.execute(_sql("SHOW COLUMNS FROM ost_help_topic LIKE 'isactive'")).first() is not None


@app.get("/topics", dependencies=[Depends(verify_token)], tags=["Listings"], response_model=List[TopicResponse])
def list_help_topics():
    """Lists active Help Topics (e.g., General Support, Sales)."""
    with _get_engine().connect() as conn:
        if _help_topic_has_isactive(conn):
            active_clause = "isactive = 1"
        else:
            active_clause = f"(flags & {TOPIC_FLAG_ACTIVE}) != 0"
        query = _sql(f"SELECT topic_id, topic, ispublic FROM ost_help_topic WHERE {active_clause} ORDER BY topic ASC")
        results = conn.execute(query).mappings().all()
        return [dict(row) for row in results]


@app.get("/departments", dependencies=[Depends(verify_token)], tags=["Listings"],
         response_model=List[DepartmentResponse])
def list_departments():
    """Lists available Departments (e.g., Support, Finance)."""
    with _get_engine().connect() as conn:
        query = _sql("SELECT id, name FROM ost_department ORDER BY name ASC")
        results = conn.execute(query).mappings().all()
        return [dict(row) for row in results]


@app.get("/teams", dependencies=[Depends(verify_token)], tags=["Listings"],
         response_model=List[TeamResponse])
def list_teams():
    """Lists available Teams."""
    with _get_engine().connect() as conn:
        query = _sql("SELECT team_id, name FROM ost_team ORDER BY name ASC")
        results = conn.execute(query).mappings().all()
        return [dict(row) for row in results]


@app.get("/statuses", dependencies=[Depends(verify_token)], tags=["Listings"], response_model=List[StatusResponse])
def list_statuses():
    """Lists ticket Statuses (e.g., Open, Closed, Resolved)."""
    with _get_engine().connect() as conn:
        query = _sql("SELECT id, name, state FROM ost_ticket_status ORDER BY sort ASC")
        results = conn.execute(query).mappings().all()
        return [dict(row) for row in results]


# --- USERS ---

@app.get("/users", response_model=PaginatedUserResponse, dependencies=[Depends(verify_token)], tags=["Users"])
def list_users(
        request: Request,
        email: Optional[str] = None,
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
):
    """
    Retrieve a paginated list of users.

    This endpoint allows you to list all users in the system and provides
    pagination controls. You can also filter the results by email address.

    - **email**: Filter users by a specific email address.
    - **limit**: The maximum number of users to return in a single page.
    - **offset**: The number of users to skip before starting to collect the results.
    """
    with _get_engine().connect() as conn:
        where_clauses = []
        params = {}
        if email:
            where_clauses.append("ue.address = :email")
            params["email"] = email

        where_clause = " AND ".join(where_clauses)
        if where_clause:
            where_clause = "WHERE " + where_clause

        count_sql = f"""
            SELECT COUNT(u.id)
            FROM ost_user u
            LEFT JOIN ost_user_email ue ON u.id = ue.user_id
            {where_clause}
        """
        total_records = conn.execute(_sql(count_sql), params).scalar_one()

        params["limit"] = limit
        params["offset"] = offset
        data_sql = f"""
            SELECT u.id, u.name, ue.address as email, u.created, u.updated
            FROM ost_user u
            LEFT JOIN ost_user_email ue ON u.id = ue.user_id
            {where_clause}
            ORDER BY u.created DESC, u.id DESC
            LIMIT :limit OFFSET :offset
        """
        results = conn.execute(_sql(data_sql), params).mappings().all()

        next_url, prev_url = build_pagination_urls(request, limit, offset, total_records)

        return {
            "total": total_records,
            "limit": limit,
            "offset": offset,
            "next": next_url,
            "previous": prev_url,
            "items": [dict(r) for r in results]
        }


@app.get("/users/{user_id}", response_model=UserResponse, dependencies=[Depends(verify_token)], tags=["Users"])
def get_user(user_id: int):
    """
    Retrieve a single user by their unique ID.

    Provides detailed information for a specific user. Returns a 404 error if the user cannot be found.
    """
    with _get_engine().connect() as conn:
        query = """
                SELECT u.id, u.name, ue.address as email, u.created, u.updated
                FROM ost_user u
                         LEFT JOIN ost_user_email ue ON u.id = ue.user_id
                WHERE u.id = :user_id
                """
        result = conn.execute(_sql(query), {"user_id": user_id}).mappings().first()
        if not result:
            raise HTTPException(status_code=404, detail="User not found")
        return dict(result)


@app.post("/users", response_model=UserResponse, dependencies=[Depends(verify_token)], tags=["Users"])
def create_user(user: UserCreate):
    """
    Create a new osTicket user (end user / requester) with a single email address.

    Returns `409` if the email address already belongs to a user; the existing user's id
    is included in the error detail. Look users up first with `GET /users?email=...`.
    """
    email = user.email.strip()
    name = user.name.strip()
    try:
        with _get_engine().begin() as conn:
            existing = conn.execute(_sql("SELECT user_id FROM ost_user_email WHERE address = :email"),
                                    {"email": email}).scalar_one_or_none()
            if existing is not None:
                raise HTTPException(status_code=409,
                                    detail={"message": "A user with this email already exists.",
                                            "user_id": existing})

            user_id = conn.execute(_sql("""
                INSERT INTO ost_user (org_id, default_email_id, status, name, created, updated)
                VALUES (0, 0, 0, :name, NOW(), NOW())
                """), {"name": name}).lastrowid
            email_id = conn.execute(_sql("INSERT INTO ost_user_email (user_id, flags, address) VALUES (:uid, 0, :email)"),
                                    {"uid": user_id, "email": email}).lastrowid
            conn.execute(_sql("UPDATE ost_user SET default_email_id = :eid WHERE id = :uid"),
                         {"eid": email_id, "uid": user_id})

            row = conn.execute(_sql("""
                SELECT u.id, u.name, ue.address AS email, u.created, u.updated
                FROM ost_user u JOIN ost_user_email ue ON ue.id = u.default_email_id
                WHERE u.id = :uid
                """), {"uid": user_id}).mappings().one()
            return dict(row)
    except HTTPException:
        raise
    except IntegrityError as e:
        # Lost a race with a concurrent request for the same address (unique key on address).
        raise HTTPException(status_code=409, detail={"message": "A user with this email already exists."}) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail="An internal error occurred while creating the user.") from e


# --- TICKETS ---

def _build_ticket_filters(conn, request: Request, known_params: set, status_id, topic_id, dept_id, email,
                          updated_after, updated_before):
    """
    Builds the WHERE clauses, bound params and custom field joins shared by GET /tickets and
    GET /tickets/export. Query params not in `known_params` are treated as custom field filters.
    """
    where_clauses = []
    params = {}
    if status_id:
        where_clauses.append("t.status_id IN :status_ids")
        params["status_ids"] = tuple(status_id)
    if topic_id:
        where_clauses.append("t.topic_id IN :topic_ids")
        params["topic_ids"] = tuple(topic_id)
    if dept_id:
        where_clauses.append("t.dept_id IN :dept_ids")
        params["dept_ids"] = tuple(dept_id)
    if email:
        where_clauses.append("ue.address = :email")
        params["email"] = email
    if updated_after:
        where_clauses.append("t.updated >= :updated_after")
        params["updated_after"] = updated_after
    if updated_before:
        where_clauses.append("t.updated <= :updated_before")
        params["updated_before"] = updated_before

    # --- Custom Fields Filtering ---
    custom_field_joins = ""
    custom_field_params = {}

    # Identify custom field filters from the query parameters
    custom_field_keys = [k for k in request.query_params.keys() if k not in known_params]
    supports_json = _json_functions_supported(conn) if custom_field_keys else True

    # Dynamically build joins and where clauses for each custom field
    for i, field_name in enumerate(custom_field_keys):
        join_alias_fe = f"fe{i}"
        join_alias_fev = f"fev{i}"
        join_alias_ff = f"ff{i}"
        param_name_field = f"cf_name_{i}"

        custom_field_joins += f"""
            JOIN ost_form_entry {join_alias_fe} ON ({join_alias_fe}.object_id = t.ticket_id AND {join_alias_fe}.object_type = 'T')
            JOIN ost_form_entry_values {join_alias_fev} ON {join_alias_fev}.entry_id = {join_alias_fe}.id
            JOIN ost_form_field {join_alias_ff} ON {join_alias_ff}.id = {join_alias_fev}.field_id
        """

        # Handle multiple values for a single custom field (e.g., ?EFR=Value1,Value2 or ?EFR=Value1&EFR=Value2)
        search_values = request.query_params.getlist(field_name)
        flat_values = [item for sublist in [v.split(',') for v in search_values] for item in sublist if item.strip()]

        # Create a list of LIKE conditions for each value to handle JSON-encoded fields
        like_conditions = []
        for j, value in enumerate(flat_values):
            param_name_val = f"cf_val_{i}_{j}"
            if supports_json:
                # This condition intelligently handles both plain text and JSON-encoded choice fields.
                # 1. It tries to extract the value from a JSON object (e.g., {"14":"Médis"}) and unescapes it.
                # 2. If the field is not a JSON object, the COALESCE falls back to the raw value.
                # 3. This ensures a clean, direct comparison against the user's search term.
                like_conditions.append(f"COALESCE(JSON_UNQUOTE(JSON_EXTRACT(JSON_EXTRACT({join_alias_fev}.value, '$.*'), '$[0]')), {join_alias_fev}.value) LIKE :{param_name_val}")
            else:
                # Older servers (MariaDB < 10.2, MySQL < 5.7.8) lack JSON_EXTRACT/JSON_UNQUOTE.
                # Fall back to matching the raw stored value directly.
                like_conditions.append(f"{join_alias_fev}.value LIKE :{param_name_val}")
            custom_field_params[param_name_val] = f"%{value}%"

        # Combine the LIKE conditions with OR
        combined_likes = " OR ".join(like_conditions)

        where_clauses.append(
            f"""(
                {join_alias_ff}.name = :{param_name_field} AND ({combined_likes})
            )"""
        )
        custom_field_params[param_name_field] = field_name

    params.update(custom_field_params)

    return where_clauses, params, custom_field_joins


def _attach_custom_fields(conn, items: List[dict]):
    """Adds each ticket's custom form fields to its item, as a `custom_fields` dict."""
    ticket_ids = list({item['ticket_id'] for item in items})
    if not ticket_ids:
        return
    custom_fields_query = _sql("""
        SELECT
            fe.object_id as ticket_id,
            ff.name,
            fev.value
        FROM
            ost_form_entry fe
        JOIN
            ost_form_entry_values fev ON fe.id = fev.entry_id
        JOIN
            ost_form_field ff ON fev.field_id = ff.id
        WHERE
            fe.object_id IN :ticket_ids
            AND fe.object_type = 'T'
    """)
    custom_fields_results = conn.execute(custom_fields_query, {"ticket_ids": tuple(ticket_ids)}).mappings().all()

    # Organize custom fields by ticket_id
    custom_fields_map = {tid: {} for tid in ticket_ids}
    for cf in custom_fields_results:
        custom_fields_map[cf['ticket_id']][cf['name']] = _parse_custom_field_value(cf['value'])

    # Attach the custom fields to the corresponding ticket items
    for item in items:
        item['custom_fields'] = custom_fields_map.get(item['ticket_id'], {})


@app.get("/tickets", response_model=PaginatedTicketResponse, dependencies=[Depends(verify_token)],
         tags=["Tickets"])
def list_tickets(
        request: Request,
        status_id: Optional[List[int]] = Depends(CommaSeparatedInts("status_id")),
        topic_id: Optional[List[int]] = Depends(CommaSeparatedInts("topic_id")),
        dept_id: Optional[List[int]] = Depends(CommaSeparatedInts("dept_id")),
        email: Optional[str] = None,
        updated_after: Optional[datetime] = Query(None, description="Filter tickets updated after this date (YYYY-MM-DDTHH:MM:SS)."),
        updated_before: Optional[datetime] = Query(None, description="Filter tickets updated before this date (YYYY-MM-DDTHH:MM:SS)."),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
):
    """
    Retrieve a paginated list of tickets with powerful filtering capabilities.

    This endpoint allows you to search for tickets based on standard fields like status,
    topic, and department, as well as any custom form fields defined in osTicket.

    - **Standard Filters**: `status_id`, `topic_id`, `dept_id`, and `email`. These can accept
      a single ID or a comma-separated list of IDs for multi-value filtering. `updated_after` and `updated_before`
      can be used to filter by the last update timestamp.
    - **Custom Field Filters**: Any other query parameter is treated as a custom field filter.
      For example, `?order_id=123` will search for tickets where the custom field named
      `order_id` has the value `123`. Custom fields also support multi-value searches
      (e.g., `?EFR=Value1,Value2`).
    - **Pagination**: Use `limit` and `offset` to control the result set size and navigate
      through pages.

    The response includes the list of tickets, pagination details, and any associated custom fields for each ticket.
    """
    with _get_engine().connect() as conn:
        where_clauses, params, custom_field_joins = _build_ticket_filters(
            conn, request,
            {'status_id', 'topic_id', 'dept_id', 'email', 'updated_after', 'updated_before', 'limit', 'offset'},
            status_id, topic_id, dept_id, email, updated_after, updated_before,
        )

        # --- Finalize WHERE clause after all filters are added ---
        where_clause = " AND ".join(where_clauses)
        if where_clause:
            where_clause = "WHERE " + where_clause

        count_sql = f"""
            SELECT COUNT(t.ticket_id)
            FROM ost_ticket t
            JOIN ost_user u ON t.user_id = u.id
            LEFT JOIN ost_user_email ue ON u.id = ue.user_id
            {custom_field_joins}
            {where_clause}
        """

        total_records = conn.execute(_sql(count_sql), params).scalar_one()

        # Deferred join: the inner query applies the filters and picks only the
        # requested page of (ticket, email) rows, so the display joins - notably
        # the first-message lookup and its TEXT body - run for `limit` rows only.
        # Joining them before the LIMIT made MariaDB build and filesort every
        # matching ticket, which took about a minute on large databases.
        # The inner query keeps the original joins (and so its row multiplicity),
        # and the outer query rejoins each row's own email via ue.id.
        #
        # STRAIGHT_JOIN makes ost_ticket the driving table so the page is read
        # straight off the `created` index and the scan stops after `limit` rows.
        # Without it, older optimizers (MariaDB 5.5) start from ost_user and
        # filesort every ticket (seconds on 235k tickets vs 0.02s). The `email`
        # filter is the exception: it is most selective via the unique
        # ost_user_email.address key, so the optimizer keeps choosing the order.
        page_join_hint = "" if email else "STRAIGHT_JOIN"
        data_sql = f"""
            SELECT t.ticket_id,
                   t.number, 
                   t.created, 
                   t.status_id, 
                   s.name as status_name, 
                   t.topic_id, 
                   ht.topic as topic_name, 
                   t.dept_id, 
                   d.name as dept_name, 
                   t.updated,
                   t.user_id, 
                   u.name as user_name, 
                   ue.address as user_email, 
                   t.team_id, 
                   team.name as team_name,
                   te.title   as subject,
                   te.body    as message
            FROM (
                SELECT {page_join_hint} t.ticket_id, ue.id as user_email_id, t.created
                FROM ost_ticket t
                JOIN ost_ticket_status s ON t.status_id = s.id
                JOIN ost_user u ON t.user_id = u.id
                LEFT JOIN ost_user_email ue ON u.id = ue.user_id
                {custom_field_joins}
                {where_clause}
                ORDER BY t.created DESC, t.ticket_id DESC
                LIMIT :limit OFFSET :offset
            ) page
            JOIN ost_ticket t ON t.ticket_id = page.ticket_id
            JOIN ost_ticket_status s ON t.status_id = s.id
            JOIN ost_user u ON t.user_id = u.id
            LEFT JOIN ost_user_email ue ON ue.id = page.user_email_id
            LEFT JOIN ost_help_topic ht ON t.topic_id = ht.topic_id
            LEFT JOIN ost_department d ON t.dept_id = d.id
            LEFT JOIN ost_team team ON t.team_id = team.team_id
            LEFT JOIN ost_thread th ON th.object_id = t.ticket_id AND th.object_type = 'T'
            LEFT JOIN ost_thread_entry te ON te.id = (
                             SELECT MIN(id) FROM ost_thread_entry WHERE thread_id = th.id
                         )
            ORDER BY page.created DESC, page.ticket_id DESC
        """

        params["limit"] = limit
        params["offset"] = offset
        results = conn.execute(_sql(data_sql), params).mappings().all()

        # --- Fetch and Attach Custom Fields ---
        final_items = [dict(r) for r in results]
        _attach_custom_fields(conn, final_items)

        next_url, prev_url = build_pagination_urls(request, limit, offset, total_records)

        return {
            "total": total_records,
            "limit": limit,
            "offset": offset,
            "next": next_url,
            "previous": prev_url,
            "items": final_items
        }


# Tickets read per database round trip by GET /tickets/export.
EXPORT_BATCH_SIZE = 1000


def _export_ticket_batches(where_clauses: List[str], params: dict, custom_field_joins: str, email: Optional[str]):
    """
    Yields GET /tickets/export's NDJSON output, one chunk per batch of EXPORT_BATCH_SIZE tickets.

    Batches are keyed on ticket_id (`ticket_id > last id seen`), so every batch is a short
    primary-key range read no matter how deep into the export it is, unlike LIMIT/OFFSET. Each
    batch takes its own pooled connection, so a slow client never holds a connection or an open
    server-side cursor while it reads.
    """
    # Same reasoning as GET /tickets: drive from ost_ticket (here, its primary key) unless the
    # `email` filter makes the unique ost_user_email.address key the selective starting point.
    # GROUP BY collapses the extra rows the email and custom field joins can produce; unlike
    # DISTINCT, grouping on the driving table's primary key needs no temporary table.
    join_hint = "" if email else "STRAIGHT_JOIN"
    ids_sql = f"""
        SELECT {join_hint} t.ticket_id
        FROM ost_ticket t
        JOIN ost_ticket_status s ON t.status_id = s.id
        JOIN ost_user u ON t.user_id = u.id
        LEFT JOIN ost_user_email ue ON u.id = ue.user_id
        {custom_field_joins}
        WHERE {" AND ".join(where_clauses + ["t.ticket_id > :after_id"])}
        GROUP BY t.ticket_id
        ORDER BY t.ticket_id
        LIMIT :batch_size
    """
    # One row per ticket, carrying the user's default email (or their first one, if no default
    # is set), unlike GET /tickets, which returns one row per user email.
    data_sql = """
        SELECT t.ticket_id,
               t.number,
               t.created,
               t.status_id,
               s.name as status_name,
               t.topic_id,
               ht.topic as topic_name,
               t.dept_id,
               d.name as dept_name,
               t.user_id,
               u.name as user_name,
               ue.address as user_email,
               t.team_id,
               team.name as team_name,
               te.title   as subject,
               te.body    as message
        FROM ost_ticket t
        JOIN ost_ticket_status s ON t.status_id = s.id
        JOIN ost_user u ON t.user_id = u.id
        LEFT JOIN ost_user_email ue ON ue.id = (
                         SELECT ue2.id FROM ost_user_email ue2
                         WHERE ue2.user_id = u.id
                         ORDER BY ue2.id = u.default_email_id DESC, ue2.id
                         LIMIT 1
                     )
        LEFT JOIN ost_help_topic ht ON t.topic_id = ht.topic_id
        LEFT JOIN ost_department d ON t.dept_id = d.id
        LEFT JOIN ost_team team ON t.team_id = team.team_id
        LEFT JOIN ost_thread th ON th.object_id = t.ticket_id AND th.object_type = 'T'
        LEFT JOIN ost_thread_entry te ON te.id = (
                         SELECT MIN(id) FROM ost_thread_entry WHERE thread_id = th.id
                     )
        WHERE t.ticket_id IN :ticket_ids
        ORDER BY t.ticket_id
    """

    after_id = 0
    while True:
        with _get_engine().connect() as conn:
            ticket_ids = conn.execute(
                _sql(ids_sql), {**params, "after_id": after_id, "batch_size": EXPORT_BATCH_SIZE}
            ).scalars().all()
            if not ticket_ids:
                return
            results = conn.execute(_sql(data_sql), {"ticket_ids": tuple(ticket_ids)}).mappings().all()
            items = [dict(r) for r in results]
            _attach_custom_fields(conn, items)

        yield "".join(TicketItem.model_validate(item).model_dump_json() + "\n" for item in items)

        if len(ticket_ids) < EXPORT_BATCH_SIZE:
            return
        after_id = ticket_ids[-1]


@app.get("/tickets/export", response_class=StreamingResponse, dependencies=[Depends(verify_token)],
         tags=["Tickets"],
         responses={200: {"description": "One JSON ticket object per line (NDJSON).",
                          "content": {"application/x-ndjson": {}}}})
def export_tickets(
        request: Request,
        status_id: Optional[List[int]] = Depends(CommaSeparatedInts("status_id")),
        topic_id: Optional[List[int]] = Depends(CommaSeparatedInts("topic_id")),
        dept_id: Optional[List[int]] = Depends(CommaSeparatedInts("dept_id")),
        email: Optional[str] = None,
        updated_after: Optional[datetime] = Query(None, description="Export tickets updated after this date (YYYY-MM-DDTHH:MM:SS)."),
        updated_before: Optional[datetime] = Query(None, description="Export tickets updated before this date (YYYY-MM-DDTHH:MM:SS)."),
):
    """
    Export every matching ticket in a single streamed response, for batch jobs.

    Accepts the same filters as `GET /tickets`, including custom field filters, but has no
    pagination: the response is newline-delimited JSON (`application/x-ndjson`), one ticket per
    line, with the same fields as a `GET /tickets` item. Read it line by line as it arrives
    instead of loading it whole.

    - Tickets are ordered by `ticket_id`.
    - Each ticket appears once, with its user's default email address. (`GET /tickets` instead
      returns one row per email address of the ticket's user.)
    - For a nightly sync, pass `updated_after` with the time of the previous run to export only
      tickets that changed since then.

    The response is streamed, so a failure partway through cannot change the status code: the
    connection is cut instead, which HTTP clients report as an incomplete (truncated) response.
    Treat that as a failed export and retry.
    """
    # Build the filters before streaming starts, so problems surface as a normal error
    # response rather than a cut-off stream.
    with _get_engine().connect() as conn:
        where_clauses, params, custom_field_joins = _build_ticket_filters(
            conn, request,
            {'status_id', 'topic_id', 'dept_id', 'email', 'updated_after', 'updated_before'},
            status_id, topic_id, dept_id, email, updated_after, updated_before,
        )
    return StreamingResponse(
        _export_ticket_batches(where_clauses, params, custom_field_joins, email),
        media_type="application/x-ndjson",
    )


def _query_ticket_messages(conn, ticket_ids: List[int]):
    query = _sql("""
            SELECT t.ticket_id,
                   te.thread_id,
                   te.id as entry_id,
                   te.staff_id,
                   te.user_id,
                   te.type,
                   te.poster,
                   te.editor,
                   te.editor_type,
                   te.source,
                   te.format,
                   te.title   as subject,
                   te.body    as message,
                   te.created,
                   te.updated
            FROM ost_ticket t
                     JOIN ost_thread th ON th.object_id = t.ticket_id AND th.object_type = 'T'
                     JOIN ost_thread_entry te ON thread_id = th.id
            WHERE t.ticket_id IN :ticket_ids
            ORDER BY t.ticket_id ASC, te.id ASC
            """).bindparams(bindparam("ticket_ids", expanding=True))
    return conn.execute(query, {"ticket_ids": ticket_ids}).mappings().all()


@app.get("/messages", dependencies=[Depends(verify_token)], tags=["Messages"],
         response_model=List[MessagesResponse])
def list_messages(ticket_ids: List[int] = Depends(CommaSeparatedInts("ticket_ids"))):
    """
    Retrieve the messages for a list of tickets by their unique IDs.
    Returns a 404 error if no matching tickets or messages are found.
    """
    if not ticket_ids:
        raise HTTPException(status_code=422, detail="Query parameter 'ticket_ids' is required")

    with _get_engine().connect() as conn:
        results = _query_ticket_messages(conn, ticket_ids)

        if not results:
            raise HTTPException(status_code=404, detail="Ticket or Messages not found")

        return [dict(row) for row in results]


@app.get("/tickets/messages", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=List[MessagesResponse], deprecated=True)
def list_ticket_messages(ticket_ids: List[int] = Depends(CommaSeparatedInts("ticket_ids"))):
    """
    Deprecated: use `GET /messages?ticket_ids=...` instead.

    Retrieve the messages for a list of tickets by their unique IDs.
    Returns a 404 error if no matching tickets or messages are found.
    """
    return list_messages(ticket_ids)


@app.get("/tickets/{ticket_id}/messages", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=List[MessagesResponse])
def get_ticket_messages(ticket_id: int):
    """
    Retrieve the messages for a single ticket by its unique ID.
    Returns a 404 error if the ticket cannot be found or has no messages.
    """
    with _get_engine().connect() as conn:
        results = _query_ticket_messages(conn, [ticket_id])

        if not results:
            raise HTTPException(status_code=404, detail="Ticket or Messages not found")

        return [dict(row) for row in results]


def _query_ticket_attachments(conn, ticket_ids: List[int]) -> List[Tuple[dict, Optional[str], Optional[str]]]:
    """
    Attachment metadata only (no file bytes), as (attachment, file_key, file_hash) tuples.

    file_key and file_hash are kept out of the attachment dict: they are not part of the
    response, only needed to fetch the content through the osTicket fallback.
    """
    query = _sql("""
            SELECT t.ticket_id,
                   a.id AS attachment_id,
                   a.file_id,
                   th.id AS thread_id,
                   te.id AS entry_id,
                   f.name,
                   f.type,
                   f.size,
                   a.inline,
                   f.created,
                   f.`key`       AS file_key,
                   f.signature   AS file_hash
            FROM ost_ticket t
                     JOIN ost_thread th ON th.object_id = t.ticket_id AND th.object_type = 'T'
                     JOIN ost_thread_entry te ON te.thread_id = th.id
                     JOIN ost_attachment a ON a.object_id = te.id AND a.type = 'H'
                     JOIN ost_file f ON f.id = a.file_id
            WHERE t.ticket_id IN :ticket_ids
            ORDER BY f.created ASC, a.id ASC
            """).bindparams(bindparam("ticket_ids", expanding=True))
    results = conn.execute(query, {"ticket_ids": ticket_ids}).mappings().all()

    attachments = []
    for row in results:
        attachment = dict(row)
        file_key = attachment.pop("file_key", None)
        file_hash = attachment.pop("file_hash", None)
        # osTicket rewrites inline <img src="cid:..."> references in the
        # message body to the attachment's file key, lowercased (see
        # osTicket's Thread::importMessage()). Exposing that same
        # lowercased value here lets API consumers match an attachment
        # back to the "cid:<value>" it's referenced by in the message HTML.
        attachment["cid"] = file_key.lower() if file_key else None
        attachments.append((attachment, file_key, file_hash))
    return attachments


def _load_attachment_content(conn, attachment: dict, file_key: Optional[str],
                             file_hash: Optional[str]) -> Optional[bytes]:
    """The attachment's file bytes, from ost_file_chunk or the osTicket fallback; None if unavailable."""
    chunks = conn.execute(
        _sql("SELECT filedata FROM ost_file_chunk WHERE file_id = :file_id ORDER BY chunk_id ASC"),
        {"file_id": attachment["file_id"]},
    ).scalars().all()
    chunks = [c for c in chunks if c is not None]
    if chunks:
        return b"".join(chunks)
    # No rows in ost_file_chunk means the file's bytes live in a non-database
    # storage backend (see ost_file.bk) - fetch them from osTicket's own
    # web frontend instead. Returns None (-> content stays null) if the
    # fallback isn't configured, or the fetch itself fails.
    return osticket_client.fetch_attachment_content(
        file_id=attachment["file_id"],  # a.file_id == ost_file.id via the join
        attachment_id=attachment["attachment_id"],
        key=file_key,
        file_hash=file_hash,
    )


def _stream_attachments(attachments: List[Tuple[dict, Optional[str], Optional[str]]],
                        include_content: bool = True) -> Iterator[str]:
    """
    Yields the attachments as one JSON array, one attachment at a time.

    With include_content=False, no file is loaded and every `content` is null.

    Only one attachment's content is held in memory at a time, and the response goes out
    chunked: Cloud Run rejects non-streamed responses over 32 MiB ("Response size was too
    large"), which a few large base64-encoded attachments easily exceed. A connection is
    taken from the pool per attachment, so a slow client doesn't hold one for the whole
    response.
    """
    yield "["
    for index, (attachment, file_key, file_hash) in enumerate(attachments):
        content_bytes = None
        if include_content:
            with _get_engine().connect() as conn:
                content_bytes = _load_attachment_content(conn, attachment, file_key, file_hash)
        item = {**attachment,
                "content": base64.b64encode(content_bytes).decode("ascii") if content_bytes else None}
        yield ("," if index else "") + AttachmentsResponse.model_validate(item).model_dump_json()
    yield "]"


def _attachments_response(ticket_ids: List[int], include_content: bool = True) -> StreamingResponse:
    # Look up the metadata before streaming starts, so "not found" is still a normal 404
    # rather than a cut-off stream.
    with _get_engine().connect() as conn:
        attachments = _query_ticket_attachments(conn, ticket_ids)
    if not attachments:
        raise HTTPException(status_code=404, detail="Ticket or Attachments not found")
    return StreamingResponse(_stream_attachments(attachments, include_content), media_type="application/json")


@app.get("/attachments", dependencies=[Depends(verify_token)], tags=["Attachments"],
         response_model=List[AttachmentsResponse])
def list_attachments(
        ticket_ids: List[int] = Depends(CommaSeparatedInts("ticket_ids")),
        include_content: bool = Query(True, description=(
            "Include each file's bytes, base64-encoded, in `content`. Pass `false` to get only the "
            "metadata (with `content` null) and download files with "
            "`GET /attachments/{attachment_id}/content`.")),
):
    """
    Retrieve the attachments for a list of tickets by their unique ID.
    Returns a 404 error if no matching tickets or attachments are found.

    The response is streamed, so a failure partway through cannot change the status code:
    the connection is cut instead, which HTTP clients report as an incomplete response.
    """
    if not ticket_ids:
        raise HTTPException(status_code=422, detail="Query parameter 'ticket_ids' is required")

    return _attachments_response(ticket_ids, include_content)


@app.get("/tickets/attachments", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=List[AttachmentsResponse], deprecated=True)
def list_ticket_attachments(
        ticket_ids: List[int] = Depends(CommaSeparatedInts("ticket_ids")),
        include_content: bool = Query(True, description=(
            "Include each file's bytes, base64-encoded, in `content`. Pass `false` to get only the "
            "metadata (with `content` null) and download files with "
            "`GET /attachments/{attachment_id}/content`.")),
):
    """
    Deprecated: use `GET /attachments?ticket_ids=...` instead.

    Retrieve the attachments for a list of tickets by their unique ID.
    Returns a 404 error if no matching tickets or attachments are found.
    """
    return list_attachments(ticket_ids, include_content)


@app.get("/tickets/{ticket_id}/attachments", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=List[AttachmentsResponse])
def get_ticket_attachments(
        ticket_id: int,
        include_content: bool = Query(True, description=(
            "Include each file's bytes, base64-encoded, in `content`. Pass `false` to get only the "
            "metadata (with `content` null) and download files with "
            "`GET /attachments/{attachment_id}/content`.")),
):
    """
    Retrieve the attachments for a single ticket by its unique ID.
    Returns a 404 error if the ticket cannot be found or has no attachments.

    The response is streamed, so a failure partway through cannot change the status code:
    the connection is cut instead, which HTTP clients report as an incomplete response.
    """
    return _attachments_response([ticket_id], include_content)


# Size of the pieces a fallback-fetched file is sent in. Any streamed body works; this just
# keeps the response chunked (see get_attachment_content).
_CONTENT_STREAM_PIECE = 256 * 1024


def _stream_file_chunks(file_id: int, chunk_ids: List[int]) -> Iterator[bytes]:
    """Yields a database-stored file one ost_file_chunk row at a time."""
    for chunk_id in chunk_ids:
        with _get_engine().connect() as conn:
            data = conn.execute(
                _sql("SELECT filedata FROM ost_file_chunk WHERE file_id = :file_id AND chunk_id = :chunk_id"),
                {"file_id": file_id, "chunk_id": chunk_id},
            ).scalar_one_or_none()
        if data:
            yield data


def _stream_bytes(data: bytes) -> Iterator[bytes]:
    for start in range(0, len(data), _CONTENT_STREAM_PIECE):
        yield data[start:start + _CONTENT_STREAM_PIECE]


def _content_disposition(filename: str) -> str:
    """`attachment` disposition with an ASCII fallback name plus the RFC 5987 UTF-8 name."""
    ascii_name = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename)
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename, safe="")}'


@app.get("/attachments/{attachment_id}/content", dependencies=[Depends(verify_token)], tags=["Attachments"],
         response_class=StreamingResponse,
         responses={200: {"description": "The file's raw bytes, with its stored MIME type.",
                          "content": {"application/octet-stream": {}}},
                    404: {"description": "No ticket attachment with this ID."},
                    502: {"description": "The attachment exists, but its file could not be retrieved."}})
def get_attachment_content(attachment_id: int):
    """
    Download one ticket attachment's file as raw bytes (no JSON, no base64).

    `attachment_id` is the `attachment_id` returned by `GET /attachments`. The response has the
    file's stored MIME type and a `Content-Disposition: attachment` header with its name.

    Files stored in the database are streamed chunk by chunk. Files in another osTicket storage
    backend are fetched through osTicket's web frontend; if that fallback is not configured or
    the fetch fails, the response is a 502.

    The response is streamed, so a failure partway through cannot change the status code: the
    connection is cut instead, which HTTP clients report as an incomplete response.
    """
    with _get_engine().connect() as conn:
        row = conn.execute(_sql("""
            SELECT a.id AS attachment_id, a.file_id, f.name, f.type,
                   f.`key` AS file_key, f.signature AS file_hash
            FROM ost_attachment a
                     JOIN ost_file f ON f.id = a.file_id
                     JOIN ost_thread_entry te ON te.id = a.object_id
                     JOIN ost_thread th ON th.id = te.thread_id AND th.object_type = 'T'
            WHERE a.id = :attachment_id AND a.type = 'H'
            """), {"attachment_id": attachment_id}).mappings().first()
        if row is None:
            raise HTTPException(status_code=404, detail="Attachment not found")
        chunk_ids = conn.execute(
            _sql("SELECT chunk_id FROM ost_file_chunk WHERE file_id = :file_id ORDER BY chunk_id ASC"),
            {"file_id": row["file_id"]},
        ).scalars().all()

    if chunk_ids:
        body = _stream_file_chunks(row["file_id"], chunk_ids)
    else:
        # Not stored in the database (see ost_file.bk): use the osTicket fallback, as the list does.
        content_bytes = osticket_client.fetch_attachment_content(
            file_id=row["file_id"],  # ost_file.id - never the attachment id; see osticket_client
            attachment_id=row["attachment_id"],
            key=row["file_key"],
            file_hash=row["file_hash"],
        )
        if content_bytes is None:
            raise HTTPException(status_code=502, detail="Attachment content could not be retrieved")
        body = _stream_bytes(content_bytes)

    # No Content-Length on purpose: a sized response is not streamed, and Cloud Run rejects
    # non-streamed responses over 32 MiB.
    return StreamingResponse(
        body,
        media_type=row["type"] or "application/octet-stream",
        headers={"Content-Disposition": _content_disposition(row["name"] or f"attachment-{attachment_id}")},
    )


@app.get("/tickets/{ticket_id}", response_model=TicketItem, dependencies=[Depends(verify_token)], tags=["Tickets"])
def get_ticket(ticket_id: int):
    """
    Retrieve a single ticket by its unique ID.

    Provides detailed information for a specific ticket, including its status, topic,
    department, team, owner, and all associated custom field data. Returns a 404 error if the ticket cannot be found.
    """
    with _get_engine().connect() as conn:
        query = """
                SELECT t.ticket_id,
                       t.number,
                       t.created,
                       t.status_id,
                       s.name     as status_name,
                       t.topic_id,
                       ht.topic   as topic_name,
                       t.updated,
                       t.dept_id,
                       d.name     as dept_name,
                       t.user_id,
                       u.name     as user_name,
                       ue.address as user_email,
                       t.team_id,
                       team.name as team_name,
                       t.closed,
                       te.title   as subject,
                       te.body    as message
                FROM ost_ticket t
                         JOIN ost_ticket_status s ON t.status_id = s.id
                         JOIN ost_user u ON t.user_id = u.id
                         LEFT JOIN ost_user_email ue ON u.id = ue.user_id
                         LEFT JOIN ost_help_topic ht ON t.topic_id = ht.topic_id
                         LEFT JOIN ost_department d ON t.dept_id = d.id
                         LEFT JOIN ost_thread th ON th.object_id = t.ticket_id AND th.object_type = 'T'
                         LEFT JOIN ost_thread_entry te ON te.id = (
                             SELECT MIN(id) FROM ost_thread_entry WHERE thread_id = th.id
                         )
                         LEFT JOIN ost_team team ON t.team_id = team.team_id
                WHERE t.ticket_id = :ticket_id \
                """
        result = conn.execute(_sql(query), {"ticket_id": ticket_id}).mappings().first()
        if not result:
            raise HTTPException(status_code=404, detail="Ticket not found")

        final_item = dict(result)

        # --- Fetch and Attach Custom Fields for the single ticket ---
        custom_fields_query = _sql("""
            SELECT
                ff.name,
                fev.value
            FROM
                ost_form_entry fe
            JOIN
                ost_form_entry_values fev ON fe.id = fev.entry_id
            JOIN
                ost_form_field ff ON fev.field_id = ff.id
            WHERE
                fe.object_id = :ticket_id
                AND fe.object_type = 'T'
        """)
        custom_fields_results = conn.execute(custom_fields_query, {"ticket_id": ticket_id}).mappings().all()

        custom_fields_map = {}
        for cf in custom_fields_results:
            custom_fields_map[cf['name']] = _parse_custom_field_value(cf['value'])

        final_item['custom_fields'] = custom_fields_map
        return final_item


@app.post("/tickets", dependencies=[Depends(verify_token)], tags=["Tickets"], response_model=TicketCreateResponse)
def create_ticket(ticket: TicketCreate):
    """
    Create a new ticket in the system.

    This endpoint creates a new ticket, its initial thread entry, and assigns it a ticket number
    as osTicket does: the help topic's custom numbering if it has one, otherwise the system's
    sequence (or random numbers) and format, skipping numbers already in use.
    It requires a valid `user_id` and will raise an error if the user does not exist.
    The ticket's "created" event names the agent `staff_id` when given (it must be an active
    agent), otherwise the requester. The ticket's priority is `priority_id` when given (it must
    exist), otherwise "Normal".
    """
    try:
        with _get_engine().begin() as conn:
            # --- Validate user_id ---
            user_exists = conn.execute(_sql("SELECT id FROM ost_user WHERE id = :user_id"),
                                       {"user_id": ticket.user_id}).first()
            if not user_exists:
                raise HTTPException(status_code=400, detail=f"User with id {ticket.user_id} does not exist.")
            agent = _get_active_agent(conn, ticket.staff_id) if ticket.staff_id is not None else None
            priority = _get_ticket_priority(conn, ticket.priority_id)

            open_status_id = _get_status_id(conn, "open")

            insert_topic_id = ticket.topic_id if ticket.topic_id is not None else 1
            t_num = _generate_ticket_number(conn, insert_topic_id)
            insert_dept_id = ticket.dept_id if ticket.dept_id is not None else 1

            # COALESCE keeps osTicket's column default ('Other') when no source is given.
            res = conn.execute(_sql("""
                                    INSERT INTO ost_ticket (number, user_id, dept_id, topic_id, status_id, source, created, updated, lastupdate)
                                    VALUES (:n, :user_id, :dept_id, :topic, :status_id, COALESCE(:source, 'Other'), NOW(), NOW(), NOW())
                                    """), {"n": t_num, "user_id": ticket.user_id, "dept_id": insert_dept_id,
                                           "topic": insert_topic_id, "status_id": open_status_id,
                                           "source": ticket.source})
            tid = res.lastrowid

            thread_res = conn.execute(_sql("INSERT INTO ost_thread (object_id, object_type, created) VALUES (:id, 'T', NOW())"),
                         {"id": tid})
            thid = thread_res.lastrowid

            # The initial message is posted by the requester, as osTicket does: a message with
            # neither user_id nor staff_id breaks the agent panel's ticket view on some osTicket
            # installs (the page stops where the message should be).
            entry_id = conn.execute(_sql("""
                              INSERT INTO ost_thread_entry (thread_id, user_id, type, title, body, poster, source, created, updated)
                              VALUES (:thid, :user_id, 'M', :title, :body, :p, :source, NOW(), NOW())
                              """), {"thid": thid, "user_id": ticket.user_id, "title": ticket.subject,
                                     "body": ticket.message, "p": "API",
                                     "source": ticket.source or ""}).lastrowid

            _save_ticket_details(conn, tid, ticket.subject, priority)
            _log_created_event(conn, thid, insert_dept_id, insert_topic_id, ticket.user_id, agent)

            return {"ticket_id": tid, "number": t_num, "thread_id": thid, "entry_id": entry_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="An internal error occurred while creating the ticket.") from e


def _get_active_agent(conn, staff_id: int):
    """The active agent with this id (staff_id, username), or a 400 if there is none."""
    agent = conn.execute(_sql("SELECT staff_id, username FROM ost_staff WHERE staff_id = :id AND isactive = 1"),
                         {"id": staff_id}).mappings().first()
    if not agent:
        raise HTTPException(status_code=400, detail=f"Agent with id {staff_id} does not exist or is not active.")
    return agent


def _log_created_event(conn, thread_id: int, dept_id: int, topic_id: int, user_id: int,
                       agent=None, timestamp: Optional[datetime] = None) -> int:
    """
    Record a ticket's "created" event in its thread history, as osTicket's `Ticket::create` does
    (`logEvent('created')`): "Created by ..." in the agent panel. Some installs' ticket view reads
    the ticket's creator from this event, and the page stops at the first message when it is
    missing (seen on a customised osTicket 1.10.4).

    With an agent, the event names that agent (`uid_type` 'S'), as for a ticket opened in the
    agent panel. Without one it names the requester as 'SYSTEM' (`uid_type` 'U'), as osTicket
    does for tickets from its API or email. The ticket is not assigned, so `staff_id` is 0.
    """
    if agent is not None:
        username, uid, uid_type = agent["username"], agent["staff_id"], "S"
    else:
        username, uid, uid_type = "SYSTEM", user_id, "U"
    return conn.execute(_sql("""
        INSERT INTO ost_thread_event
            (thread_id, staff_id, team_id, dept_id, topic_id, state, data, username, uid, uid_type, annulled, timestamp)
        VALUES (:thid, 0, 0, :dept_id, :topic_id, 'created', NULL, :username, :uid, :uid_type, 0, COALESCE(:ts, NOW()))
    """), {"thid": thread_id, "dept_id": dept_id, "topic_id": topic_id, "username": username,
           "uid": uid, "uid_type": uid_type, "ts": timestamp}).lastrowid


@app.post("/tickets/{ticket_id}/events/created", dependencies=[Depends(verify_token)], tags=["Tickets"],
          response_model=CreatedEventResponse, status_code=201)
def create_ticket_created_event(ticket_id: int, body: CreatedEventCreate):
    """
    Add the missing "created" event to a ticket's thread history, dated when the ticket was created.

    For tickets created by `POST /tickets` before it recorded this event (0.16.1 and earlier),
    whose page in the agent panel stops at the first message on some osTicket installs.
    `staff_id` works as in `POST /tickets`. A ticket that already has a "created" event is left
    unchanged (409).
    """
    try:
        with _get_engine().begin() as conn:
            ticket = conn.execute(_sql("""
                SELECT t.ticket_id, t.user_id, t.dept_id, t.topic_id, t.created, th.id AS thread_id
                FROM ost_ticket t JOIN ost_thread th ON th.object_id = t.ticket_id AND th.object_type = 'T'
                WHERE t.ticket_id = :tid
                FOR UPDATE
            """), {"tid": ticket_id}).mappings().first()
            if not ticket:
                raise HTTPException(status_code=404, detail=f"Ticket with id {ticket_id} not found.")
            exists = conn.execute(_sql("SELECT 1 FROM ost_thread_event WHERE thread_id = :thid AND state = 'created' LIMIT 1"),
                                  {"thid": ticket["thread_id"]}).first()
            if exists:
                raise HTTPException(status_code=409, detail=f"Ticket {ticket_id} already has a 'created' event.")
            agent = _get_active_agent(conn, body.staff_id) if body.staff_id is not None else None
            event_id = _log_created_event(conn, ticket["thread_id"], ticket["dept_id"], ticket["topic_id"],
                                          ticket["user_id"], agent, ticket["created"])
            return {"ticket_id": ticket_id, "event_id": event_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="An internal error occurred while adding the event.") from e


@app.post("/tickets/{ticket_id}/lastupdate", dependencies=[Depends(verify_token)], tags=["Tickets"],
          response_model=LastUpdateResponse)
def fill_ticket_lastupdate(ticket_id: int):
    """
    Fill a ticket's missing `lastupdate`, the agent panel's "Last Updated" column.

    For tickets created by `POST /tickets` before it set it (0.16.2 and earlier), shown in the
    ticket lists without a date. It becomes the time of the ticket's latest message, or the
    ticket's creation time if it has none. A ticket that already has one is left unchanged (409).
    """
    try:
        with _get_engine().begin() as conn:
            ticket = conn.execute(_sql("SELECT ticket_id, lastupdate FROM ost_ticket WHERE ticket_id = :tid FOR UPDATE"),
                                  {"tid": ticket_id}).mappings().first()
            if not ticket:
                raise HTTPException(status_code=404, detail=f"Ticket with id {ticket_id} not found.")
            if ticket["lastupdate"] is not None:
                raise HTTPException(status_code=409, detail=f"Ticket {ticket_id} already has a last update.")
            conn.execute(_sql("""
                UPDATE ost_ticket t
                SET t.lastupdate = COALESCE(
                    (SELECT MAX(te.created)
                     FROM ost_thread th JOIN ost_thread_entry te ON te.thread_id = th.id
                     WHERE th.object_id = t.ticket_id AND th.object_type = 'T' AND te.type = 'M'),
                    t.created)
                WHERE t.ticket_id = :tid
            """), {"tid": ticket_id})
            lastupdate = conn.execute(_sql("SELECT lastupdate FROM ost_ticket WHERE ticket_id = :tid"),
                                      {"tid": ticket_id}).scalar_one()
            return {"ticket_id": ticket_id, "lastupdate": lastupdate}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="An internal error occurred while setting the last update.") from e


NORMAL_PRIORITY = "normal"  # ost_ticket_priority.priority of osTicket's "Normal" priority


def _get_ticket_priority(conn, priority_id: Optional[int]):
    """
    The priority for a new ticket: `priority_id`, or osTicket's "Normal" priority when it is None.

    400 if `priority_id` does not exist. None if there is no "Normal" priority: the ticket is then
    created without one, as before.
    """
    if priority_id is not None:
        priority = conn.execute(_sql("SELECT priority_id, priority_desc FROM ost_ticket_priority WHERE priority_id = :id"),
                                {"id": priority_id}).mappings().first()
        if not priority:
            raise HTTPException(status_code=400, detail=f"Priority with id {priority_id} does not exist.")
        return priority
    priority = conn.execute(_sql("SELECT priority_id, priority_desc FROM ost_ticket_priority WHERE priority = :p"),
                            {"p": NORMAL_PRIORITY}).mappings().first()
    if not priority:
        logger.warning("No '%s' priority in ost_ticket_priority; the ticket is created without a priority",
                       NORMAL_PRIORITY)
    return priority


def _save_ticket_details(conn, ticket_id: int, subject: str, priority=None) -> None:
    """
    Store a new ticket's subject and priority where osTicket reads them.

    The subject is a field of the built-in "Ticket Details" form (`ost_form.type = 'T'`, field
    name `subject`): the ticket view reads it from that form's entry for the ticket
    (`ost_form_entry` + `ost_form_entry_values`), and the ticket lists and search read
    `ost_ticket__cdata`, a table osTicket builds from those answers. The first thread entry's
    title alone is not enough: osTicket then shows the ticket without a subject.

    The form and field are looked up by type and name, never by id (ids differ per install).
    `ost_ticket__cdata` is written only if it exists with a `subject` column; osTicket creates
    it on demand and fills it from the form entries when it does.

    The priority is the same form's `priority` field, stored as osTicket does: the answer's value
    is the priority's name and its value_id the priority id, and `ost_ticket__cdata.priority` holds
    the id. The agent panel's ticket lists show the priority from there (empty without it).
    """
    field = conn.execute(_sql("""
        SELECT f.id AS form_id, ff.id AS field_id, pf.id AS priority_field_id
        FROM ost_form f
        JOIN ost_form_field ff ON ff.form_id = f.id AND ff.name = 'subject'
        LEFT JOIN ost_form_field pf ON pf.form_id = f.id AND pf.name = 'priority'
        WHERE f.type = 'T'
        ORDER BY f.id
        LIMIT 1
    """)).mappings().first()
    if not field:
        logger.warning("Ticket %s: no 'subject' field in osTicket's Ticket Details form; "
                       "the subject is stored only as the first message's title", ticket_id)
        return

    form_entry_id = conn.execute(_sql("""
        INSERT INTO ost_form_entry (form_id, object_id, object_type, sort, created, updated)
        VALUES (:form_id, :tid, 'T', 1, NOW(), NOW())
    """), {"form_id": field["form_id"], "tid": ticket_id}).lastrowid
    conn.execute(_sql("INSERT INTO ost_form_entry_values (entry_id, field_id, value) VALUES (:eid, :fid, :subject)"),
                 {"eid": form_entry_id, "fid": field["field_id"], "subject": subject})
    if priority is not None and field["priority_field_id"] is None:
        logger.warning("Ticket %s: no 'priority' field in osTicket's Ticket Details form; "
                       "the ticket has no priority", ticket_id)
        priority = None
    if priority is not None:
        conn.execute(_sql("INSERT INTO ost_form_entry_values (entry_id, field_id, value, value_id) "
                          "VALUES (:eid, :fid, :desc, :pid)"),
                     {"eid": form_entry_id, "fid": field["priority_field_id"],
                      "desc": priority["priority_desc"], "pid": priority["priority_id"]})

    cdata_columns = {row[0] for row in conn.execute(_sql("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = 'ost_ticket__cdata'
          AND column_name IN ('subject', 'priority')
    """)).all()}
    if "subject" in cdata_columns:
        if priority is not None and "priority" in cdata_columns:
            conn.execute(_sql("""
                INSERT INTO ost_ticket__cdata (ticket_id, subject, priority) VALUES (:tid, :subject, :priority)
                ON DUPLICATE KEY UPDATE subject = VALUES(subject), priority = VALUES(priority)
            """), {"tid": ticket_id, "subject": subject, "priority": str(priority["priority_id"])})
        else:
            conn.execute(_sql("""
                INSERT INTO ost_ticket__cdata (ticket_id, subject) VALUES (:tid, :subject)
                ON DUPLICATE KEY UPDATE subject = VALUES(subject)
            """), {"tid": ticket_id, "subject": subject})


# osTicket's help-topic flag "use a custom ticket number format/sequence" (Topic::FLAG_CUSTOM_NUMBERS).
TOPIC_FLAG_CUSTOM_NUMBERS = 0x0001
DEFAULT_TICKET_NUMBER_FORMAT = "######"  # osTicket's default: six digits
TICKET_NUMBER_ATTEMPTS = 100


def _ticket_numbering(conn, topic_id: Optional[int]) -> Tuple[int, str]:
    """
    The sequence id and number format osTicket would use for a new ticket in this help topic.

    As in osTicket (`Topic::getNewTicketNumber`, `Config::getNewTicketNumber`): a help topic with
    custom numbering uses its own `sequence_id` and `number_format`; any other ticket uses the
    `ticket_sequence_id` and `ticket_number_format` settings. Sequence id 0 means random numbers.
    """
    if topic_id is not None:
        topic = conn.execute(_sql("SELECT flags, sequence_id, number_format FROM ost_help_topic WHERE topic_id = :id"),
                             {"id": topic_id}).mappings().first()
        if topic and int(topic["flags"] or 0) & TOPIC_FLAG_CUSTOM_NUMBERS:
            return int(topic["sequence_id"] or 0), topic["number_format"] or DEFAULT_TICKET_NUMBER_FORMAT

    config = dict(conn.execute(_sql(
        "SELECT `key`, `value` FROM ost_config WHERE namespace = 'core' "
        "AND `key` IN ('ticket_sequence_id', 'ticket_number_format')")).all())
    try:
        sequence_id = int(config.get("ticket_sequence_id") or 0)
    except ValueError:
        sequence_id = 0
    return sequence_id, config.get("ticket_number_format") or DEFAULT_TICKET_NUMBER_FORMAT


def _next_sequence_value(conn, sequence_id: int) -> Optional[int]:
    """Advance a sequence and return its new value, or None if the sequence doesn't exist.

    The row is locked until the ticket's transaction ends, so concurrent requests get different
    values. Never relies on LAST_INSERT_ID(): when the UPDATE matched no row it silently returned
    the id of the connection's last insert (e.g. the user just created) as the "sequence" value.
    """
    row = conn.execute(_sql("SELECT `next`, `increment` FROM ost_sequence WHERE id = :id FOR UPDATE"),
                       {"id": sequence_id}).mappings().first()
    if row is None:
        return None
    value = int(row["next"]) + int(row["increment"] or 1)
    conn.execute(_sql("UPDATE ost_sequence SET `next` = :v, updated = NOW() WHERE id = :id"),
                 {"v": value, "id": sequence_id})
    return value


def _random_value(number_format: str) -> int:
    """A random number with as many digits as the format has '#' (osTicket's RandomSequence)."""
    digits = number_format.count("#") or len(DEFAULT_TICKET_NUMBER_FORMAT)
    return secrets.randbelow(10 ** digits - 1) + 1


def _format_ticket_number(number_format: str, value: int, now: datetime) -> str:
    """
    Apply a number format: each run of '#' becomes the value, zero-padded to the run's length
    (as osTicket does). `%SEQ` (the value, unpadded) and the date codes `%Y`, `%y`, `%m`, `%d`
    are also replaced; osTicket itself doesn't use them.
    """
    number = number_format
    for code, fmt in (("%Y", "%Y"), ("%y", "%y"), ("%m", "%m"), ("%d", "%d")):
        number = number.replace(code, now.strftime(fmt))
    number = number.replace("%SEQ", str(value))
    return re.sub(r"#+", lambda m: str(value).zfill(len(m.group(0))), number)


def _generate_ticket_number(conn, topic_id: Optional[int] = None) -> str:
    """
    The number for a new ticket, generated the way osTicket does:

    - the help topic's own sequence and format when it has custom numbering, otherwise the
      system's (`ticket_sequence_id`, `ticket_number_format`; default format `######`);
    - sequence id 0 (osTicket's "Random") or a sequence that doesn't exist: random digits;
    - a number already used by another ticket is skipped (osTicket's
      `Ticket::isTicketNumberUnique`): the sequence advances again or another random number is
      drawn, up to TICKET_NUMBER_ATTEMPTS times.
    """
    sequence_id, number_format = _ticket_numbering(conn, topic_id)
    now = datetime.now()
    for _ in range(TICKET_NUMBER_ATTEMPTS):
        value = _next_sequence_value(conn, sequence_id) if sequence_id else None
        if value is None:
            if sequence_id:
                logger.warning("Ticket number sequence %s does not exist; using a random number", sequence_id)
                sequence_id = 0
            value = _random_value(number_format)
        number = _format_ticket_number(number_format, value, now)
        taken = conn.execute(_sql("SELECT 1 FROM ost_ticket WHERE number = :n LIMIT 1"), {"n": number}).first()
        if not taken:
            return number
    raise RuntimeError(f"No free ticket number after {TICKET_NUMBER_ATTEMPTS} attempts (format {number_format!r})")


@app.post("/tickets/{ticket_id}/messages/{entry_id}/attachments", dependencies=[Depends(verify_token)], tags=["Tickets"],
          response_model=AttachmentResponse)
async def add_attachment(ticket_id: int, entry_id: int, file: UploadFile = File(...)):
    """
    Attach a file to an entry in a ticket's thread.

    This endpoint uploads a file, creates the necessary records in `ost_file` and
    `ost_file_chunk`, and links the file as an attachment to the specified message in the ticket's thread.
    """
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"File too large. Maximum allowed size is {MAX_UPLOAD_MB} MB.")

    f_hash = base64.b64encode(hashlib.sha256(data).digest()).decode()

    try:
        with _get_engine().begin() as conn:
            count_id = conn.execute(_sql("""
                                         SELECT count(*)
                                         FROM ost_thread th
                                            JOIN ost_thread_entry te ON th.id = te.thread_id
                                         WHERE th.object_id = :ticket_id
                                            AND th.object_type = 'T'
                                            AND te.id = :entry_id
                                        """), {"ticket_id": ticket_id, "entry_id": entry_id})
            if count_id.scalar() == 0:
                raise HTTPException(status_code=404, detail="Ticket or message not found.")

            fid = conn.execute(_sql("""
                                    INSERT INTO ost_file (ft, type, size, name, `key`, signature, created)
                                    VALUES ('T', :t, :s, :n, :k, :sig, NOW())
                                    """), {"t": file.content_type, "s": len(data), "n": file.filename,
                                           "k": f_hash[:32], "sig": f_hash}).lastrowid

            conn.execute(_sql("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:fid, 0, :d)"),
                         {"fid": fid, "d": data})

            conn.execute(_sql("INSERT INTO ost_attachment (object_id, type, file_id) VALUES (:eid, 'H', :fid)"),
                         {"eid": entry_id, "fid": fid})

            return {"file_id": fid}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="An internal error occurred while processing the attachment.") from e


@app.post("/tickets/{ticket_id}/messages/{entry_id}/attach", dependencies=[Depends(verify_token)], tags=["Tickets"],
          response_model=AttachmentResponse, deprecated=True)
async def add_attachment_deprecated(ticket_id: int, entry_id: int, file: UploadFile = File(...)):
    """Deprecated: use `POST /tickets/{ticket_id}/messages/{entry_id}/attachments` instead."""
    return await add_attachment(ticket_id, entry_id, file)


@app.post("/tickets/{ticket_id}/notes", dependencies=[Depends(verify_token)], tags=["Tickets"],
          response_model=NoteResponse)
def add_note(ticket_id: int, note: NoteCreate):
    """
    Add an internal note to a ticket's thread.

    Notes are staff-only: unlike a message/response, they are never visible
    to the ticket's owner and generate no outbound email. Useful for
    integrations to leave an audit trail (e.g. "Forwarded to Ops as #123")
    without notifying the requester. Returns 404 if the ticket does not exist.
    """
    try:
        with _get_engine().begin() as conn:
            thread_id = conn.execute(
                _sql("SELECT id FROM ost_thread WHERE object_id = :tid AND object_type = 'T'"),
                {"tid": ticket_id}).scalar()
            if thread_id is None:
                raise HTTPException(status_code=404, detail="Ticket not found.")

            res = conn.execute(_sql("""
                                    INSERT INTO ost_thread_entry (thread_id, type, title, body, poster, source, created, updated)
                                    VALUES (:thid, 'N', :title, :body, :poster, 'API', NOW(), NOW())
                                    """), {"thid": thread_id, "title": note.title or "", "body": note.body,
                                           "poster": note.poster or "API"})

            return {"entry_id": res.lastrowid}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="An internal error occurred while adding the note.") from e


@app.post("/tickets/{ticket_id}/note", dependencies=[Depends(verify_token)], tags=["Tickets"],
          response_model=NoteResponse, deprecated=True)
def add_note_deprecated(ticket_id: int, note: NoteCreate):
    """Deprecated: use `POST /tickets/{ticket_id}/notes` instead."""
    return add_note(ticket_id, note)


def _reopen_status_id(conn, closed_status_properties: Optional[str]) -> int:
    """
    The open status a closed ticket goes back to, as osTicket's `Ticket::reopen`: the closed
    status's "Reopen Status" setting (`properties.reopenstatus`) when it names an open status,
    otherwise the default status for new tickets (`default_ticket_status_id`), otherwise the
    first status in the 'open' state.
    """
    candidates = []
    try:
        props = json.loads(closed_status_properties or "{}")
        candidates.append(int(props.get("reopenstatus") or 0))
    except (ValueError, TypeError, AttributeError):
        pass
    default_id = conn.execute(_sql("SELECT `value` FROM ost_config WHERE namespace = 'core' "
                                   "AND `key` = 'default_ticket_status_id'")).scalar_one_or_none()
    try:
        candidates.append(int(default_id or 0))
    except ValueError:
        pass
    for status_id in candidates:
        if status_id and conn.execute(_sql("SELECT 1 FROM ost_ticket_status WHERE id = :id AND state = 'open'"),
                                      {"id": status_id}).first():
            return status_id
    return _get_status_id(conn, "open")


def _reopen_ticket(conn, ticket_id: int, ticket) -> None:
    """
    Reopen a closed ticket as osTicket does when its requester replies (`Ticket::onMessage` →
    `reopen` → `setStatus`): the open status, `reopened` = now, not answered, and a "reopened"
    event in the history that annuls the earlier "closed" events. The event names the requester
    as 'SYSTEM', as for a reply that arrives by email.
    """
    conn.execute(_sql("""
        UPDATE ost_ticket SET status_id = :status_id, reopened = NOW(), isanswered = 0
        WHERE ticket_id = :ticket_id
    """), {"status_id": _reopen_status_id(conn, ticket["properties"]), "ticket_id": ticket_id})
    conn.execute(_sql("UPDATE ost_thread_event SET annulled = 1 WHERE thread_id = :thid AND state = 'closed'"),
                 {"thid": ticket["thread_id"]})
    conn.execute(_sql("""
        INSERT INTO ost_thread_event
            (thread_id, staff_id, team_id, dept_id, topic_id, state, data, username, uid, uid_type, annulled, timestamp)
        VALUES (:thid, :staff_id, :team_id, :dept_id, :topic_id, 'reopened', NULL, 'SYSTEM', :uid, 'U', 0, NOW())
    """), {"thid": ticket["thread_id"], "staff_id": ticket["staff_id"] or 0, "team_id": ticket["team_id"] or 0,
           "dept_id": ticket["dept_id"] or 0, "topic_id": ticket["topic_id"] or 0, "uid": ticket["user_id"]})


@app.post("/tickets/{ticket_id}/messages", dependencies=[Depends(verify_token)], tags=["Tickets"],
          response_model=MessageResponse)
def add_message(ticket_id: int, message: MessageCreate):
    """
    Add a public message or reply to a ticket's thread.

    A message (type `M`) on a closed ticket reopens it, as osTicket does when the requester
    replies: unless `reopen` is false, the ticket gets its closed status's "reopen status" (or
    osTicket's default open status), and a "reopened" event in its history. The response's
    `reopened` says whether it happened. The ticket stays assigned as it was.
    """
    try:
        with _get_engine().begin() as conn:
            ticket = conn.execute(
                _sql("""
                    SELECT th.id AS thread_id, t.user_id, t.staff_id, t.team_id, t.dept_id, t.topic_id,
                           ts.state, ts.properties
                    FROM ost_ticket t
                    JOIN ost_thread th ON th.object_id = t.ticket_id AND th.object_type = 'T'
                    LEFT JOIN ost_ticket_status ts ON ts.id = t.status_id
                    WHERE t.ticket_id = :ticket_id
                    ORDER BY th.id
                    LIMIT 1
                    FOR UPDATE
                """),
                {"ticket_id": ticket_id}).mappings().first()
            if ticket is None:
                raise HTTPException(status_code=404, detail="Ticket not found or has no thread.")
            thread_id, requester_id = ticket["thread_id"], ticket["user_id"]

            entry_type = message.type or "M"
            entry_id = conn.execute(_sql("""
                INSERT INTO ost_thread_entry (thread_id, user_id, type, title, body, poster, source, created, updated)
                VALUES (:thread_id, :user_id, :type, :title, :body, :poster, 'API', NOW(), NOW())
                """), {
                    "thread_id": thread_id,
                    # A message (M) is posted by the ticket's requester, as in osTicket: an entry
                    # with neither user_id nor staff_id breaks the agent panel's ticket view on
                    # some osTicket installs. Other types keep no user.
                    "user_id": requester_id if entry_type == "M" else 0,
                    "type": entry_type,
                    "title": message.title or "",
                    "body": message.body,
                    "poster": message.poster or "API",
                }).lastrowid

            conn.execute(_sql("""
                UPDATE ost_thread
                SET lastmessage = NOW(), lastresponse = NOW()
                WHERE id = :thread_id
                """), {"thread_id": thread_id})
            # lastupdate is the agent panel's "Last Updated" column, set by osTicket on a new message.
            conn.execute(
                _sql("UPDATE ost_ticket SET updated = NOW(), lastupdate = NOW() WHERE ticket_id = :ticket_id"),
                {"ticket_id": ticket_id})

            reopened = (entry_type == "M" and message.reopen and ticket["state"] == "closed")
            if reopened:
                _reopen_ticket(conn, ticket_id, ticket)

            return {"thread_id": thread_id, "entry_id": entry_id, "reopened": reopened}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="An internal error occurred while adding the message.") from e


@app.post("/tickets/{ticket_id}/message", dependencies=[Depends(verify_token)], tags=["Tickets"],
          response_model=MessageResponse, deprecated=True)
def add_message_deprecated(ticket_id: int, message: MessageCreate):
    """Deprecated: use `POST /tickets/{ticket_id}/messages` instead."""
    return add_message(ticket_id, message)


@app.patch("/tickets/{ticket_id}/status", dependencies=[Depends(verify_token)], tags=["Tickets"],
           response_model=UpdateResponse)
def update_ticket_status(ticket_id: int, payload: StatusUpdateRequest):
    """Update a ticket's status."""
    with _get_engine().begin() as conn:
        result = conn.execute(
            _sql("UPDATE ost_ticket SET status_id = :status_id, updated = NOW(), lastupdate = NOW() WHERE ticket_id = :id"),
            {"status_id": payload.status_id, "id": ticket_id}
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        return {"status": "updated"}


@app.put("/tickets/{ticket_id}/status", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=UpdateResponse, deprecated=True)
def update_ticket_status_put_deprecated(ticket_id: int, payload: StatusUpdateRequest):
    """Deprecated: use `PATCH /tickets/{ticket_id}/status` instead."""
    return update_ticket_status(ticket_id, payload)


@app.patch("/tickets/{ticket_id}/department", dependencies=[Depends(verify_token)], tags=["Tickets"],
           response_model=UpdateResponse)
def update_ticket_department(ticket_id: int, payload: DepartmentUpdateRequest):
    """Update the department assigned to a ticket."""
    with _get_engine().begin() as conn:
        result = conn.execute(
            _sql("UPDATE ost_ticket SET dept_id = :dept_id, updated = NOW() WHERE ticket_id = :id"),
            {"dept_id": payload.dept_id, "id": ticket_id}
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        return {"status": "updated"}


@app.put("/tickets/{ticket_id}/department", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=UpdateResponse, deprecated=True)
def update_ticket_department_put_deprecated(ticket_id: int, payload: DepartmentUpdateRequest):
    """Deprecated: use `PATCH /tickets/{ticket_id}/department` instead."""
    return update_ticket_department(ticket_id, payload)


@app.patch("/tickets/{ticket_id}/team", dependencies=[Depends(verify_token)], tags=["Tickets"],
           response_model=UpdateResponse)
def update_ticket_team(ticket_id: int, payload: TeamUpdateRequest):
    """Update the team assigned to a ticket."""
    with _get_engine().begin() as conn:
        result = conn.execute(
            _sql("UPDATE ost_ticket SET team_id = :team_id, updated = NOW() WHERE ticket_id = :id"),
            {"team_id": payload.team_id, "id": ticket_id}
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        return {"status": "updated"}


@app.put("/tickets/{ticket_id}/team", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=UpdateResponse, deprecated=True)
def update_ticket_team_put_deprecated(ticket_id: int, payload: TeamUpdateRequest):
    """Deprecated: use `PATCH /tickets/{ticket_id}/team` instead."""
    return update_ticket_team(ticket_id, payload)


def _apply_message_entry_update(conn, ticket_id: int, entry_id: int, payload: MessageUpdateRequest):
    updates = ["updated = NOW()"]
    params = {"entry_id": entry_id}
    if payload.title is not None:
        updates.append("title = :title")
        params["title"] = payload.title
    if payload.body is not None:
        updates.append("body = :body")
        params["body"] = payload.body

    conn.execute(
        _sql(f"UPDATE ost_thread_entry SET {', '.join(updates)} WHERE id = :entry_id"),
        params
    )
    conn.execute(
        _sql("UPDATE ost_ticket SET updated = NOW() WHERE ticket_id = :ticket_id"),
        {"ticket_id": ticket_id}
    )


@app.patch("/tickets/{ticket_id}/messages/{entry_id}", dependencies=[Depends(verify_token)], tags=["Tickets"],
           response_model=UpdateResponse)
def update_ticket_message_entry(ticket_id: int, entry_id: int, payload: MessageUpdateRequest):
    """Update a specific message entry on a ticket's thread."""
    if payload.title is None and payload.body is None:
        raise HTTPException(status_code=400, detail="At least one of title or body must be provided.")

    with _get_engine().begin() as conn:
        exists = conn.execute(
            _sql("""
                SELECT 1
                FROM ost_thread_entry te
                JOIN ost_thread th ON te.thread_id = th.id
                WHERE th.object_id = :ticket_id AND th.object_type = 'T' AND te.id = :entry_id
            """),
            {"ticket_id": ticket_id, "entry_id": entry_id}
        ).scalar_one_or_none()
        if exists is None:
            raise HTTPException(status_code=404, detail="Ticket or message not found.")

        _apply_message_entry_update(conn, ticket_id, entry_id, payload)
        return {"status": "updated"}


@app.put("/tickets/{ticket_id}/messages/{entry_id}", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=UpdateResponse, deprecated=True)
def update_ticket_message_entry_put_deprecated(ticket_id: int, entry_id: int, payload: MessageUpdateRequest):
    """Deprecated: use `PATCH /tickets/{ticket_id}/messages/{entry_id}` instead."""
    return update_ticket_message_entry(ticket_id, entry_id, payload)


@app.put("/tickets/{ticket_id}/message", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=UpdateResponse, deprecated=True)
def update_ticket_message(ticket_id: int, payload: MessageUpdateRequest):
    """
    Deprecated: use `PATCH /tickets/{ticket_id}/messages/{entry_id}` instead.

    Update the latest message entry on a ticket thread.
    """
    if payload.title is None and payload.body is None:
        raise HTTPException(status_code=400, detail="At least one of title or body must be provided.")

    with _get_engine().begin() as conn:
        entry = conn.execute(
            _sql("""
                SELECT te.id
                FROM ost_thread_entry te
                JOIN ost_thread th ON te.thread_id = th.id
                WHERE th.object_id = :ticket_id AND th.object_type = 'T'
                ORDER BY te.id DESC
                LIMIT 1
            """),
            {"ticket_id": ticket_id}
        ).scalar_one_or_none()
        if entry is None:
            raise HTTPException(status_code=404, detail="Ticket not found or has no thread entries.")

        _apply_message_entry_update(conn, ticket_id, entry, payload)
        return {"status": "updated"}


@app.patch("/tickets/{ticket_id}/attachments/{file_id}", dependencies=[Depends(verify_token)], tags=["Tickets"],
           response_model=UpdateResponse)
async def update_ticket_attachment(ticket_id: int, file_id: int, file: UploadFile = File(...)):
    """Replace the contents of an existing attachment on a ticket."""
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"File too large. Maximum allowed size is {MAX_UPLOAD_MB} MB.")

    f_hash = base64.b64encode(hashlib.sha256(data).digest()).decode()

    try:
        with _get_engine().begin() as conn:
            attachment = conn.execute(
                _sql("""
                    SELECT a.object_id
                    FROM ost_attachment a
                    JOIN ost_thread_entry te ON te.id = a.object_id
                    JOIN ost_thread th ON th.id = te.thread_id
                    WHERE a.file_id = :file_id AND a.type = 'H' AND th.object_id = :ticket_id AND th.object_type = 'T'
                """),
                {"file_id": file_id, "ticket_id": ticket_id}
            ).scalar_one_or_none()
            if attachment is None:
                raise HTTPException(status_code=404, detail="Attachment not found for this ticket.")

            conn.execute(
                _sql("""
                    UPDATE ost_file
                    SET ft = :ft, type = :file_type, size = :size, name = :name, `key` = :key, signature = :sig
                    WHERE id = :file_id
                """),
                {
                    "ft": "T",
                    "file_type": file.content_type,
                    "size": len(data),
                    "name": file.filename,
                    "key": f_hash[:32],
                    "sig": f_hash,
                    "file_id": file_id,
                }
            )
            conn.execute(
                _sql("DELETE FROM ost_file_chunk WHERE file_id = :file_id AND chunk_id = 0"),
                {"file_id": file_id}
            )
            conn.execute(
                _sql("INSERT INTO ost_file_chunk (file_id, chunk_id, filedata) VALUES (:file_id, 0, :data)"),
                {"file_id": file_id, "data": data}
            )
            conn.execute(
                _sql("UPDATE ost_ticket SET updated = NOW() WHERE ticket_id = :ticket_id"),
                {"ticket_id": ticket_id}
            )
            return {"status": "updated"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="An internal error occurred while updating the attachment.") from e


@app.put("/tickets/{ticket_id}/attachments/{file_id}", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=UpdateResponse, deprecated=True)
async def update_ticket_attachment_put_deprecated(ticket_id: int, file_id: int, file: UploadFile = File(...)):
    """Deprecated: use `PATCH /tickets/{ticket_id}/attachments/{file_id}` instead."""
    return await update_ticket_attachment(ticket_id, file_id, file)


@app.put("/tickets/{ticket_id}/attachment/{file_id}", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=UpdateResponse, deprecated=True)
async def update_ticket_attachment_deprecated(ticket_id: int, file_id: int, file: UploadFile = File(...)):
    """Deprecated: use `PATCH /tickets/{ticket_id}/attachments/{file_id}` instead."""
    return await update_ticket_attachment(ticket_id, file_id, file)


@app.put("/tickets/{ticket_id}/closed", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=CloseResponse)
def close_ticket(ticket_id: int):
    """
    Close a ticket.

    This is a convenience endpoint that sets the ticket's status to 'closed' (typically status_id 3)
    and updates its `closed`, `updated` and `lastupdate` timestamps.
    """
    with _get_engine().begin() as conn:
        closed_status_id = _get_status_id(conn, "closed")

        result = conn.execute(
            _sql("UPDATE ost_ticket SET status_id = :status_id, closed = NOW(), updated = NOW(), lastupdate = NOW() WHERE ticket_id = :id"),
            {"status_id": closed_status_id, "id": ticket_id}
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Ticket not found.")

        return {"status": "closed"}


@app.put("/tickets/{ticket_id}/close", dependencies=[Depends(verify_token)], tags=["Tickets"],
         response_model=CloseResponse, deprecated=True)
def close_ticket_deprecated(ticket_id: int):
    """Deprecated: use `PUT /tickets/{ticket_id}/closed` instead."""
    return close_ticket(ticket_id)


@app.get("/", include_in_schema=False)
async def redirect_to_docs(request: Request):  # pragma: no cover
    return RedirectResponse(url=f"{request.scope.get('root_path', '')}/redoc")


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    # Load .env file for direct script execution
    load_dotenv()
    port = int(os.environ.get("PORT", 8080))
    root_path = os.environ.get("ROOT_PATH", "")
    uvicorn.run(app, host="0.0.0.0", port=port, root_path=root_path)
