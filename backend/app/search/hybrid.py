"""Hybrid search in one parameterized SQL statement.

`kw`: websearch_to_tsquery('simple', :q), which parses any user text safely (never to_tsquery on
raw input), ranked by ts_rank_cd, top 50. `vec`: cosine distance over the HNSW index, top 50.
Reciprocal Rank Fusion (1 / (60 + rank)), then the structured filters, one hit per invoice (or
per document for pages no single invoice covers), keyset pagination on (score, chunk id).
Snippets come from ts_headline with \\u0002/\\u0003 markers, never HTML. With no query text it is
a filtered invoice list, newest first. Filter SQL fragments are constants; values are bound.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.normalize import normalize_supplier

Mode = Literal["hybrid", "keyword", "semantic"]
TOP_K = 50
RRF_K = 60
HEADLINE = (
    'StartSel=\x02, StopSel=\x03, MaxFragments=2, MaxWords=18, MinWords=6, FragmentDelimiter=" … "'
)


@dataclass(frozen=True)
class SearchFilters:
    supplier: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    currency: str | None = None
    status: str | None = None
    review_status: str | None = None
    batch_id: UUID | None = None


@dataclass(frozen=True)
class Hit:
    document_id: UUID
    invoice_id: UUID | None
    page_no: int | None
    original_filename: str
    document_status: str
    invoice_number: str | None
    supplier_name: str | None
    invoice_date: date | None
    total: Decimal | None
    currency: str | None
    review_status: str | None
    snippet: str | None
    score: Decimal | None
    cursor_key: tuple[Any, ...]


@dataclass
class SearchPage:
    hits: list[Hit] = field(default_factory=list)
    more: bool = False


def _vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _filters(f: SearchFilters) -> tuple[list[str], dict[str, Any]]:
    """Constant SQL fragments for the filters that are set, and their bound values."""
    where: list[str] = []
    params: dict[str, Any] = {}
    supplier = normalize_supplier(f.supplier) if f.supplier else ""
    checks: list[tuple[object, str, str, object]] = [
        (supplier, "i.supplier_norm ilike :supplier escape '\\'", "supplier", _like(supplier)),
        (f.date_from, "i.invoice_date >= :date_from", "date_from", f.date_from),
        (f.date_to, "i.invoice_date <= :date_to", "date_to", f.date_to),
        (f.amount_min is not None, "i.total >= :amount_min", "amount_min", f.amount_min),
        (f.amount_max is not None, "i.total <= :amount_max", "amount_max", f.amount_max),
        (f.currency, "i.currency = :currency", "currency", f.currency),
        (f.status, "d.status = :status", "status", f.status),
        (f.review_status, "i.review_status = :review_status", "review_status", f.review_status),
        (f.batch_id, "d.batch_id = :batch_id", "batch_id", f.batch_id),
    ]
    for present, sql, name, value in checks:
        if present:
            where.append(sql)
            params[name] = value
    return where, params


_SELECT = """
  d.id as document_id, i.id as invoice_id, d.original_filename, d.status as document_status,
  i.invoice_number, i.supplier_name, i.invoice_date, i.total, i.currency, i.review_status
"""


async def search(
    session: AsyncSession,
    q: str,
    mode: Mode,
    filters: SearchFilters,
    *,
    query_vector: list[float] | None,
    limit: int,
    after: tuple[Any, ...] | None = None,
) -> SearchPage:
    where, params = _filters(filters)
    if not q.strip():
        return await _list(session, where, params, limit, after)
    use_kw = mode in ("hybrid", "keyword")
    use_vec = mode in ("hybrid", "semantic") and query_vector is not None
    filter_sql = "".join(f" and {w}" for w in where)
    params |= {
        "q": q, "use_kw": use_kw, "use_vec": use_vec, "top_k": TOP_K, "rrf_k": RRF_K,
        "qvec": _vector_literal(query_vector) if use_vec and query_vector else None,
        "headline": HEADLINE, "limit": limit + 1,
        "after_score": after[0] if after else None, "after_id": after[1] if after else None,
    }  # fmt: skip
    # Only constant fragments are interpolated (filter clauses, _SELECT); values are bound.
    sql = f"""
