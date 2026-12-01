"""StowSync 에이전트 (LangGraph).

배치 결정은 기존 StowSync 엔진(services/story, services/scenario, services/sequence)이 하고,
에이전트는 변화 감지·재계산 판단, 근거 설명, 역할별 전달을 맡습니다. 최종 실행은 플래너 승인 뒤에만 합니다.

흐름:
  detect_change → assess_impact ─┬─ keep (영향 없음)
                                 ├─ hold (ETA 입력 품질 낮음)
                                 └─ recommend (엔진) → explain (LLM) → approval (interrupt)
                                        ─┬─ execute_and_compare (엔진) → dispatch (LLM)
                                         └─ rejected

LangGraph Studio:  저장소 최상위에서 `langgraph dev`
터미널 실행:        python -m agent.run_cli --scenario delay
"""
from __future__ import annotations

import operator
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, TypedDict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import interrupt  # noqa: E402

from domain.models import START_ISO  # noqa: E402
from services.eta import eta_status  # noqa: E402
from services.scenario import alternatives, plan_of  # noqa: E402
from services.story import compare_orders, start_story  # noqa: E402
from services.workflows import quadrant  # noqa: E402

# ─────────────────────────────────────────────────────────────
# 시나리오 (모두 저장소의 대표 사례 합성 데이터에서 출발)
# ─────────────────────────────────────────────────────────────
SCENARIOS = {
    "delay": "대표 컨테이너 ETA가 지연으로 갱신됨 (기본)",
    "uncertain": "같은 지연이지만 ETA 입력 품질 점수가 낮음",
    "on_time": "다른 화물 ETA 갱신, 예약 범위 안",
}
LOW_TRUST = 45  # uncertain 시나리오에서 쓰는 입력 품질 점수 (기준 min_eta_trust=65 미만)
T0 = datetime.fromisoformat(START_ISO)


def clock(sec: int | float) -> str:
    return (T0 + timedelta(seconds=int(sec))).strftime("%H:%M")


def load(scenario: str):
    """시나리오 상태를 결정적으로 다시 만듭니다. (시뮬레이터 객체는 그래프 상태에 넣지 않음)"""
    sim, story = start_story()
    target = story["focus"]
    if scenario == "uncertain":
        f = sim.forecasts[target]
        sim.forecasts[target] = replace(f, trust_score=LOW_TRUST)
    elif scenario == "on_time":
        o = sim.observe()
        target = next(c for c in sorted(sim.manual_ids)
                      if c != story["focus"] and o.forecasts.get(c)
                      and eta_status(o.containers[c], o.forecasts[c], sim.now, sim.config)[0] == "정상")
    return sim, story, target


# ─────────────────────────────────────────────────────────────
# LLM (선택): 오픈하사 등 OpenAI 호환 서버. 없거나 실패하면 템플릿 문장.
#   STOWSYNC_LLM=openai:gemma-4-31b
#   STOWSYNC_BASE_URL=https://open.hasa.re.kr/v1
#   STOWSYNC_API_KEY=...
# ─────────────────────────────────────────────────────────────
_llm = None


def _get_llm():
    global _llm
    if _llm is None and os.getenv("STOWSYNC_LLM"):
        try:
            from langchain.chat_models import init_chat_model
            kw = {"temperature": 0, "timeout": 20}
            if os.getenv("STOWSYNC_BASE_URL"):
                kw["base_url"] = os.environ["STOWSYNC_BASE_URL"]
                kw["api_key"] = os.getenv("STOWSYNC_API_KEY")
            _llm = init_chat_model(os.environ["STOWSYNC_LLM"], **kw)
        except Exception:  # noqa: BLE001
            _llm = False
    return _llm or None


def write(template: str, facts: str, task: str) -> tuple[str, str]:
    """LLM이 있으면 사실(facts)만으로 문장을 쓰게 하고, 없으면 템플릿을 씁니다. (문장, 출처)"""
    llm = _get_llm()
    if llm is None:
        return template, "template"
    prompt = (f"너는 컨테이너 야드 플래너를 돕는 에이전트다. {task}\n"
              "아래 사실에 있는 숫자와 위치만 사용하고, 새 숫자를 만들지 마라. "
              "영어 단어나 변수 이름(예: recommend, total_rehandles)을 쓰지 말고 자연스러운 한국어로만 써라. "
              f"존댓말, 2~3문장.\n\n사실:\n{facts}")
    try:
        return llm.invoke(prompt).content.strip(), "llm"
    except Exception:  # noqa: BLE001
        return template, "template"


