# StowSync 에이전트 (LangGraph)

기존 StowSync 엔진은 그대로 두고, 그 앞뒤에 에이전트를 붙였습니다.

- **에이전트가 하는 일:** 변화 감지, 재계산 여부 판단(진행·보류·유지), 근거 설명, 역할별 전달
- **엔진이 하는 일:** 처리 순서와 적치 위치 계산(`services.scenario.alternatives`), 승인안과 기존 계획을 끝까지 실행해 비교(`services.story.compare_orders`)
- **사람이 하는 일:** 최종 승인. 그래프가 `approval` 단계에서 멈추고, 승인해야 다음 단계로 넘어갑니다.

```
detect_change → assess_impact ─┬─ keep       (예약 범위 안 → 유지)
                               ├─ hold       (ETA 입력 품질 낮음 → 보류)
                               └─ recommend → explain → approval(멈춤)
                                                      ├─ execute_and_compare → dispatch
                                                      └─ rejected
```

## 설치

```bash
pip install -r agent/requirements.txt
cp .env.example .env      # 오픈하사 키를 넣으면 판단·근거·요약 문장을 LLM이 씁니다. 비워 두면 템플릿 문장.
```

## LangGraph Studio로 시연

```bash
langgraph dev
```

1. 브라우저에서 Studio가 열립니다. LangSmith 계정으로 로그인하세요(무료). 안 열리면 터미널에 찍힌 Studio 주소를 Chrome에서 여세요. Safari는 localhost 연결을 막아서 `langgraph dev --tunnel`을 써야 합니다.
2. 왼쪽 입력란에 시나리오를 넣고 **Submit**:
   - `{"scenario": "delay"}` : 대표 컨테이너 지연 → 재계산 → 승인 → 실행 비교 → 역할별 전달
   - `{"scenario": "uncertain"}` : 같은 지연이지만 ETA 입력 품질 45점 → 보류
   - `{"scenario": "on_time"}` : 예약 범위 안 → 유지
3. `delay`는 `approval`에서 멈춥니다. 오른쪽 상태에서 `options`와 `explanation`을 보여 준 뒤 **Resume**에 입력:
   - `{"approve": true}` : 추천안 승인
   - `{"approve": true, "option": 2}` : 다른 대안 승인
   - `{"approve": false}` : 거절(기존 계획 유지)
4. 끝나면 상태의 `comparison`(기존 계획 vs 승인안)과 `messages`(역할별 전달)를 보여 줍니다.

## 터미널로 시연(예비)

```bash
python -m agent.run_cli                       # 승인 단계에서 직접 입력
python -m agent.run_cli --scenario uncertain
python -m agent.run_cli --auto                # 승인 자동
```

## 숫자를 말할 때

`delay` 시나리오의 결과(전체 재취급 8→7회, 대표 화물 인출 지연 9.7→8.0분)는 저장소의 대표 사례 합성 데이터에서 같은 결정 직전 상태를 복제해 두 갈래를 끝까지 실행한 값입니다. 실제 항만 실측 성과가 아닙니다. `uncertain`의 입력 품질 45점은 보류 분기를 보여 주려고 넣은 시연용 값입니다.
