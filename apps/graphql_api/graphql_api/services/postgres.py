import contextlib
import os
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from crawler_common.wikipathways.gmt import normalize_organism
from crawler_common.wikipathways.tables import gmt_import, pathway, pathway_gene
from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine, inspect, select, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import ProgrammingError

DEFAULT_DATABASE_URL = "postgresql+psycopg2://postgres:postgres@localhost:5433/xml-data"
DEFAULT_SCHEMA = "public"
DEFAULT_MAX_ROWS = 500
DEFAULT_READ_ONLY = True


@dataclass(frozen=True, slots=True)
class PostgresMcpSettings:
    database_url: str
    default_schema: str
    max_rows: int
    read_only: bool


APP_DIR = Path(__file__).resolve().parents[2]
load_dotenv(APP_DIR / ".env")
load_dotenv(APP_DIR.parent.parent / ".env")


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _build_database_url() -> str:
    url_env = os.getenv("POSTGRES_DATABASE_URL") or os.getenv("POSTGRES_URL")
    if url_env:
        return url_env

    host = os.getenv("POSTGRES_HOST")
    if host:
        port = int(os.getenv("POSTGRES_PORT", "5433"))
        db = os.getenv("POSTGRES_DB", "xml")
        user = os.getenv("POSTGRES_USER", "postgres")
        password = os.getenv("POSTGRES_PASSWORD", "postgres")
        return str(
            URL.create(
                drivername="postgresql+psycopg2",
                username=user,
                password=password,
                host=host,
                port=port,
                database=db,
            )
        )

    return DEFAULT_DATABASE_URL


def load_settings() -> PostgresMcpSettings:
    return PostgresMcpSettings(
        database_url=_build_database_url(),
        default_schema=os.getenv("POSTGRES_SCHEMA", DEFAULT_SCHEMA),
        max_rows=_env_int("POSTGRES_MAX_ROWS", DEFAULT_MAX_ROWS),
        read_only=_env_bool("POSTGRES_READ_ONLY", DEFAULT_READ_ONLY),
    )


