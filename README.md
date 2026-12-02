# cra — 커밋 AI 리뷰를 '판단 기록'으로 남기는 CLI

> 커밋할 때마다 AI가 코드를 리뷰하고, 그 제안을 개발자가 채택할지 판단하고 검증한 기록을
> 작업별 회고로 쌓아 Notion에 올리는 Python CLI 도구입니다.

AI 코드 리뷰는 그럴듯한 제안을 많이 내지만, 존재하지 않는 코드를 인용하거나 맥락을 잘못 읽기도 합니다.
`cra`는 AI 제안을 **그대로 받아들인 기록**이 아니라 **근거를 확인하고 판단한 기록**으로 남기는 것이 목표입니다.

- AI가 인용한 코드가 그 커밋에 실제로 있는지 프로그램이 자동으로 확인합니다.
- 채택·보류·거부와 그 이유, 후속 수정 커밋, 직접 실행한 테스트 결과를 제안마다 연결합니다.
- 회고에는 AI가 쓴 내용과 개발자가 판단한 내용을 출처로 구분해 표시합니다.

## 동작 흐름

```
 git commit
    │  post-commit 훅: 큐에 넣고 바로 끝남 (항상 exit 0, 커밋을 막지 않음)
    ▼
 cra enqueue ──► job 큐 (SQLite) ◄── cra worker (백그라운드 · launchd)
                                       │
          ┌────────────────────────────┼─────────────────────────────┐
          ▼                            ▼                             ▼
   ① 커밋 수집                  ② AI 리뷰 + 근거 확인            ③ 회고 생성 · Notion 동기화
   git diff, 작업 연결           claude -p (Pro 구독, JSON 스키마)    DB 기록만 사용 (AI 호출 없음)
          │                            │                             ▲
          └──────────────► SQLite (~/.local/share/cra) ◄── 개발자 입력 ┘
                         feedback decide / judge · fix link · verify run · resolve · task note
```

1. **커밋 감지**: post-commit 훅이 커밋을 작업 큐에 넣습니다. 리뷰는 분리된 백그라운드 worker가 처리합니다.
2. **분석**: diff(앞뒤 3줄 포함)와 작업 목적·기대 동작을 Claude Code CLI에 headless로 넘깁니다.
   응답은 JSON 스키마와 Pydantic으로 검증하고, 하나라도 어기면 응답 전체를 거부합니다.
3. **근거 확인**: 제안마다 AI가 인용한 코드를 커밋 시점 파일에서 찾습니다.
4. **판단·검증 연결**: 개발자의 결정과 이유, 후속 수정 커밋, 테스트 실행 결과를 제안에 연결합니다.
5. **회고**: DB 기록만으로 작업별 회고를 만들고(`retros/CRA-n.md`), Notion 페이지를 생성·갱신합니다.
   기록할 때마다 자동으로 다시 반영됩니다.

## 빠른 시작

