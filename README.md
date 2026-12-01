# cra — 커밋 리뷰·개선 추적·Notion 회고

개발자의 커밋을 AI가 분석해 개선점을 제안하고, 후속 수정과 검증 결과를 연결해
작업별 회고를 Notion에 축적하는 CLI입니다. 프로젝트 지침은 `CLAUDE.md`에 있습니다.

```sh
uv sync
uv run cra doctor                          # 환경 점검 (토큰 값은 출력하지 않음)
uv run cra collect --repo <경로> -c HEAD    # 커밋 수집·저장
uv run cra show-commit --repo <경로> -c HEAD --diff
uv run cra task add "제목" -g "목적" -e "기대 동작" --start --repo <경로>
uv run cra review --repo <경로> -c HEAD            # Claude Code(Pro 구독)로 리뷰
uv run cra review --repo <경로> -c HEAD --wait     # 한도 초과 시 회복까지 기다렸다가 재시도
uv run cra review --repo <경로> --fixture examples/review_example.json   # AI 없이 예제 응답
uv run cra quota status
uv run cra fix link F-1 -c <후속 커밋>        # 또는 커밋 메시지 끝에 "Addresses: F-1"
uv run cra fix check F-1 -c <후속 커밋>       # AI 의견 (구독 한도 사용)
uv run cra verify run -f F-1 --repo <경로> -- uv run pytest -q   # 직접 실행 기록
uv run cra verify add -t CRA-1 -c "수동 확인 절차" -r pass        # 개발자 입력 기록
uv run cra resolve F-1 resolved -m "확인 내용"
uv run cra task note CRA-1 next "다음 행동"
uv run cra retro build CRA-1 --print          # ~/.local/share/cra/retros/CRA-1.md
uv run cra notion check                       # 토큰·부모 페이지 접근 확인 (읽기만)
uv run cra notion sync CRA-1                  # 생성·갱신 (내용이 같으면 건너뜀, 실패 시 다시 실행)
uv run cra notion sync --all                  # 변경·실패한 작업 전체
uv run cra notion status

# 자동화
uv run cra hook install -r <대상 저장소>      # 커밋하면 큐 등록 → 백그라운드 worker가 리뷰 (--no-spawn: 등록만)
uv run cra hook status -r <대상 저장소>
uv run cra hook uninstall -r <대상 저장소>
uv run cra queue list [--all]                 # 대기·실패 작업과 이유 (한도, 재로그인, 재시도)
uv run cra queue retry [작업번호]             # 실패 작업 재등록
uv run cra worker run [--once]                # 직접 큐 처리 (상주 또는 한 번)
uv run cra worker plist > ~/Library/LaunchAgents/com.cra.worker.plist   # 주기 실행 (선택)
# 결정·검증·해결·메모를 기록하면 로컬 회고가 바로 갱신되고, Notion 설정 시 반영도 자동 예약됩니다
# CRA_NO_SPAWN=1 이면 백그라운드 worker를 띄우지 않습니다
uv run cra feedback list --task CRA-1
uv run cra feedback decide F-1 adopt|defer|reject [-m 이유]
uv run cra feedback reason F-1 "보충 이유"
uv run cra feedback judge F-1 valid|partial|invalid [-m 메모]
uv run pytest
```

- 설정은 환경변수 또는 프로젝트의 `.env`에서 읽습니다. 이미 export한 값이 `.env`보다 우선합니다. 변수 이름은 `.env.example`에 있습니다.
- 데이터는 저장소 밖 `~/.local/share/cra/`(`CRA_HOME`)에 저장됩니다.
- 프로그램 내부 AI는 로컬 Claude Code CLI를 Pro 구독 로그인으로 실행합니다. API 키 경로는 없습니다.
  기본 모델은 `sonnet`이고, `CRA_MODEL`로 바꿀 수 있습니다.

## 진행 상황

| 단계 | 상태 |
|---|---|
| 1. 저장소·커밋 수집 | 완료 |
| 2. 작업·피드백 저장, 예제 응답 검증 | 완료 |
| 3. Claude Code headless 리뷰, 한도 대기·재개 | 완료 (`src/cra/review/claude_code.py`) |
| 4. 후속 수정 연결, 로컬 회고 | 완료 |
| 5. Notion 저장·갱신·재시도 | 완료 (실제 연동 확인은 토큰 설정 후) |
| 6. post-commit 훅, worker | 완료 |

## 계정 설정 (5단계 전까지)

- Claude Code: `claude auth login --claudeai`로 Pro 계정에 로그인합니다.
  Claude 설정 → Usage에서 추가 사용(usage credits)을 꺼두면 한도를 넘었을 때 과금되지 않습니다.
- Notion:
  1. https://www.notion.so/profile/integrations 에서 Internal integration을 만들고 Read content, Update content, Insert content 권한을 켭니다.
  2. 발급된 토큰을 `.env`의 `NOTION_TOKEN`에 직접 입력합니다. 채팅에 붙여넣지 마세요.
  3. 부모 페이지 메뉴 → Connections에서 이 integration을 추가합니다.
