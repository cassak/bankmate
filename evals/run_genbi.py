"""Eval GenBI: execution accuracy агента на эталонных вопросах.

Каждый вопрос проходит через полного агента (роутер → SQL → выполнение), результат
сравнивается с результатом эталонного SQL. Совпадение — по значениям, без учёта имён и
порядка колонок; лишние колонки у агента допустимы (например, id вместе с названием).

    docker compose exec api python evals/run_genbi.py [--only id1,id2] [--model qwen2.5:7b]
"""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path


def norm(v) -> str:
    """Значение в сравнимом виде; период «1993-01-01» (date_trunc year) ≡ 1993."""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int | float):
        return f"{round(float(v), 1):g}"
    s = str(v).strip().lower()
    if re.fullmatch(r"\d{4}-01-01", s):
        return s[:4]
    if re.fullmatch(r"\d{4}-\d{2}-01", s):
        return s[:7]
    return s


def rows_match(expected: list[list], actual: list[list]) -> bool:
    """Каждой эталонной строке — своя строка агента, содержащая все её значения."""
    if len(expected) != len(actual):
        return False
    remaining = [Counter(norm(v) for v in r) for r in actual]
    for row in expected:
        need = Counter(norm(v) for v in row)
        idx = next((i for i, have in enumerate(remaining) if not need - have), None)
        if idx is None:
            return False
        remaining.pop(idx)
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="ids через запятую")
    ap.add_argument("--model", help="переопределить LLM_MODEL/LLM_MODEL_KK для прогона")
    args = ap.parse_args()
    if args.model:
        os.environ["LLM_MODEL"] = os.environ["LLM_MODEL_KK"] = args.model

    from bankmate.agent import graph as agent
    from bankmate.genbi import executor

    cases = [json.loads(line) for line in Path(__file__).with_name("genbi.jsonl").read_text().splitlines() if line]
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in keep]

    g = agent.get_graph()
    passed, times = 0, []
    for c in cases:
        expected = executor.execute(c["sql"]).rows
        t = time.time()
        state = agent.run(g, c["q"], [])
        times.append(time.time() - t)
        result = state.get("sql_result")
        ok = state.get("route") == "sql" and result is not None and rows_match(expected, result["rows"])
        passed += ok
        mark = "✓" if ok else "✗"
        print(f"{mark} {c['id']:<24} {times[-1]:5.1f}s  route={state.get('route')}")
        if not ok:
            print(f"    expected: {expected[:5]}")
            print(f"    actual:   {(result or {}).get('rows', [])[:5]}  error={state.get('sql_error')}")
            print(f"    sql:      {' '.join((state.get('sql') or '').split())[:300]}")
    print(f"\nexecution accuracy: {passed}/{len(cases)} = {passed / len(cases):.0%}, "
          f"avg {sum(times) / len(times):.1f}s/question")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
