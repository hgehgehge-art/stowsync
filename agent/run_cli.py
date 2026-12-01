"""터미널에서 에이전트 그래프 실행 (Studio 없이 확인·예비 시연용).

    python -m agent.run_cli                       # 대표 지연 시나리오, 승인 단계에서 직접 입력
    python -m agent.run_cli --scenario uncertain  # 입력 품질 낮음 → 보류
    python -m agent.run_cli --scenario on_time    # 영향 없음 → 유지
    python -m agent.run_cli --auto                # 승인 자동
"""
import argparse
import json
import time
import uuid

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from agent.graph import SCENARIOS, build

C = {"node": "\033[96m", "ask": "\033[95m", "dim": "\033[90m", "b": "\033[1m", "x": "\033[0m"}


def stream(graph, payload, cfg, pause):
    for chunk in graph.stream(payload, cfg, stream_mode="updates"):
        for node, update in chunk.items():
            if node == "__interrupt__":
                continue
            for line in (update or {}).get("timeline", []):
                print(f"{C['node']}{node:<20}{C['x']}│ {line}")
                time.sleep(pause)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", default="delay", choices=list(SCENARIOS))
    p.add_argument("--auto", action="store_true")
    p.add_argument("--pause", type=float, default=0.7)
    a = p.parse_args()
    graph = build(MemorySaver())
    cfg = {"configurable": {"thread_id": str(uuid.uuid4())}}
    print(f"\n{C['b']}StowSync 에이전트 · {SCENARIOS[a.scenario]}{C['x']}\n")
    stream(graph, {"scenario": a.scenario}, cfg, a.pause)
    state = graph.get_state(cfg)
    if state.next:  # 승인 대기
        ask = state.tasks[0].interrupts[0].value
        print(f"\n{C['ask']}승인 요청 · 추천 {ask['recommended']}{C['x']}")
        for o in ask["options"]:
            print(f"  [{o['index']}] {o['name']:<10} 하차 완료까지 {o['work_min']}분 · {o['positions']}")
        ans = "y" if a.auto else input(f"{C['ask']}승인? (y / n / 대안 번호) {C['x']}").strip()
        resume = {"approve": True, "option": int(ans)} if ans.isdigit() else ans
        print()
        stream(graph, Command(resume=resume), cfg, a.pause)
    final = graph.get_state(cfg).values
    if final.get("comparison"):
        print(f"\n{C['dim']}{json.dumps(final['comparison'], ensure_ascii=False, indent=1)}{C['x']}")
    print()


if __name__ == "__main__":
    main()
