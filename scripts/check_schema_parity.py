"""يقارن أعمدة models.py بأعمدة schema.sql. يتشغّل بعد ما models.py يوصل.

    python3 check_schema_parity.py /workspace/mh-ai-work

بيقارن: اسم كل جدول، واسم كل عمود. أي اختلاف بيطلع بفشل (exit 1).
مش بيحاول يقارن الأنواع — الأنواع بتختلف بين SQLite وPostgres عن قصد.
"""

import re
import sys
from pathlib import Path


def from_sql(path: Path) -> dict[str, set[str]]:
    text = path.read_text(encoding="utf-8")
    tables: dict[str, set[str]] = {}
    for match in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\n\);", text, re.S):
        name, body = match.group(1), match.group(2)
        cols = set()
        for line in body.splitlines():
            line = line.strip().rstrip(",")
            if not line or line.startswith("--"):
                continue
            token = line.split()[0]
            if token.upper().startswith(("PRIMARY", "UNIQUE", "FOREIGN", "CONSTRAINT", "CHECK")):
                continue
            cols.add(token)
        tables[name] = cols
    return tables


def from_models(repo: Path) -> dict[str, set[str]]:
    sys.path.insert(0, str(repo / "backend"))
    from app.models import Base  # noqa: WPS433

    out: dict[str, set[str]] = {}
    for table in Base.metadata.sorted_tables:
        out[table.name] = {c.name for c in table.columns}
    return out


def main() -> int:
    repo = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    sql = from_sql(repo / "backend" / "app" / "schema.sql")
    orm = from_models(repo)

    problems = 0
    for table in sorted(set(sql) | set(orm)):
        if table not in sql:
            print(f"✗ {table}: موجود في models.py ومش في schema.sql")
            problems += 1
            continue
        if table not in orm:
            print(f"✗ {table}: موجود في schema.sql ومش في models.py")
            problems += 1
            continue
        only_sql = sql[table] - orm[table]
        only_orm = orm[table] - sql[table]
        if only_sql:
            print(f"✗ {table}: في schema.sql بس: {sorted(only_sql)}")
            problems += 1
        if only_orm:
            print(f"✗ {table}: في models.py بس: {sorted(only_orm)}")
            problems += 1

    if problems:
        print(f"\n{problems} اختلاف. الملفين لازم يتطابقوا قبل الدمج.")
        return 1
    print(f"✓ {len(sql)} جدول متطابق عمود بعمود بين schema.sql وmodels.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
