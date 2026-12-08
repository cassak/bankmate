"""Eval инструментов банковских систем (MCP): маршрут, выбор инструмента и аргументов.

Каждый вопрос проходит через полного агента. Проверяется, что роутер выбрал "tools", агент
вызвал ожидаемые инструменты с ожидаемыми аргументами (лишние аргументы и лишние вызовы
чтения допустимы), а действия, меняющие данные, остановились на подтверждении. Подтверждение
в eval всегда отклоняется — тикеты и блокировки не создаются.

    docker compose exec api python evals/run_tools.py [--only id1,id2]
"""

import argparse
import json
import sys
import time
from pathlib import Path
from uuid import uuid4

from bankmate.agent.graph import get_graph, resume_stream, run_stream

CASES = Path(__file__).with_name("tools.jsonl")


def matches(expected: dict, actual: dict) -> bool:
    return all(str(actual.get(k)) == str(v) for k, v in expected.items())


def run_case(graph, case: dict) -> tuple[bool, str]:
    thread = str(uuid4())
    route, calls, approval = None, [], None
    for ev in run_stream(graph, case["question"], [], thread_id=thread):
        if ev.type == "route":
            route = ev.data["route"]
        elif ev.type == "tool":
            calls.append((ev.data["name"], ev.data["args"]))
        elif ev.type == "approval":
            approval = ev.data
    if approval:  # действие на подтверждении: учитываем его вызов и отклоняем
        calls.append((approval["tool"], approval["args"]))
        list(resume_stream(graph, thread, approved=False))

    problems = []
    if route != "tools":
        problems.append(f"route={route}")
    for name, args in case["calls"]:
        if not any(n == name and matches(args, a) for n, a in calls):
            problems.append(f"no {name}({json.dumps(args, ensure_ascii=False)})")
    if bool(case.get("approval")) != bool(approval):
        problems.append(f"approval={'yes' if approval else 'no'}")
    detail = "; ".join(problems) or "ok"
    got = ", ".join(f"{n}({json.dumps(a, ensure_ascii=False)})" for n, a in calls)
    return not problems, f"{detail}\n    calls: {got or '—'}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", help="id через запятую")
    args = parser.parse_args()
    cases = [json.loads(line) for line in CASES.read_text().splitlines() if line.strip()]
    if args.only:
        cases = [c for c in cases if c["id"] in args.only.split(",")]

    graph = get_graph()
    passed, total_time = 0, 0.0
    for case in cases:
        t = time.time()
        ok, detail = run_case(graph, case)
        dt = time.time() - t
        total_time += dt
        passed += ok
        print(f"{'✓' if ok else '✗'} {case['id']:<16} {dt:5.1f}s  {detail if not ok else ''}")
    n = len(cases)
    print(f"\ntool accuracy: {passed}/{n} = {passed / n:.0%}, avg {total_time / n:.1f}s/question")
    sys.exit(0 if passed == n else 1)


if __name__ == "__main__":
    main()
