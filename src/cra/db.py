"""SQLite 연결과 마이그레이션.

마이그레이션은 MIGRATIONS 리스트에 순서대로 추가하고 PRAGMA user_version으로 적용 여부를 추적한다.
이미 배포된 항목은 수정하지 말고 새 항목을 덧붙인다.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS: list[str] = [
    # v1: 1단계 - 저장소와 커밋 수집
    """
    CREATE TABLE repo (
        id          INTEGER PRIMARY KEY,
        path        TEXT NOT NULL UNIQUE,      -- git toplevel의 realpath
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );

    CREATE TABLE commit_rec (
        id            INTEGER PRIMARY KEY,
        repo_id       INTEGER NOT NULL REFERENCES repo(id),
        sha           TEXT NOT NULL,
        parents       TEXT NOT NULL,           -- 공백 구분 SHA 목록 (루트 커밋은 빈 문자열)
        diff_base     TEXT NOT NULL,           -- diff 기준: 첫 번째 부모 또는 빈 트리
        author_name   TEXT NOT NULL,
        authored_at   TEXT NOT NULL,
        committed_at  TEXT NOT NULL,
        message       TEXT NOT NULL,
        diff          TEXT NOT NULL,
        collected_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        UNIQUE (repo_id, sha)
    );

    CREATE TABLE commit_file (
        id          INTEGER PRIMARY KEY,
        commit_id   INTEGER NOT NULL REFERENCES commit_rec(id) ON DELETE CASCADE,
        path        TEXT NOT NULL,
        old_path    TEXT,                      -- rename/copy일 때 이전 경로
        status      TEXT NOT NULL,             -- A, M, D, R, C, T
        additions   INTEGER,                   -- 바이너리는 NULL
        deletions   INTEGER,
        is_binary   INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX idx_commit_file_commit ON commit_file(commit_id);
    """,
    # v2: 2단계 - 작업, 커밋-작업 연결, 리뷰 실행, 피드백, 결정
    """
    CREATE TABLE task (
        id          INTEGER PRIMARY KEY,       -- 표시 키: CRA-<id>
        title       TEXT NOT NULL,
        goal        TEXT NOT NULL,             -- 작업 목적
        expected    TEXT NOT NULL,             -- 기대 동작
        status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );

    -- 저장소별 활성 작업 (트레일러가 없는 커밋을 연결할 대상)
    CREATE TABLE repo_active_task (
        repo_id     INTEGER PRIMARY KEY REFERENCES repo(id),
        task_id     INTEGER NOT NULL REFERENCES task(id),
        started_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );

    ALTER TABLE commit_rec ADD COLUMN task_id INTEGER REFERENCES task(id);
    ALTER TABLE commit_rec ADD COLUMN task_source TEXT
        CHECK (task_source IN ('trailer', 'active', 'manual'));

    -- AI 리뷰 1회 실행. 응답 원문을 보관해 AI 재호출 없이 재검증할 수 있게 한다.
    CREATE TABLE review_run (
        id            INTEGER PRIMARY KEY,
        commit_id     INTEGER NOT NULL REFERENCES commit_rec(id),
        provider      TEXT NOT NULL,           -- fixture, claude_code
        model         TEXT,
        status        TEXT NOT NULL CHECK (status IN ('succeeded', 'invalid_response')),
        superseded    INTEGER NOT NULL DEFAULT 0,  -- --force 재분석 시 이전 실행을 1로
        summary       TEXT,
        raw_response  TEXT NOT NULL,
        error         TEXT,
        created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );
    -- 같은 커밋의 유효한 성공 리뷰는 하나만
    CREATE UNIQUE INDEX uq_review_run_active ON review_run(commit_id)
        WHERE status = 'succeeded' AND superseded = 0;

    -- AI 피드백. 표시 키: F-<id>
    CREATE TABLE finding (
        id               INTEGER PRIMARY KEY,
        run_id           INTEGER NOT NULL REFERENCES review_run(id),
        commit_id        INTEGER NOT NULL REFERENCES commit_rec(id),
        file_path        TEXT NOT NULL,
        line_start       INTEGER NOT NULL,
        line_end         INTEGER NOT NULL,
        evidence         TEXT NOT NULL,        -- AI가 인용한 근거 코드
        problem          TEXT NOT NULL,
        reason           TEXT NOT NULL,        -- 문제 이유
        suggestion       TEXT NOT NULL,        -- 개선안
        verification     TEXT NOT NULL,        -- 확인 방법
        severity         TEXT NOT NULL CHECK (severity IN ('high', 'medium', 'low')),
        category         TEXT NOT NULL,
        -- 근거 존재 검사 (기계적 확인). 의미상 정확성과 무관하다.
        evidence_status  TEXT NOT NULL CHECK (evidence_status IN
                            ('verified', 'location_mismatch', 'not_found', 'file_missing')),
        evidence_found_start INTEGER,          -- 실제로 찾은 위치
        evidence_found_end   INTEGER,
        evidence_in_diff INTEGER NOT NULL DEFAULT 0,  -- 찾은 위치가 이 커밋의 추가·변경 줄과 겹치는지
        -- 의미상 정확성: 개발자만 판단한다.
        semantic_review  TEXT NOT NULL DEFAULT 'unreviewed'
                            CHECK (semantic_review IN ('unreviewed', 'valid', 'partial', 'invalid')),
        semantic_note    TEXT,
        created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );
    CREATE INDEX idx_finding_commit ON finding(commit_id);

    -- 개발자 결정 이력 (append-only). 최신 행이 현재 결정이다.
    CREATE TABLE decision (
        id          INTEGER PRIMARY KEY,
        finding_id  INTEGER NOT NULL REFERENCES finding(id),
        decision    TEXT NOT NULL CHECK (decision IN ('adopted', 'deferred', 'rejected')),
        reason      TEXT,                      -- 나중에 보충 가능
        decided_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        updated_at  TEXT
    );
    CREATE INDEX idx_decision_finding ON decision(finding_id);
    """,
    # v3: 3단계 - 구독 한도 상태 (provider 전역)
    """
    CREATE TABLE provider_state (
        provider            TEXT PRIMARY KEY,
        blocked_until       TEXT,              -- 이 시각 전에는 호출하지 않음 (UTC ISO)
        reset_source        TEXT,              -- message(응답의 리셋 시각) | backoff(추정)
        consecutive_limits  INTEGER NOT NULL DEFAULT 0,
        probe_until         TEXT,              -- 시험 호출 1건이 점유 중인 기한
        last_message        TEXT,              -- 마스킹된 마지막 한도 메시지
        updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );
    """,
    # v4: 4단계 - 후속 수정 연결, AI 수정 확인, 테스트 기록, 해결 확인, 회고 메모
    """
    -- 피드백 ↔ 후속(수정) 커밋
    CREATE TABLE fix_link (
        id          INTEGER PRIMARY KEY,
        finding_id  INTEGER NOT NULL REFERENCES finding(id),
        commit_id   INTEGER NOT NULL REFERENCES commit_rec(id),
        source      TEXT NOT NULL CHECK (source IN ('trailer', 'manual')),
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        UNIQUE (finding_id, commit_id)
    );

    -- AI의 수정 확인: AI 의견일 뿐이며 해결 확인이나 테스트 결과가 아니다.
    CREATE TABLE ai_fix_check (
        id           INTEGER PRIMARY KEY,
        finding_id   INTEGER NOT NULL REFERENCES finding(id),
        commit_id    INTEGER NOT NULL REFERENCES commit_rec(id),
        verdict      TEXT NOT NULL CHECK (verdict IN ('addressed', 'partially', 'not_addressed', 'unclear')),
        explanation  TEXT NOT NULL,
        provider     TEXT NOT NULL,
        model        TEXT,
        raw_response TEXT NOT NULL,
        created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );

    -- 테스트·검증 기록. executed: cra가 직접 실행해 종료 코드를 받음 / user_reported: 개발자가 입력
    CREATE TABLE test_run (
        id            INTEGER PRIMARY KEY,
        task_id       INTEGER REFERENCES task(id),
        finding_id    INTEGER REFERENCES finding(id),
        source        TEXT NOT NULL CHECK (source IN ('executed', 'user_reported')),
        command       TEXT NOT NULL,
        exit_code     INTEGER,                 -- user_reported는 NULL
        passed        INTEGER NOT NULL,        -- executed: exit_code == 0, user_reported: 입력값
        head_sha      TEXT,                    -- 실행 시점 HEAD (executed)
        dirty         INTEGER,                 -- 실행 시점 작업 트리에 커밋 안 된 변경이 있었는지
        output_tail   TEXT,                    -- 출력 마지막 부분 (마스킹)
        duration_s    REAL,
        note          TEXT,
        created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        CHECK (source = 'executed' OR exit_code IS NULL)
    );

    -- 개발자의 해결 확인 (append-only, 최신이 현재 상태)
    CREATE TABLE resolution (
        id          INTEGER PRIMARY KEY,
        finding_id  INTEGER NOT NULL REFERENCES finding(id),
        status      TEXT NOT NULL CHECK (status IN ('resolved', 'unresolved', 'wont_fix')),
        note        TEXT,
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );

    -- 회고용 개발자 메모: 남은 문제, 다음 행동, 기타
    CREATE TABLE task_note (
        id          INTEGER PRIMARY KEY,
        task_id     INTEGER NOT NULL REFERENCES task(id),
        kind        TEXT NOT NULL CHECK (kind IN ('remaining', 'next_action', 'note')),
        text        TEXT NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );
    """,
    # v5: 5단계 - Notion 동기화 상태 (작업당 1행)
    """
    CREATE TABLE notion_sync (
        task_id             INTEGER PRIMARY KEY REFERENCES task(id),
        marker              TEXT NOT NULL,     -- 페이지 제목 앞 [CRA-n]: 응답 유실 시 기존 페이지 탐색 키
        state               TEXT NOT NULL CHECK (state IN ('creating', 'created', 'synced', 'failed', 'page_missing')),
        page_id             TEXT,
        page_url            TEXT,
        anchor_block_id     TEXT,              -- "자동 생성 영역" 제목 블록
        container_block_id  TEXT,              -- 갱신 때 통째로 교체하는 toggle 블록
        content_key         TEXT,              -- 마지막으로 반영한 회고 내용 해시
        last_synced_at      TEXT,
        last_error          TEXT,              -- 마스킹된 마지막 오류
        attempts            INTEGER NOT NULL DEFAULT 0,
        updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );
    """,
    # v6: 6단계 - 훅이 넣고 worker가 처리하는 작업 큐
    """
    CREATE TABLE job (
        id           INTEGER PRIMARY KEY,
        kind         TEXT NOT NULL CHECK (kind IN ('review', 'notion')),
        dedupe_key   TEXT NOT NULL UNIQUE,     -- review:<repo>:<sha>, notion:<task_id>
        repo_path    TEXT,                     -- review
        sha          TEXT,                     -- review
        task_id      INTEGER REFERENCES task(id),  -- notion
        state        TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed')),
        not_before   TEXT,                     -- 이 시각 전에는 꺼내지 않음 (한도 대기, 재시도 간격)
        wait_reason  TEXT CHECK (wait_reason IN ('quota', 'auth', 'retry')),
        attempts     INTEGER NOT NULL DEFAULT 0,   -- 실패로 센 횟수 (한도·로그인 대기는 세지 않음)
        claims       INTEGER NOT NULL DEFAULT 0,   -- 꺼낸 횟수 (worker가 죽어 반복되는 것을 막는 상한용)
        rerun        INTEGER NOT NULL DEFAULT 0,   -- 실행 중에 다시 요청됨 → 끝나면 한 번 더
        lease_owner  TEXT,
        lease_until  TEXT,
        last_error   TEXT,                     -- 마스킹된 마지막 오류
        result       TEXT,
        created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
        updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
    );
    CREATE INDEX idx_job_ready ON job(state, not_before);
    """,
]


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # 훅·worker·CLI 동시 접근 대비
    conn.execute("PRAGMA busy_timeout = 5000")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, sql in enumerate(MIGRATIONS[current:], start=current + 1):
        conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
