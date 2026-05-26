"""일회성 마이그레이션 — daily_summary.daily_pnl_pct 의 buggy 일자를 actual 자산 변화율로 재계산.

원인: pipeline.py:_update_daily_summary 의 prev_asset 추출 경로에서 일부 일자에
잘못된 prev_asset (특히 initial_capital fallback) 이 사용되어 daily_pnl_pct 가
부풀려진 사례 5건 발견 (2026-04-13, 04-27, 05-04, 05-06, 05-11).

전략:
1. `daily_summary_backup` 테이블에 원본 행 저장 — 'date NOT IN backup' 인 행만
   추가 백업 (delta backup, B4). 재실행 시 새로 발견된 buggy 일자도 원본 보존.
2. 점검 — |stored - actual| > 0.3%p 인 일자 식별
3. fix — daily_pnl + daily_pnl_pct 를 actual 로 덮어쓰기 (다른 필드는 유지).
   db.transaction() 으로 묶어 원자성 보장.
4. 검증 출력

⚠️ 실행 전 자동매매 main 프로세스 중지 권장 — 동시 UPDATE race 방지.

`actual_pct = (today.total_asset - prev_trading_day.total_asset) / prev_trading_day.total_asset`
prev_trading_day 가 없으면 (첫 가동일) 0 으로 저장.
"""
from __future__ import annotations

import sys

from config.settings import AppConfig
from core.database import Database

DIFF_THRESHOLD = 0.003  # 0.3%p


def main(db: Database | None = None) -> int:
    """버그 데이터 fix 일괄 실행.

    db 인자가 주어지면 그걸 사용 (테스트용), 아니면 기본 설정 DB 로드.
    반환: 0=정상, 1=검증 실패.
    """
    if db is None:
        db = Database(AppConfig().db_path)

    # 1) backup 테이블 생성 + delta 백업 (B4 — 재실행 시 새 일자도 원본 보존)
    with db._connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS daily_summary_backup AS
               SELECT *, datetime('now', 'localtime') AS backup_at
               FROM daily_summary WHERE 1=0"""
        )
        # backup 에 없는 date 만 추가 백업 — 첫 실행은 전량, 이후 실행은 새 일자만
        cur = conn.execute(
            """INSERT INTO daily_summary_backup
               SELECT *, datetime('now', 'localtime') FROM daily_summary
               WHERE date NOT IN (SELECT date FROM daily_summary_backup)"""
        )
        added = cur.rowcount
        if added > 0:
            print(f"[backup] daily_summary {added}건 신규 백업 (delta)")

    # 2) 점검 — 차이 큰 일자 식별
    rows = db.get_recent_daily_summaries(limit=365)
    rows_asc = list(reversed(rows))

    problems = []
    prev = None
    for r in rows_asc:
        pct = r["daily_pnl_pct"] or 0
        if prev is not None and prev["total_asset"] > 0:
            actual = (r["total_asset"] - prev["total_asset"]) / prev["total_asset"]
            if abs(pct - actual) > DIFF_THRESHOLD:
                problems.append({
                    "date": r["date"],
                    "total_asset": r["total_asset"],
                    "prev_asset": prev["total_asset"],
                    "stored_pct": pct,
                    "actual_pct": actual,
                    "actual_pnl": r["total_asset"] - prev["total_asset"],
                })
        prev = r

    print(f"[검사] 차이 {DIFF_THRESHOLD * 100:.1f}%p 초과 {len(problems)}건 발견")
    for p in problems:
        print(
            f"  {p['date']} stored={p['stored_pct'] * 100:>+7.3f}% "
            f"→ actual={p['actual_pct'] * 100:>+7.3f}% "
            f"(prev_asset={p['prev_asset']:,.0f}, pnl={p['actual_pnl']:>+,.0f})"
        )

    if not problems:
        print("[skip] 수정할 일자 없음")
        return 0

    # 3) fix — daily_pnl + daily_pnl_pct 만 업데이트 (다른 필드 보존).
    # B4: db.transaction() 으로 묶어 부분 실패 방지 — 모두 commit 되거나 모두 rollback.
    with db.transaction() as conn:
        for p in problems:
            conn.execute(
                """UPDATE daily_summary
                   SET daily_pnl = ?, daily_pnl_pct = ?
                   WHERE date = ?""",
                (p["actual_pnl"], p["actual_pct"], p["date"]),
            )
    print(f"[fix] {len(problems)}건 업데이트 완료 (트랜잭션 commit)")

    # 4) 검증 — 재조회해서 더 이상 차이 없는지 확인
    after_rows = list(reversed(db.get_recent_daily_summaries(limit=365)))
    after_problems = []
    prev = None
    for r in after_rows:
        pct = r["daily_pnl_pct"] or 0
        if prev is not None and prev["total_asset"] > 0:
            actual = (r["total_asset"] - prev["total_asset"]) / prev["total_asset"]
            if abs(pct - actual) > DIFF_THRESHOLD:
                after_problems.append(r["date"])
        prev = r

    if after_problems:
        print(f"[검증실패] 여전히 차이 큰 일자: {after_problems}")
        return 1

    print("[검증] 전체 일자에서 |stored - actual| ≤ 0.3%p 충족")
    return 0


if __name__ == "__main__":
    sys.exit(main())