# ─────────────────────────────────────────────────────────────
# 상태 (Studio에서 단계별로 보이도록 JSON으로만 구성)
# ─────────────────────────────────────────────────────────────
class State(TypedDict, total=False):
    scenario: Literal["delay", "uncertain", "on_time"]
    time: str
    event: dict
    assessment: dict
    route: str
    options: list
    recommended: int
    explanation: str
    approval: dict
    comparison: dict
    messages: list
    timeline: Annotated[list, operator.add]


# ── 1. 에이전트: 변화 감지 ───────────────────────────────────
def detect_change(state: State) -> dict:
    scenario = state.get("scenario") or "delay"
    sim, story, target = load(scenario)
    o = sim.observe()
    c, f = o.containers[target], o.forecasts[target]
    history = sim.forecast_log.get(target, [])
    prev = history[-2].p50 if len(history) >= 2 else c.booking_end
    event = {
        "container": target,
        "vessel": c.vessel_id,
        "block": c.block,
        "load_sequence": o.plan[target].sequence,
        "booking": f"{clock(c.booking_start)}~{clock(c.booking_end)}",
        "previous_eta": clock(prev),
        "new_eta": f"{clock(f.p50)} (범위 {clock(f.p10)}~{clock(f.p90)})",
        "shift_min": round((f.p50 - prev) / 60),
        "eta_quality": f.trust_score,
    }
    line = (f"[{clock(sim.now)}] ETA 갱신 감지 · {target} ({c.vessel_id}, 선적 {event['load_sequence']}번째) "
            f"· 예약 {event['booking']} → 예상 {clock(f.p50)}")
    return {"scenario": scenario, "time": clock(sim.now), "event": event, "timeline": [line]}


# ── 2. 에이전트: 영향 판단 (재계산할지, 보류할지, 넘어갈지) ───────
def assess_impact(state: State) -> dict:
    sim, story, target = load(state["scenario"])
    o = sim.observe()
    c, f = o.containers[target], o.forecasts[target]
    arrival, uncertain = eta_status(c, f, sim.now, sim.config)
    _, priority = quadrant(o, target)
    threshold = sim.config.min_eta_trust
    if f.trust_score < threshold:
        route = "hold"
        reason = f"ETA 입력 품질 점수 {f.trust_score}점이 기준({threshold}점) 미만이라 재계산을 보류합니다."
    elif arrival == "정상":
        route = "keep"
        reason = "예상 도착이 예약 범위 안이라 기존 처리 순서와 위치를 유지합니다."
    else:
        route = "recommend"
        reason = (f"{arrival} 도착 · 선적 {priority} 화물이라 기존 위치에 그대로 두면 인출이 늦어질 수 있어 "
                  "처리 순서와 위치를 다시 계산합니다.")
    text, src = write(reason,
                      f"화물 {target}, 도착 상태 {arrival}, 선적 순위 {priority}, ETA 입력 품질 {f.trust_score}점(기준 {threshold}점), "
                      f"판단: {ROUTE_KO[route]}",
                      "재계산 여부 판단을 플래너에게 설명하라.")
    assessment = {"arrival": arrival, "priority": priority, "eta_quality": f.trust_score,
                  "threshold": threshold, "range_uncertain": uncertain, "reason": text, "writer": src}
    return {"assessment": assessment, "route": route, "timeline": [f"판단({route}) · {text}"]}


ROUTE_KO = {"recommend": "처리 순서와 위치를 다시 계산", "hold": "재계산 보류", "keep": "기존 계획 유지"}


def route_after_assess(state: State) -> str:
    return state["route"]


def keep(state: State) -> dict:
    return {"timeline": ["조치 없음 · 계속 모니터링"]}


def hold(state: State) -> dict:
    msg = {"to": "플래너", "text": f"{state['event']['container']} ETA 입력 품질이 낮아 재계산을 보류했습니다. "
                                    "위치 갱신이나 운송사 확인이 들어오면 다시 판단합니다."}
    return {"messages": [msg], "timeline": [f"→ {msg['to']}: {msg['text']}"]}


