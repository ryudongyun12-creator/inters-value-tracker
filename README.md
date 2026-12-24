# INTERS 가치투자 트래커

이 저장소에는 두 가지가 함께 있습니다. 서로 영향을 주지 않습니다.

| | 웹페이지 (개편본) | Streamlit 앱 (기존) |
| --- | --- | --- |
| 위치 | 저장소 맨 위의 `docs/`와 `*.py` | `inters_value_tracker/` |
| 자동 실행 | `.github/workflows/pages.yml`, 매일 06:00 (한국 시간) | `.github/workflows/scan.yml`, 매주 토요일 |
| 결과 저장 | `data` 브랜치 | `inters_value_tracker/data/scan.json.gz` |

## 웹페이지 설정

1. `Settings` → `Pages` → `Source`를 `GitHub Actions`로 바꿉니다. (처음 한 번)
2. `Actions` → `가치투자 트래커 자동 갱신` → `Run workflow`를 누르면 바로 갱신됩니다.

Nasdaq 종목 목록을 받지 못한 날은 마지막으로 받은 목록(처음에는 `universe_seed.json`, 2026-12-12)에 새 주가를 붙입니다.
재무 자료는 6일마다, 주가와 판정은 매일 갱신합니다. 공시 목록은 매일 일부씩 받습니다.
Yahoo의 애널리스트·내부자 자료는 공개 사이트에 싣지 않습니다. `pages.yml`의 `YAHOO_DETAIL`로 켤 수 있습니다.
대가별 판정 기준은 `guru.py`에서 바꿀 수 있습니다.