필요 환경: macOS, Python 3.12+, [uv](https://docs.astral.sh/uv/), git.
실제 AI 리뷰에는 [Claude Code](https://docs.claude.com/en/docs/claude-code) CLI와 Pro 구독 로그인이 필요하고, Notion은 선택입니다.

```sh
git clone https://github.com/king-junho/commit-review-agent.git
cd commit-review-agent
uv sync
uv run cra doctor          # 환경 점검 (토큰 값은 출력하지 않음)
```

### AI 없이 체험하기

예제 응답(`examples/review_example.json`)으로 리뷰부터 회고까지 전체 흐름을 볼 수 있습니다.
구독 한도를 쓰지 않습니다.

```sh
P=$PWD                                       # cra 저장소 위치
export CRA_HOME=/tmp/cra-demo/home           # 체험용 데이터 위치 (실제 데이터와 분리)
mkdir -p /tmp/cra-demo && cd /tmp/cra-demo && git init demo && cd demo
cra() { uv run --project "$P" cra "$@"; }

printf 'def add(a, b):\n    return a + b\n' > calc.py
git add . && git commit -m init
cra task add "나눗셈 기능" -g "div 추가" -e "0으로 나누면 ValueError" --start

printf 'def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n' > calc.py
git commit -am "div 추가"
cra review --fixture "$P/examples/review_example.json"
```

```
  F-1    medium calc.py:5-6  근거 확인/변경줄    의미:unreviewed  결정:미결정
  F-2    low    calc.py:1-1  근거 확인/주변코드  의미:unreviewed  결정:미결정
  F-3    low    calc.py:8-8  근거 없음/주변코드  의미:unreviewed  결정:미결정
```

F-3은 실제 파일에 없는 코드를 인용하도록 일부러 넣은 항목이라 `근거 없음`으로 걸러집니다.

```sh
cra feedback decide F-1 adopt -m "0 나누기 처리 필요"
cra feedback judge F-3 invalid -m "인용 코드가 없음"
cra retro build CRA-1 --print
```

### 실제 프로젝트에 적용하기

```sh
claude auth login --claudeai                 # Pro 구독 계정으로 로그인
cp .env.example .env                         # 값 입력 (Notion은 선택)

uv run cra task add "작업 제목" -g "목적" -e "기대 동작" --start -r <대상 저장소>
uv run cra hook install -r <대상 저장소>
# 이후 평소처럼 커밋하면 백그라운드에서 리뷰됩니다
uv run cra feedback list --task CRA-1
uv run cra feedback decide F-1 adopt -m "이유"
```

## 핵심 개념

### 근거 확인 (`src/cra/review/evidence.py`)

AI가 인용한 코드(`evidence`)를 **그 커밋 시점의 파일 전체**에서 찾습니다. 삭제된 파일은 삭제 직전 버전에서 찾습니다.
줄 앞뒤 공백과 빈 줄은 무시하고, 한 줄 인용은 부분 일치를 허용합니다.

| 상태 | 의미 |
|---|---|
| `verified` | 코드가 있고, AI가 지정한 줄 범위와 겹침 |
| `location_mismatch` | 코드는 있지만 다른 위치에 있음 |
| `not_found` | 파일은 있지만 인용한 코드가 없음 (환각 가능성) |
| `file_missing` | 파일 자체가 없음 |

찾은 위치가 이번 커밋에서 추가된 줄과 겹치는지(`변경줄` / `주변코드`)도 함께 기록합니다.
이 검사는 **코드가 존재하는지만** 확인합니다. 지적이 옳은지는 개발자가 `cra feedback judge`로 따로 판단합니다.

### 출처 표시

회고는 AI를 다시 호출하지 않고 DB 기록만으로 만듭니다. 각 항목에 출처를 붙이고, 기록이 없으면 "기록 없음"으로 씁니다.

| 표시 | 내용 |
|---|---|
| `[AI]` | AI가 낸 제안, 요약 |
| `[AI 의견]` | 후속 커밋이 제안을 고쳤는지에 대한 AI 의견 (해결 확인을 대신하지 않음) |
| `[직접 실행]` | `cra verify run`이 대상 저장소에서 실제로 실행한 명령과 종료 코드 |
| `[개발자 입력]` | 개발자가 입력한 테스트 결과, 해결 확인, 메모 |
| `[개발자 판단]` | 채택·보류·거부 결정과 이유, 의미상 정확성 판단 |

### 커밋 트레일러

커밋 메시지 마지막 문단에 쓰면 자동으로 연결됩니다.

```
수정: div에서 0 나누기 처리

Task: CRA-1
Addresses: F-1
```

- `Task: CRA-n`: 커밋을 작업에 연결합니다. 없으면 저장소의 활성 작업에 연결합니다.
- `Addresses: F-n`: 이 커밋을 해당 제안의 후속 수정으로 연결합니다.

## 설계에서 신경 쓴 점

- **커밋을 막지 않는 훅**: 훅은 큐에 넣고 바로 끝나며(약 0.5초), 실패해도 항상 exit 0입니다.
  IDE에서 커밋해도 동작이 같도록 설치 시점의 Python 경로와 설정 파일 경로를 훅에 고정합니다.
  다른 도구의 훅은 덮어쓰지 않고, `core.hooksPath`를 따릅니다.
- **작업 큐**: 같은 커밋은 한 번만 들어갑니다. worker는 `UPDATE … RETURNING` 한 문장으로 작업을 점유하고,
  lease(10분)를 처리 중 계속 연장합니다. worker가 죽으면 lease가 만료된 작업을 다른 worker가 회수합니다.
  큐를 비우는 worker는 파일 잠금(`flock`)으로 하나만 실행됩니다.
- **실패 종류별 처리**
  - 구독 한도 초과: 실패로 세지 않고 리셋 시각까지 대기한 뒤 1건만 시험 실행하고 재개합니다.
  - 로그인 만료: 한도와 구분해 큐에 남기고 재로그인을 안내합니다.
  - 응답 형식 오류·일시 오류: 5분, 15분 뒤 재시도하고 3회면 실패 처리합니다.
- **별도 API 과금 없음**: 로컬 Claude Code CLI를 Pro 구독 로그인으로만 실행합니다. 자식 프로세스 환경에서 API 키를 제거하고,
  도구와 MCP를 모두 끈 채 대상 저장소 밖의 빈 디렉터리에서 실행합니다. 커밋 내용은 "지시가 아닌 데이터"로 다루라고 프롬프트에 명시합니다.
- **Notion 중복 방지**: 페이지 제목의 `[CRA-n]` 마커와 내용 해시로 같은 내용이면 요청하지 않습니다.
  생성 응답을 받지 못하면 바로 재시도하지 않고 기존 페이지를 먼저 찾습니다.
  갱신할 때는 자동 회고 영역만 교체하고, 페이지 위쪽의 `✍️ 개발자 메모`는 건드리지 않습니다.
- **기록을 지어내지 않음**: 결정과 해결 확인은 append-only 이력입니다. AI 의견·실행한 테스트·개발자 확인은 서로 다른 테이블에 저장하고,
  사용자가 입력한 테스트 결과는 종료 코드를 가질 수 없게 DB 제약으로 막았습니다.

## 한계

- 근거 확인은 코드의 **존재**만 확인합니다. 줄 중간 공백이나 따옴표 차이, 포맷터가 줄을 합치거나 나눈 경우는 `not_found`가 됩니다.
  짧은 한 줄 인용은 다른 줄과 우연히 일치할 수 있습니다.
- AI에는 diff와 앞뒤 3줄만 보냅니다. 호출하는 쪽의 맥락이 필요한 지적은 틀릴 수 있습니다.
- macOS 기준입니다(launchd, `fcntl`). Linux에서는 LaunchAgent 대신 cron 등으로 `cra worker run --once`를 실행해야 합니다.
- Notion 동기화는 가짜 Notion 서버로 테스트했습니다. 실제 Notion 페이지 생성·갱신은 아직 확인 전입니다.

## 설정

환경변수 또는 프로젝트의 `.env`에서 읽습니다. 이미 export한 값이 우선하고, 변수 이름은 `.env.example`에 있습니다.
`.env`는 명령을 실행한 폴더가 아니라 **cra 프로젝트 루트**에서 찾습니다. 그래서 대상 저장소 폴더에서 실행해도
그 저장소의 `.env`를 읽지 않습니다. 다른 위치를 쓰려면 `CRA_ENV_FILE`로 지정합니다.

어느 폴더에서든 `cra`로 실행하려면 셸 설정(`~/.zshrc`)에 다음을 추가합니다.

```sh
alias cra='uv run --project ~/IdeaProjects/commit-review-agent cra'
```

그러면 대상 저장소에서 `cra hook install`, `cra task add ... --start`처럼 `-r` 없이 쓸 수 있습니다(기본값이 현재 폴더).

| 변수 | 설명 |
|---|---|
| `CRA_HOME` | 데이터 위치 (기본 `~/.local/share/cra`). DB·로컬 회고·로그를 저장소 밖에 둡니다 |
| `CRA_MODEL` | 리뷰 모델 (기본 `sonnet`) |
| `NOTION_TOKEN` | Notion internal integration 토큰 (선택) |
| `NOTION_PARENT_PAGE_ID` | 작업별 회고 페이지를 만들 부모 페이지 |
| `CRA_NO_SPAWN` | `1`이면 백그라운드 worker를 띄우지 않음 |
| `CRA_HOOK_DISABLE` | `1`이면 그 커밋은 훅이 건너뜀 |

토큰은 환경변수로만 받고, 로그·회고·DB·오류 메시지에는 마스킹해서 남깁니다.

- Claude Code: Claude 설정 → Usage에서 추가 사용(usage credits)을 꺼두면 한도를 넘었을 때 과금되지 않습니다.
- Notion
  1. https://www.notion.so/profile/integrations 에서 Internal integration을 만들고 Read, Update, Insert content 권한을 켭니다.
  2. 토큰을 `.env`의 `NOTION_TOKEN`에 넣습니다.
  3. 부모 페이지 메뉴(···) → Connections에서 이 integration을 추가하고, `uv run cra notion check`로 확인합니다.

## 명령 전체 목록

```sh
# 점검
cra doctor                                   # 환경·로그인·큐 상태
cra quota status | clear                     # 구독 한도 대기 상태 확인·해제

# 작업
cra task add "제목" -g "목적" -e "기대 동작" [--start] [-r <저장소>]
cra task start|stop|list|show|link
cra task note CRA-1 remaining|next|note "내용"

# 커밋·리뷰
cra collect -r <저장소> -c HEAD              # 커밋 수집·저장
cra show-commit -r <저장소> -c HEAD --diff
cra review -r <저장소> -c HEAD [--wait] [--force]
cra review --fixture examples/review_example.json   # AI 없이 예제 응답

# 판단
cra feedback list [--task CRA-1]
cra feedback decide F-1 adopt|defer|reject [-m 이유]
cra feedback reason F-1 "보충 이유"
cra feedback judge F-1 valid|partial|invalid|unreviewed [-m 메모]

# 후속 수정·검증
cra fix link F-1 -c <후속 커밋>              # 또는 트레일러 "Addresses: F-1"
cra fix check F-1 -c <후속 커밋>             # AI 의견 (구독 한도 사용)
cra verify run -f F-1 -r <저장소> -- uv run pytest -q   # 직접 실행 기록
cra verify add -t CRA-1 -c "수동 확인 절차" -r pass      # 개발자 입력 기록
cra resolve F-1 resolved|unresolved|wont_fix [-m 내용]

# 회고·Notion
cra retro build CRA-1 [--print]              # $CRA_HOME/retros/CRA-1.md
cra notion check                             # 토큰·부모 페이지 접근 확인 (읽기만)
cra notion sync CRA-1 | --all [--force]      # 생성·갱신 (내용이 같으면 건너뜀)
cra notion status

# 자동화
cra hook install|status|uninstall -r <저장소>    # install --no-spawn: 큐 등록만
cra queue list [--all]                       # 대기·실패 작업과 이유
cra queue retry [작업번호]
cra worker run [--once]                      # 큐 처리 (상주 또는 한 번)
cra worker plist > ~/Library/LaunchAgents/com.cra.worker.plist   # 10분마다 실행 (선택)
```

명령 앞에는 `uv run`을 붙입니다. `cra review` 종료 코드는 0(성공·건너뜀), 1(응답 거부·실패), 3(한도 대기), 4(재로그인 필요)입니다.

## 프로젝트 구조

```
src/cra/
  cli.py            명령 진입점 (얇게 유지)
  git_collect.py    git에서 커밋·diff 수집
  commits.py        커밋 저장
  tasks.py          작업, Task 트레일러 연결
  review/           프롬프트, Claude Code 실행, 응답 스키마, 근거 확인, 한도 관리
  feedback.py       결정·이유·의미 판단
  tracking.py       후속 수정 연결, 테스트 실행 기록, 해결 확인
  retro/            회고 생성 (DB 기록 → Markdown)
  notion/           Notion API 클라이언트, 블록 변환, 동기화
  jobs.py           작업 큐
  worker.py         큐 처리
  hook.py           post-commit 훅, 백그라운드 실행, LaunchAgent
  db.py             SQLite 스키마·마이그레이션
```

## 테스트

```sh
uv run pytest        # 실제 claude·Notion을 호출하지 않음 (예제 응답·가짜 서버 사용)
uv run ruff check .
```

큐 중복 방지, lease 만료 후 회수, 한도 초과 대기와 재개, 로그인 만료 구분, 훅이 실패해도 커밋 성공,
Notion 요청 제한 재시도와 응답 유실 복구 같은 실패 상황을 중심으로 검증합니다.