# ── 3. 엔진: 처리 순서·위치 대안 계산 (결정은 엔진이 함) ─────────
def recommend(state: State) -> dict:
    sim, story, _ = load(state["scenario"])
    alts = alternatives(sim, story)
    labels = alts["labels"]

    def row(name, a, delta=None):
        r = a["run"]
        return {"name": name,
                "order": [f"{labels[c]}({c})" for c in a["option"]["order"]],
                "positions": {c: d for c, d in plan_of(a["option"])},
                "work_min": round(r["total_min"], 1),
                "truck_wait_min": round(r["wait_min"], 1),
                "rehandles_until_unloaded": r["rehandles"],
                "expected_vs_plan_min": round(delta["total"][0], 1) if delta else 0.0}

    options = [row("기존 계획 유지", alts["baseline"])]
    options += [row(f"대안 {a['rank']}", a, a["delta"]) for a in alts["options"]]
    focus = story["focus"]
    changed = [o for o in options[1:] if o["positions"].get(focus) != options[0]["positions"].get(focus)]
    line = (f"엔진 계산 · 대상 트럭 {len(alts['res']['items'])}대, 표본 {alts['res'].get('samples', 0)}개 "
            f"· 기존 계획 포함 {len(options)}개 안 비교")
    return {"options": options, "recommended": 1, "timeline": [line] + (
        [f"추천: {options[1]['name']} · {focus} 위치 {options[0]['positions'][focus]} → {options[1]['positions'][focus]}"]
        if changed else [])}


# ── 4. 에이전트: 근거 설명 ─────────────────────────────────
def explain(state: State) -> dict:
    ev, opts, i = state["event"], state["options"], state["recommended"]
    base, rec = opts[0], opts[i]
    focus = ev["container"]
    template = (f"{focus}가 예약보다 늦게 도착해 기존 계획 위치 {base['positions'][focus]} 대신 "
                f"{rec['positions'][focus]}에 두는 안을 추천합니다. 하차 순서는 {' → '.join(rec['order'])}입니다. "
                "승인하면 같은 상황을 끝까지 실행해 기존 계획과 결과를 비교합니다.")
    facts = (f"대표 화물 {focus}, 선적 {ev['load_sequence']}번째, 예약 {ev['booking']}, 예상 {ev['new_eta']}\n"
             + "\n".join(f"{o['name']}: 순서 {o['order']}, 위치 {o['positions']}, 하차 완료까지 {o['work_min']}분, "
                         f"트럭 대기 {o['truck_wait_min']}분" for o in opts))
    text, src = write(template, facts, f"'{rec['name']}'를 추천하는 근거를 플래너에게 설명하라.")
    return {"explanation": text, "timeline": [f"근거 · {text}"]}


# ── 5. 플래너 승인 (그래프가 여기서 멈춤) ──────────────────────
def approval(state: State) -> dict:
    answer = interrupt({
        "question": "추천안을 승인할까요?",
        "recommended": state["options"][state["recommended"]]["name"],
        "explanation": state["explanation"],
        "options": [{"index": i, "name": o["name"], "positions": o["positions"], "work_min": o["work_min"]}
                    for i, o in enumerate(state["options"])],
        "how_to_answer": '{"approve": true} 또는 {"approve": true, "option": 2} 또는 {"approve": false}',
    })
    if isinstance(answer, dict):
        ok = bool(answer.get("approve", True))
        idx = int(answer.get("option", state["recommended"]))
    elif isinstance(answer, (int, float)) and not isinstance(answer, bool):
        ok, idx = True, int(answer)
    else:
        ok = str(answer).strip().lower() in ("y", "yes", "true", "승인", "ok")
        idx = state["recommended"]
    idx = idx if 1 <= idx < len(state["options"]) else state["recommended"]
    decision = {"approved": ok, "option": idx, "name": state["options"][idx]["name"]}
    return {"approval": decision,
            "timeline": [f"플래너 {'승인' if ok else '거절'} · {decision['name'] if ok else '기존 계획 유지'}"]}


def route_after_approval(state: State) -> str:
    return "execute_and_compare" if state["approval"]["approved"] else "rejected"


def rejected(state: State) -> dict:
    return {"timeline": ["기존 계획대로 진행 · 승인 이력만 저장"]}


# ── 6. 엔진: 승인안 실행 + 기존 계획과 끝까지 비교 ──────────────
def execute_and_compare(state: State) -> dict:
    sim, story, _ = load(state["scenario"])
    alts = alternatives(sim, story)
    chosen = alts["options"][state["approval"]["option"] - 1]["option"]
    cmp = compare_orders(sim, plan_of(alts["baseline"]["option"]), plan_of(chosen), story["focus"], story["other"])

    def summary(v):
        m = v["result"].metrics
        return {"focus_slot": v["initial_slot"],
                "focus_rehandled": v["focus_rehandled"],
                "focus_retrieval_delay_min": round((v["focus_delay"] or 0) / 60, 1),
                "total_rehandles": m["REHANDLE"],
                "avg_retrieval_delay_min": round((m["retrieval_delay"]["mean"] or 0) / 60, 1),
                "avg_truck_wait_min": round((m["truck_wait"]["mean"] or 0) / 60, 1)}

    result = {"keep": summary(cmp["keep"]), "chosen": summary(cmp["chosen"]),
              "note": "같은 결정 직전 상태를 복제해 두 갈래를 끝까지 실행한 합성 데이터 결과"}
    k, c = result["keep"], result["chosen"]
    line = (f"엔진 실행 비교 · 전체 재취급 {k['total_rehandles']}→{c['total_rehandles']}회 · "
            f"대표 화물 인출 지연 {k['focus_retrieval_delay_min']}→{c['focus_retrieval_delay_min']}분")
    return {"comparison": result, "timeline": [line]}


