# Market Forge — V13.31X PRE 3m LIVE RECEIPT 1

## 상태
Production SHA d90fc418 기반 격리 후보. 기존 Production의 발송/스케줄/환경변수/DB/주문은 변경하지 않는다.
기존 FIX2 계산식, 05:30 이후 연속 커버리지, A=MC/MP, strict 6분 정책을 유지한다.
PRE carry (최대 60분, 개장 후 15분)도 비교만 한다. B=C/P 추가 정책은 이 버전에서 발송 자격이 아니다.
Chart gate는 실제 수신 관측과 기존 스캐너 후보 비교까지 제공하며, 신규 Telegram 발송이나 Production 전환을 하지 않는다.
원본 지표/Alert를 교체하거나 삭제하지 않는다.

## 1. Vercel 격리 Preview
- 후보 브랜치: codex/live3m-receipt-candidate; 자동 Git 배포 금지 설정.
- 기존 연구 Neon 연결 주소를 새 브랜치의 Preview **전용** SCANNER_PREVIEW_DATABASE_URL로 등록한다.
  기존 Production URL을 복사하지 않는다. 기존 Preview 연결 검증기가 요구하는 격리 endpoint를 사용한다.
- Preview 브랜치에 한정해서 MF3M_RECEIVER_ENABLED=1, 독립 랜덤 32~128자
  MF3M_WEBHOOK_SECRET을 설정한다. 이 키는 일반 계정/Telegram/Alpaca/CRON 키가 아니다.
- Preview 상태 API를 쓰려면 별도 Preview CRON_SECRET도 설정할 수 있다.
- 사용자 승인한 1회 Preview 배포 후 실제 DB 연결/수신을 확인한다. Production DB나 외부 provider 호출 금지.
- Vercel 인증이 걸려 있으면 특정 Preview의 짧은 수명 공유 링크/보호 예외가
  TradingView의 POST에 적용되는지 먼저 확인한다. 프로젝트 전체 보호 해제/장기 bypass 금지.
  실제 POST가 적용되지 않으면 진행 중단; 보호 정책을 약화시키지 않는다.
- 실제 인증 키나 DB URL을 채팅, GitHub, 로그, 공유 파일에 넣지 않는다.

## 2. TradingView
- Pine Editor에서 pine/Market_Forge_V1331X_PRE3M_LIVE_RECEIPT.pine 전체를 별도 지표로 저장.
- BATS:SPY 표준 1분 캔들, Extended Hours. Bank 1부터 확인한다. 한 Bank에 최대 10종목.
- 지표 설정에서 별도 키를 직접 넣고 Bank 번호를 선택. Any alert() function call 및 HTTPS webhook
  /webhook/chart3m-live 지정. Alert 은 설정 스냅샷이므로 Bank를 바꿔 기존 Alert를 재사용하지 않는다.
- 16개 Bank, 총 152종목 (Core150+NOK/SPCX). 기존 16개 Bank 배열을 그대로 유지.
- 알림은 05:33~07:48 MT의 완료된 3분봉만 전송. 1분 host 실시간 tick으로 시작,
  source [1] + lookahead_on으로 확정봉만 요청하며 source time==host boundary 검증.
- 실시간 전송은 Bank당 각 경계에서 최대 11회 (한 empty heartbeat + 최대 10종목 갱신).
  데이터 없음/증권사 피드 차이/호스트 tick 누락/지연은 절대로 채워넣지 않는다.
- Pine 컴파일·TV alert 동작·BATS 실제 공급원·알림 수량 한도는 사용자 TradingView 환경에서 확인해야 한다.
- 1개 Bank 정상수신 및 시장시간 확인 후 나머지 Bank 사용량과 알림 한도를 검토한다.

## 3. 서버 증거
- /webhook/chart3m-live: 실제 UTC 수신/처리 시간, source close, bank/actual feed, raw mask,
  state, new, any_entry, flags, price 검증 및 저장. 출처는 dedicated bearer-equivalent payload token
  인증이며, TradingView 자체의 서명 검증이 아님.
- 프리마켓 05:33 이후 연속 3분봉, scanner observed_at 이전 수신 및 처리된 관측만 비교한다.
- stale (>75초), 미래, 다른 bank/feed/date, malformed, 중복 충돌은 제외.
- /scanner/chart3m-live/status: 기존 CRON Bearer 인증, 현재/최종 cutoff bank 수신 상태 및 저장된 비교.
- 기존 early-schedule worker가 발송을 완료한 뒤 별도 transaction에서 기록된 스캐너의 관측시각에
  고정된 비교를 수행한다. legacy 후보, 방향 일치 후보, 제외 이유 및 최대 6/4/4 선택 기록을 보존.
  07:45는 비교만. 기존 quota/Telegram/outbox와 독립.
- MATCH는 신호나 실제 체결/발송이 아니다. 05:30 이후 gap이 하나라도 있으면 UNKNOWN은 정상이다.
- 공급원 BATS vs 원본 사용자 차트 및 IEX의 가격 차이와 Pine parity는 실 수신에서 검증해야 한다.
- 출처별 연속성, 중복/지연, 종료 이벤트, UTC/MT, 07:33 07:35 07:40 절단 시점 검증.
- 실제 07:33~07:40 수신 1회 이상 및 PostgreSQL 동시성/재시작 확인 후 별도로 Production sender cutover 승인.

## 비용/보호
추가 Alpaca/Bigdata 호출, 주문, Telegram 발송 코드 없음. 제한된 Preview에서만 기능 켜고,
사용량을 확인한 뒤 16 Bank 확대 여부를 결정. 736개 내외 기본 bank pulse/거래일 + partial 갱신은
전량 가동 시 추정일 뿐이며 실제 비용/실시간 수신 수는 미검증.