with q as (select websearch_to_tsquery('simple', cast(:q as text)) as query),
kw as (
  select c.id, row_number() over (order by ts_rank_cd(c.tsv, q.query) desc, c.id) as rnk
  from search_chunks c, q
  where cast(:use_kw as boolean) and c.tsv @@ q.query
  order by ts_rank_cd(c.tsv, q.query) desc, c.id
  limit :top_k
),
vec as (
  select c.id, row_number() over (
           order by c.embedding <=> cast(cast(:qvec as text) as vector), c.id) as rnk
  from search_chunks c
  where cast(:use_vec as boolean)
  order by c.embedding <=> cast(cast(:qvec as text) as vector), c.id
  limit :top_k
),
fused as (
  select id, sum(1.0 / (:rrf_k + rnk)) as score
  from (select id, rnk from kw union all select id, rnk from vec) u
  group by id
),
best as (
  select distinct on (coalesce(i.id, d.id))
         c.id as chunk_id, c.page_no, c.content, f.score, {_SELECT}
  from fused f
  join search_chunks c on c.id = f.id
  join documents d on d.id = c.document_id
  left join invoices i on i.id = c.invoice_id and i.run_no = d.run_no
  where true {filter_sql}
  order by coalesce(i.id, d.id), f.score desc, c.id desc
)
select b.*, ts_headline('simple', b.content, q.query, cast(:headline as text)) as snippet
from best b, q
where cast(:after_score as numeric) is null
   or (b.score, b.chunk_id) < (cast(:after_score as numeric), cast(:after_id as bigint))
order by b.score desc, b.chunk_id desc
limit :limit
"""  # noqa: S608
    rows = (await session.execute(text(sql), params)).mappings().all()
    hits = [_hit(r, r["snippet"], r["score"], (r["score"], r["chunk_id"])) for r in rows[:limit]]
    return SearchPage(hits=hits, more=len(rows) > limit)


async def _list(
    session: AsyncSession, where: list[str], params: dict[str, Any], limit: int,
    after: tuple[Any, ...] | None,
) -> SearchPage:  # fmt: skip
    filter_sql = "".join(f" and {w}" for w in where)
    params |= {
        "limit": limit + 1,
        "after_ts": after[0] if after else None,
        "after_id": after[1] if after else None,
    }
    # Only constant fragments are interpolated (filter clauses, _SELECT); values are bound.
    sql = f"""
select i.page_start as page_no, i.created_at, {_SELECT}
from invoices i
join documents d on d.id = i.document_id and d.run_no = i.run_no
where true {filter_sql}
  and (cast(:after_ts as timestamptz) is null
       or (i.created_at, i.id) < (cast(:after_ts as timestamptz), cast(:after_id as uuid)))
order by i.created_at desc, i.id desc
limit :limit
"""  # noqa: S608
    rows = (await session.execute(text(sql), params)).mappings().all()
    hits = [_hit(r, None, None, (r["created_at"], r["invoice_id"])) for r in rows[:limit]]
    return SearchPage(hits=hits, more=len(rows) > limit)


def _hit(r: Any, snippet: str | None, score: Decimal | None, key: tuple[Any, ...]) -> Hit:
    return Hit(
        document_id=r["document_id"], invoice_id=r["invoice_id"], page_no=r["page_no"],
        original_filename=r["original_filename"], document_status=r["document_status"],
        invoice_number=r["invoice_number"], supplier_name=r["supplier_name"],
        invoice_date=r["invoice_date"], total=r["total"], currency=r["currency"],
        review_status=r["review_status"], snippet=snippet, score=score, cursor_key=key,
    )  # fmt: skip


def cursor_payload(key: tuple[Any, ...]) -> str:
    """Hit position as text for the signed cursor: `s|score|chunk` or `t|iso|uuid`."""
    first, second = key
    if isinstance(first, datetime):
        return f"t|{first.isoformat()}|{second}"
    return f"s|{first}|{second}"


def parse_cursor_payload(payload: str) -> tuple[Any, ...]:
    kind, first, second = payload.split("|")
    if kind == "t":
        return datetime.fromisoformat(first), UUID(second)
    if kind == "s":
        return Decimal(first), int(second)
    raise ValueError("bad cursor")