# ── 7. 에이전트: 역할별 전달 ───────────────────────────────
def dispatch(state: State) -> dict:
    ev, opt = state["event"], state["options"][state["approval"]["option"]]
    base, cmp = state["options"][0], state["comparison"]
    focus = ev["container"]
    msgs = [{"to": f"야드 크레인 YC-{ev['block']}",
             "text": "하차 순서와 위치: " + " → ".join(
                 f"{c.split('(')[0]}:{opt['positions'][c.split('(')[1].rstrip(')')]}" for c in opt["order"])}]
    for cid, dst in opt["positions"].items():
        if base["positions"].get(cid) != dst:
            msgs.append({"to": f"트럭 기사 ({cid})",
                         "text": f"하차 위치가 {base['positions'].get(cid)}에서 {dst}로 바뀌었습니다. 게이트 통과 후 안내에 따라 이동해 주세요."})
    msgs.append({"to": f"선사 ({ev['vessel']})",
                 "text": f"{focus} 인출 지연 예상 {cmp['keep']['focus_retrieval_delay_min']}분 → {cmp['chosen']['focus_retrieval_delay_min']}분"})
    summary_t = (f"{opt['name']} 승인 완료. 전체 재취급 {cmp['keep']['total_rehandles']}회 → {cmp['chosen']['total_rehandles']}회, "
                 f"평균 인출 지연 {cmp['keep']['avg_retrieval_delay_min']}분 → {cmp['chosen']['avg_retrieval_delay_min']}분 (합성 데이터).")
    k, c = cmp["keep"], cmp["chosen"]
    facts = (f"승인한 안: {opt['name']}\n"
             f"대표 화물 {focus} 적치 위치: 기존 계획 {k['focus_slot']} → 승인안 {c['focus_slot']}\n"
             f"대표 화물이 다시 옮겨진 횟수: {k['focus_rehandled']}회 → {c['focus_rehandled']}회\n"
             f"전체 재취급 횟수: {k['total_rehandles']}회 → {c['total_rehandles']}회\n"
             f"대표 화물 인출 지연: {k['focus_retrieval_delay_min']}분 → {c['focus_retrieval_delay_min']}분\n"
             f"평균 인출 지연: {k['avg_retrieval_delay_min']}분 → {c['avg_retrieval_delay_min']}분\n"
             "모든 수치는 합성 데이터로 끝까지 실행한 결과")
    text, _ = write(summary_t, facts, "플래너에게 승인 결과를 기존 계획과 비교해 요약하라.")
    msgs.append({"to": "플래너", "text": text})
    return {"messages": msgs, "timeline": [f"→ {m['to']}: {m['text']}" for m in msgs]}


# ─────────────────────────────────────────────────────────────
def build(checkpointer=None):
    g = StateGraph(State)
    for name, fn in [("detect_change", detect_change), ("assess_impact", assess_impact), ("keep", keep),
                     ("hold", hold), ("recommend", recommend), ("explain", explain), ("approval", approval),
                     ("rejected", rejected), ("execute_and_compare", execute_and_compare), ("dispatch", dispatch)]:
        g.add_node(name, fn)
    g.add_edge(START, "detect_change")
    g.add_edge("detect_change", "assess_impact")
    g.add_conditional_edges("assess_impact", route_after_assess, ["keep", "hold", "recommend"])
    g.add_edge("recommend", "explain")
    g.add_edge("explain", "approval")
    g.add_conditional_edges("approval", route_after_approval, ["execute_and_compare", "rejected"])
    g.add_edge("execute_and_compare", "dispatch")
    for n in ("keep", "hold", "rejected", "dispatch"):
        g.add_edge(n, END)
    return g.compile(checkpointer=checkpointer)


# LangGraph Studio(langgraph dev)는 저장소를 직접 붙이므로 checkpointer 없이 내보냅니다.
graph = build()
