"""Card M2-07: only the retrieval module reads chunks. It is where access is enforced, so a read
anywhere else could skip the scope.

Every module under app/ is parsed. Outside app/modules/retrieval/ (and the table's definition in
sources/models.py), the Chunk model may be used only to write: `insert(Chunk)`, `delete(Chunk)`,
`update(Chunk)`, and its bookkeeping columns in WHERE clauses and the like (the ingestion
pipeline, card M2-04, checks which embedder made each document's chunks). Anything that could
read chunk content fails: `select(Chunk)`, `db.get(Chunk, ...)`, `Chunk.text`,
`Chunk.embedding`, `Chunk.search`, `Chunk.__table__`, passing Chunk around, and raw SQL naming
the chunks table.

Since card ST-01 (row-level security), code that uses Chunk outside retrieval must also switch
on chunk maintenance (`sources.models.allow_chunk_maintenance`), or its writes would see no
rows.
"""

import ast
import re
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
READERS = ("modules/retrieval/",)  # the only place allowed to read chunks
DEFINITION = "modules/sources/models.py"
BOOKKEEPING = frozenset(
    {"id", "document_id", "position", "embedding_model", "department_id", "source_type",
     "sensitivity"}
)  # fmt: skip
WRITES = frozenset({"insert", "delete", "update"})
RAW_SQL = re.compile(r"\b(from|join|into|update)\s+chunks\b|\bchunks\.\w", re.IGNORECASE)


def violations(source: str, filename: str = "<snippet>") -> list[str]:
    """Each place in `source` that could read chunks, as "file:line: what"."""
    tree = ast.parse(source, filename)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = []

    def report(node: ast.AST, what: str) -> None:
        found.append(f"{filename}:{node.lineno}: {what}")

    for node in ast.walk(tree):
        if _names_chunk(node):
            parent = parents.get(node)
            if isinstance(parent, ast.Attribute) and parent.value is node:
                if parent.attr not in BOOKKEEPING:
                    report(node, f"Chunk.{parent.attr}")
            elif not _is_write(parent, node):
                report(node, "Chunk used outside insert/delete/update")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _is_docstring(node, parents):
                continue
            if node.value.strip().lower() == "chunks" or RAW_SQL.search(node.value):
                report(node, f"string naming the chunks table: {node.value[:60]!r}")
    return found


def _names_chunk(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "Chunk"
    return isinstance(node, ast.Attribute) and node.attr == "Chunk"  # models.Chunk


def _is_write(parent: ast.AST | None, node: ast.AST) -> bool:
    if not isinstance(parent, ast.Call) or node not in parent.args:
        return False
    func = parent.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return name in WRITES


def _is_docstring(node: ast.Constant, parents: dict) -> bool:
    return isinstance(parents.get(node), ast.Expr)  # a bare string statement


def _app_modules() -> list[Path]:
    return sorted(p for p in APP.rglob("*.py") if "__pycache__" not in p.parts)


def test_only_the_retrieval_module_reads_chunks():
    problems = []
    for path in _app_modules():
        relative = path.relative_to(APP).as_posix()
        if relative.startswith(READERS) or relative == DEFINITION:
            continue
        problems += violations(path.read_text(encoding="utf-8"), f"app/{relative}")
    assert problems == [], "only app/modules/retrieval/ may read chunks:\n" + "\n".join(problems)


def needs_maintenance(source: str) -> bool:
    """Whether `source` uses Chunk (to write it, or for bookkeeping) without switching on chunk
    maintenance: under row-level security (card ST-01, migration 0007) its deletes and
    bookkeeping reads would then silently see no chunks."""
    tree = ast.parse(source)
    uses_chunk = any(_names_chunk(node) for node in ast.walk(tree))
    switches_on = any(
        isinstance(node, ast.Call)
        and (getattr(node.func, "id", None) or getattr(node.func, "attr", None))
        in ("allow_chunk_maintenance", "keep_chunk_maintenance")
        for node in ast.walk(tree)
    )
    return uses_chunk and not switches_on


def test_code_that_writes_chunks_switches_on_chunk_maintenance():
    missing = [
        f"app/{path.relative_to(APP).as_posix()}"
        for path in _app_modules()
        if not path.relative_to(APP).as_posix().startswith(READERS)
        and path.relative_to(APP).as_posix() != DEFINITION
        and needs_maintenance(path.read_text(encoding="utf-8"))
    ]
    assert missing == [], (
        "these use Chunk but never call sources.models.allow_chunk_maintenance(db), so under "
        "row-level security their deletes and bookkeeping reads would see no chunks:\n"
        + "\n".join(missing)
    )


@pytest.mark.parametrize(
    ("snippet", "needs"),
    [
        ("db.execute(delete(Chunk).where(Chunk.document_id == d))", True),
        (
            "allow_chunk_maintenance(db)\ndb.execute(delete(Chunk).where(Chunk.document_id == d))",
            False,
        ),
        ("models.allow_chunk_maintenance(db)\ndb.execute(insert(models.Chunk), rows)", False),
        ("chunks = split(text)", False),
        ("keep_chunk_maintenance(db)\ndb.execute(insert(Chunk), rows)", False),
    ],
)
def test_the_maintenance_check(snippet: str, needs: bool):
    assert needs_maintenance(snippet) is needs


def test_the_check_sees_the_gateways_own_reads():
    gateway = (APP / "modules/retrieval/gateway.py").read_text(encoding="utf-8")
    assert any("Chunk.text" in v for v in violations(gateway))


@pytest.mark.parametrize(
    "snippet",
    [
        "select(Chunk)",
        "select(Chunk.text)",
        "select(Chunk.id, Chunk.embedding)",
        "db.query(Chunk).all()",
        "db.get(Chunk, chunk_id)",
        "db.scalars(select(models.Chunk))",
        "Chunk.search.op('@@')(q)",
        "table = Chunk.__table__",
        "getattr(Chunk, 'text')",
        "def rows(model=Chunk): ...",
        "db.execute(text('SELECT text FROM chunks'))",
        "db.execute(text('select * from documents join chunks on true'))",
        "conn.exec_driver_sql('SELECT chunks.text FROM chunks')",
        "Base.metadata.tables['chunks']",
    ],
)
def test_the_check_catches_reads(snippet: str):
    assert violations(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "from app.modules.sources.models import Chunk",
        "db.execute(insert(Chunk), rows)",
        "db.execute(delete(Chunk).where(Chunk.document_id == doc_id))",
        "select(Chunk.document_id, func.array_agg(Chunk.embedding_model.distinct()))",
        '"""Only the retrieval module reads chunks; this one writes them."""',
        "chunks = split(text)",
    ],
)
def test_the_check_allows_writes_and_bookkeeping(snippet: str):
    assert violations(snippet) == [], snippet
