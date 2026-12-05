# sector_play 쉐도우 평가 사전등록 (2026-12-05)

운영자 지시: "살리고 평가 후 켤지 끌지 판단". 실주문은 `SECTOR_PLAY_ENABLED=false`로 계속 끄고,
`SECTOR_PLAY_SHADOW_ENABLED=true`에서 판단만 `data/shadow/sector_play_shadow.jsonl`에 기록한다.
이 문서는 포워드 수익을 열어보기 전에 판정 규칙을 고정한다.

## 수리 내용(쉐도우 시작 조건)
- 판단 호출 400: `CLAUDE_THINKING_SECTOR_PLAY=off`(haiku-4-5 adaptive thinking 거부). 12-05 실호출 1건 정상 JSON.
- KR 트리거 ETF 매핑(KIS 상품명 실측): 227550(TIGER 200 산업재)→143860 TIGER 헬스케어,
  139220(TIGER 200 건설)→139270 TIGER 200 금융, 309230(ACE 미국WideMoat)→449450 PLUS K방산.
- 호출은 세션·시장당 1회(원장에 같은 세션 행이 있으면 호출 안 함). BUY·SKIP·판단 실패 전부 기록.

## 표본 정의
- 단위: `kind=judgment` 행. 시장(KR·US) 따로 판정한다.
- 진입: 판단 세션 종가(판단은 장중 사이클에서 나오므로 종가 진입은 실현 가능, lookahead 없음).
- 주 보유: 5세션(진입 세션 다음부터 5번째 세션 종가 청산). 보조: 1·20세션(판정에 쓰지 않음).
- 비용: 왕복 KR 0.45%, US 0.5% 차감.
- 벤치: 시장(KR 069500, US SPY) 같은 창 수익률. 보조로 트리거 섹터 ETF.
- 통계: 날짜 클러스터 평균, 클러스터 t.

## 판정(운영자에게 올리는 조건)
- 검토 시점: 시장별 `would_buy` 날짜 클러스터 30개 도달 또는 2027-06-30 중 먼저.
- **켜기 제안 조건(모두 충족)**: ① would_buy 5세션 net 시장 초과 > 0, 클러스터 t ≥ 2.64
  ② would_buy 초과 > 같은 날 판단된 전체 후보(BUY+SKIP) 초과 — Claude 필터가 값을 더해야 한다
  ③ 특정 2종목 제거 후에도 부호 유지.
- 미충족이면 끄기 유지 제안. 30클러스터 전 재앙 정지: would_buy 누적 net −10% 이하.
- 결정은 운영자가 내린다.

## 사전 증거(같은 날 수행, 탐색용)
- 올바른 KR 매핑 기준 과거 재검정 결과는 `data/analysis/sector_play_revival_20261205/` 재실행본에 기록한다.
  과거 검정은 Claude 필터를 재현하지 못하므로(전량 BUY 근사) 켜기 조건을 대체하지 않는다.