class PostgresService:
    def __init__(
        self, settings: PostgresMcpSettings, engine: Engine | None = None
    ) -> None:
        self._settings = settings
        self._engine = engine or create_engine(settings.database_url)

    @property
    def engine(self) -> Engine:
        return self._engine

    def list_tables(self, schema_name: str | None = None) -> dict[str, Any]:
        schema = schema_name or self._settings.default_schema
        inspector = inspect(self._engine)

        table_names = [
            t for t in inspector.get_table_names(schema=schema) if not t.startswith("_")
        ]
        tables_info = []

        # Bulk fetch estimated row counts from pg_class if PostgreSQL
        estimates: dict[str, int] = {}
        try:
            with self._engine.connect() as conn:
                stats_res = conn.execute(
                    text(
                        "SELECT relname, GREATEST(reltuples::bigint, 0) "
                        "FROM pg_class JOIN pg_namespace ON "
                        "pg_namespace.oid = pg_class.relnamespace "
                        "WHERE nspname = :schema AND relkind = 'r' AND reltuples >= 0"
                    ),
                    {"schema": schema},
                )
                estimates = {row[0]: int(row[1]) for row in stats_res}
        except Exception:
            estimates = {}

        with self._engine.connect() as conn:
            for table_name in table_names:
                columns = [
                    c
                    for c in inspector.get_columns(table_name, schema=schema)
                    if not c["name"].startswith("_")
                ]
                pk = inspector.get_pk_constraint(table_name, schema=schema)

                row_count: int | None = estimates.get(table_name)
                if row_count is None:
                    try:
                        count_res = conn.execute(
                            text(f'SELECT COUNT(*) FROM "{schema}"."{table_name}"')
                        ).scalar()
                        row_count = int(count_res) if count_res is not None else 0
                    except Exception:
                        row_count = None

                tables_info.append(
                    {
                        "table_name": table_name,
                        "schema": schema,
                        "column_count": len(columns),
                        "primary_key": pk.get("constrained_columns", []),
                        "row_count": row_count,
                        "resource_uri": f"postgres://table/{table_name}",
                    }
                )

        return {
            "schema": schema,
            "table_count": len(tables_info),
            "tables": tables_info,
        }

    def list_views(self, schema_name: str | None = None) -> dict[str, Any]:
        schema = schema_name or self._settings.default_schema
        inspector = inspect(self._engine)

        view_names = set(inspector.get_view_names(schema=schema))
        if hasattr(inspector, "get_materialized_view_names"):
            with contextlib.suppress(Exception):
                view_names.update(inspector.get_materialized_view_names(schema=schema))

        views_info = []

        for view_name in sorted(view_names):
            try:
                columns = inspector.get_columns(view_name, schema=schema)
            except Exception:
                columns = []
            views_info.append(
                {
                    "view_name": view_name,
                    "schema": schema,
                    "column_count": len(columns),
                    "columns": [col["name"] for col in columns],
                    "resource_uri": f"postgres://view/{view_name}",
                }
            )

        return {
            "schema": schema,
            "view_count": len(views_info),
            "views": views_info,
        }

    def query_view(
        self,
        view_name: str,
        schema_name: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        schema = schema_name or self._settings.default_schema
        inspector = inspect(self._engine)

        all_views = set(inspector.get_view_names(schema=schema))
        if hasattr(inspector, "get_materialized_view_names"):
            with contextlib.suppress(Exception):
                all_views.update(inspector.get_materialized_view_names(schema=schema))

        if view_name not in all_views and not inspector.has_table(
            view_name, schema=schema
        ):
            raise ValueError(f"View or table '{schema}.{view_name}' does not exist.")

        effective_limit = self._coerce_limit(limit)
        preparer = self._engine.dialect.identifier_preparer
        query = text(
            f"SELECT * FROM {preparer.quote(schema)}.{preparer.quote(view_name)} "
            "LIMIT :limit OFFSET :offset"
        )

        with self._engine.connect() as conn:
            result = conn.execute(
                query, {"limit": effective_limit, "offset": max(0, offset)}
            )
            rows = [
                {col: self._serialize_value(val) for col, val in row._mapping.items()}
                for row in result
            ]

        return {
            "schema": schema,
            "view_name": view_name,
            "limit": effective_limit,
            "offset": offset,
            "count": len(rows),
            "rows": rows,
        }

    def get_wikipathways(
        self,
        wpid: str | None = None,
        organism: str | None = None,
        gene_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List pathways in the latest imported GMT snapshots."""
        query = select(
            pathway.c.wpid,
            pathway.c.name,
            pathway.c.organism,
            pathway.c.revision,
            gmt_import.c.release,
            gmt_import.c.run_id,
        ).select_from(pathway.join(gmt_import))
        if wpid is not None:
            query = query.where(pathway.c.wpid == wpid.strip().upper())
        if organism is not None:
            query = query.where(pathway.c.organism == normalize_organism(organism))
        if gene_id is not None:
            membership = select(1).where(
                pathway_gene.c.organism == pathway.c.organism,
                pathway_gene.c.wpid == pathway.c.wpid,
                pathway_gene.c.gene_id == gene_id.strip(),
            )
            query = query.where(membership.exists())
        query = (
            query.order_by(pathway.c.wpid, pathway.c.organism)
            .limit(self._coerce_limit(limit))
            .offset(max(0, offset))
        )
        try:
            with self._engine.connect() as conn:
                return [dict(row) for row in conn.execute(query).mappings()]
        except ProgrammingError as exc:
            # The opt-in schema does not exist until the first import.
            if getattr(exc.orig, "pgcode", None) == "42P01":
                return []
            raise

    def get_uniprot_summary(
        self,
        query: str | None = None,
        accession: str | None = None,
        taxid: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search or list UniProt entries using mv_uniprot_entry_overview or v_uniprot_entry_summary."""
        effective_limit = self._coerce_limit(limit)
        inspector = inspect(self._engine)
        is_postgres = self._engine.dialect.name == "postgresql"
        like_op = "ILIKE" if is_postgres else "LIKE"

        target_schema = (
            "uniprot"
            if "uniprot" in inspector.get_schema_names()
            else self._settings.default_schema
        )
        view_name = "mv_uniprot_entry_overview"
        all_views = set(inspector.get_view_names(schema=target_schema))
        if hasattr(inspector, "get_materialized_view_names"):
            with contextlib.suppress(Exception):
                all_views.update(
                    inspector.get_materialized_view_names(schema=target_schema)
                )

        if view_name not in all_views and "v_uniprot_entry_summary" in all_views:
            view_name = "v_uniprot_entry_summary"

        clauses: list[str] = []
        params: dict[str, Any] = {"limit": effective_limit, "offset": max(0, offset)}

        if accession:
            clauses.append("primary_accession = :acc")
            params["acc"] = accession.strip()

        if taxid:
            clauses.append("taxid = :taxid")
            params["taxid"] = taxid.strip()

        if query and query.strip():
            clauses.append(
                f"(primary_accession {like_op} :q OR entry_name {like_op} :q OR protein_name {like_op} :q "
                f"OR organism_name {like_op} :q OR gene_names {like_op} :q)"
            )
            params["q"] = f"%{query.strip()}%"

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = text(
            f'SELECT * FROM "{target_schema}"."{view_name}"'
            f"{where_sql} LIMIT :limit OFFSET :offset"
        )

        with self._engine.connect() as conn:
            result = conn.execute(sql, params)
            rows = [
                {col: self._serialize_value(val) for col, val in row._mapping.items()}
                for row in result
            ]

        return {
            "query": query,
            "count": len(rows),
            "rows": rows,
        }

    def get_bioproject_summary(
        self,
        query: str | None = None,
        accession: str | None = None,
        taxid: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search or list BioProject projects using mv_bioproject_overview."""
        effective_limit = self._coerce_limit(limit)
        inspector = inspect(self._engine)
        is_postgres = self._engine.dialect.name == "postgresql"
        like_op = "ILIKE" if is_postgres else "LIKE"

        target_schema = (
            "bioproject"
            if "bioproject" in inspector.get_schema_names()
            else self._settings.default_schema
        )
        view_name = "mv_bioproject_overview"

        clauses: list[str] = []
        params: dict[str, Any] = {"limit": effective_limit, "offset": max(0, offset)}

        if accession:
            clauses.append("accession = :acc")
            params["acc"] = accession.strip()

        if taxid:
            clauses.append("taxid = :taxid")
            params["taxid"] = taxid.strip()

        if query and query.strip():
            clauses.append(
                f"(accession {like_op} :q OR project_name {like_op} :q OR project_title {like_op} :q "
                f"OR organism_name {like_op} :q OR supergroup {like_op} :q)"
            )
            params["q"] = f"%{query.strip()}%"

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = text(
            f'SELECT * FROM "{target_schema}"."{view_name}"'
            f"{where_sql} LIMIT :limit OFFSET :offset"
        )

        with self._engine.connect() as conn:
            result = conn.execute(sql, params)
            rows = [
                {col: self._serialize_value(val) for col, val in row._mapping.items()}
                for row in result
            ]

        return {
            "query": query,
            "count": len(rows),
            "rows": rows,
        }

    def get_bioproject_publications(
        self,
        accession: str | None = None,
        pubmed_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Query BioProject publications using mv_bioproject_publications."""
        effective_limit = self._coerce_limit(limit)
        inspector = inspect(self._engine)

        target_schema = (
            "bioproject"
            if "bioproject" in inspector.get_schema_names()
            else self._settings.default_schema
        )
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": effective_limit}

        if accession:
            clauses.append("accession = :acc")
            params["acc"] = accession.strip()

        if pubmed_id:
            clauses.append("pubmed_id = :pmid")
            params["pmid"] = pubmed_id.strip()

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = text(
            f'SELECT * FROM "{target_schema}"."mv_bioproject_publications"'
            f"{where_sql} LIMIT :limit"
        )

        with self._engine.connect() as conn:
            result = conn.execute(sql, params)
            rows = [
                {col: self._serialize_value(val) for col, val in row._mapping.items()}
                for row in result
            ]

        return {
            "count": len(rows),
            "rows": rows,
        }

    def get_uniprot_cross_references(
        self,
        accession: str | None = None,
        database_type: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Query UniProt cross-references using mv_uniprot_cross_references."""
        effective_limit = self._coerce_limit(limit)
        inspector = inspect(self._engine)
        is_postgres = self._engine.dialect.name == "postgresql"
        like_op = "ILIKE" if is_postgres else "LIKE"

        target_schema = (
            "uniprot"
            if "uniprot" in inspector.get_schema_names()
            else self._settings.default_schema
        )
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": effective_limit}

        if accession:
            clauses.append("primary_accession = :acc")
            params["acc"] = accession.strip()

        if database_type:
            clauses.append(f"database_type {like_op} :db_type")
            params["db_type"] = database_type.strip()

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = text(
            f'SELECT * FROM "{target_schema}"."mv_uniprot_cross_references"'
            f"{where_sql} LIMIT :limit"
        )

        with self._engine.connect() as conn:
            result = conn.execute(sql, params)
            rows = [
                {col: self._serialize_value(val) for col, val in row._mapping.items()}
                for row in result
            ]

        return {
            "count": len(rows),
            "rows": rows,
        }

    def describe_table(
        self, table_name: str, schema_name: str | None = None
    ) -> dict[str, Any]:
        schema = schema_name or self._settings.default_schema
        inspector = inspect(self._engine)

        if not inspector.has_table(table_name, schema=schema) or table_name.startswith(
            "_"
        ):
            raise ValueError(f"Table '{schema}.{table_name}' does not exist.")

        columns_raw = inspector.get_columns(table_name, schema=schema)
        pk = inspector.get_pk_constraint(table_name, schema=schema)
        fks_raw = inspector.get_foreign_keys(table_name, schema=schema)
        indexes_raw = inspector.get_indexes(table_name, schema=schema)

        columns = [
            {
                "name": col["name"],
                "type": str(col["type"]),
                "nullable": col.get("nullable", True),
                "default": str(col.get("default"))
                if col.get("default") is not None
                else None,
                "autoincrement": col.get("autoincrement", False),
            }
            for col in columns_raw
            if not col["name"].startswith("_")
        ]

        foreign_keys = [
            {
                "constrained_columns": fk.get("constrained_columns", []),
                "referred_schema": fk.get("referred_schema") or schema,
                "referred_table": fk.get("referred_table"),
                "referred_columns": fk.get("referred_columns", []),
            }
            for fk in fks_raw
        ]

        indexes = [
            {
                "name": idx.get("name"),
                "column_names": idx.get("column_names", []),
                "unique": idx.get("unique", False),
            }
            for idx in indexes_raw
        ]

        return {
            "schema": schema,
            "table_name": table_name,
            "primary_key": pk.get("constrained_columns", []),
            "columns": columns,
            "foreign_keys": foreign_keys,
            "indexes": indexes,
        }

    def read_table(
        self,
        table_name: str,
        schema_name: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        schema = schema_name or self._settings.default_schema
        inspector = inspect(self._engine)

        if not inspector.has_table(table_name, schema=schema):
            raise ValueError(f"Table '{schema}.{table_name}' does not exist.")

        effective_limit = self._coerce_limit(limit)

        query = text(
            f'SELECT * FROM "{schema}"."{table_name}" LIMIT :limit OFFSET :offset'
        )

        with self._engine.connect() as conn:
            result = conn.execute(
                query, {"limit": effective_limit, "offset": max(0, offset)}
            )
            rows = [
                {col: self._serialize_value(val) for col, val in row._mapping.items()}
                for row in result
            ]

        return {
            "schema": schema,
            "table_name": table_name,
            "limit": effective_limit,
            "offset": offset,
            "count": len(rows),
            "rows": rows,
        }

    def execute_query(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        cleaned_sql = sql.strip().strip(";")
        lowercased_sql = cleaned_sql.lower()

        if self._settings.read_only:
            if not (
                lowercased_sql.startswith("select") or lowercased_sql.startswith("with")
            ):
                raise PermissionError(
                    "Only SELECT or WITH queries are allowed when "
                    "POSTGRES_READ_ONLY is enabled."
                )

            forbidden_keywords = {
                "insert",
                "update",
                "delete",
                "drop",
                "alter",
                "create",
                "truncate",
            }
            words = set(lowercased_sql.split())
            matched_forbidden = words.intersection(forbidden_keywords)
            if matched_forbidden:
                kw_str = ", ".join(sorted(matched_forbidden))
                raise PermissionError(f"Query contains forbidden keyword(s): {kw_str}")

        effective_limit = self._coerce_limit(limit)

        if "limit" not in lowercased_sql:
            final_sql = f"{cleaned_sql} LIMIT {effective_limit}"
        else:
            final_sql = cleaned_sql

        with self._engine.connect() as conn:
            result = conn.execute(text(final_sql), params or {})
            if result.returns_rows:
                rows = [
                    {
                        col: self._serialize_value(val)
                        for col, val in row._mapping.items()
                    }
                    for row in result
                ]
                return {
                    "count": len(rows),
                    "rows": rows,
                }

            return {
                "count": 0,
                "rows": [],
            }

    def _coerce_limit(self, requested_limit: int | None) -> int:
        if requested_limit is None or requested_limit <= 0:
            return self._settings.max_rows
        return min(requested_limit, self._settings.max_rows)

    def _serialize_value(self, val: Any) -> Any:
        if isinstance(val, (datetime, date)):
            return val.isoformat()
        if isinstance(val, (Decimal, UUID)):
            return str(val)
        if isinstance(val, bytes):
            return val.hex()
        return val


settings = load_settings()
service = PostgresService(settings)
