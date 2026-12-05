## 변경 내용

<!-- 무엇을 왜 바꿨는지. 고친 문제라면 근거 파일:줄과 원인 -->

## 테스트

<!-- 실행한 명령과 결과. 못 돌린 테스트가 있으면 이유 -->

## 체크리스트

- [ ] 문서 갱신 (README / ARCHITECTURE / docs/runbook.md 등 동작이 바뀐 곳)
- [ ] 설계 결정이 있으면 ADR 추가 (`docs/adr/000N-<결정>.md`)
- [ ] 코드가 새로 읽는 환경변수를 `.env.example`에 추가 (비밀값은 빈칸)
- [ ] 비밀값(.env, 앱키, 시크릿, 토큰, 계좌번호) 없음
- [ ] 테스트 추가/통과 (`cd backend && pytest`, DB 변경이면 `QUANTPILOT_TEST_DATABASE_URL`로 `tests/db`까지)
- [ ] DB 스키마 변경이면 Alembic 마이그레이션과 업그레이드 절차(기존 데이터 처리) 설명
