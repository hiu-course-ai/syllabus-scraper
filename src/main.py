import argparse
import json
import logging
import os
import random
import sys
import time
from pathlib import Path
from typing import Any

import psycopg2
from dotenv import load_dotenv

from db import SupabaseDB
from embedder import GeminiEmbedder
from scraper import RobotsDisallowedError, SyllabusScraper

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"
PIPELINE_LOG_PATH = PROJECT_ROOT / "pipeline.log"

# レート制限対策パラメータ
EMBED_INTERVAL_MIN_SEC = 1.0
EMBED_INTERVAL_MAX_SEC = 1.2
RATE_LIMIT_RETRY_WAIT_SEC = 60


class DailyQuotaExceededError(RuntimeError):
    """Gemini API の日次レート制限（RPD）に到達した際の安全停止用例外"""


def setup_logger() -> logging.Logger:
    """メイン処理用ロガーの設定"""
    logger = logging.getLogger("HIU_Course_AI_Pipeline")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    file_handler = logging.FileHandler(PIPELINE_LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


def is_rate_limit_error(err: Exception) -> bool:
    """例外が 429 / RESOURCE_EXHAUSTED（レート制限）に該当するか判定する"""
    msg = str(err).upper()
    return (
        "429" in msg
        or "RESOURCE_EXHAUSTED" in msg
        or "RATE LIMIT" in msg
        or "QUOTA" in msg
    )


def fetch_existing_db_keys(
    database_url: str, logger: logging.Logger
) -> set[tuple[str, str, str, str]]:
    """
    Supabase (syllabus_documents) に既に登録済みの複合ユニークキー一覧を取得する。
    --use-json 再開時に既登録レコードのベクトル化をスキップするために使用。
    """
    conn = None
    try:
        conn = psycopg2.connect(database_url)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT course_id, academic_year, department, curriculum_year
                FROM public.syllabus_documents;
                """
            )
            rows = cur.fetchall()
        keys = {(r[0], r[1], r[2], r[3]) for r in rows}
        logger.info(f"DB 登録済みレコード数を確認しました: {len(keys)} 件")
        return keys
    except Exception as e:
        logger.warning(f"DB 登録済みキーの事前取得に失敗しました（全件UPSERTで続行します）: {e}")
        return set()
    finally:
        if conn:
            conn.close()


def embed_with_rate_limit_guard(
    item: dict[str, Any],
    embedder: GeminiEmbedder,
    logger: logging.Logger,
) -> dict[str, Any]:
    """
    1件のベクトル化を実行する。
    429 / RESOURCE_EXHAUSTED 検知時は 60 秒待機して 1 回リトライし、
    再発した場合は RPD 上限到達として DailyQuotaExceededError を送出する。
    """
    try:
        return embedder.attach_embedding(item)
    except Exception as first_err:
        if not is_rate_limit_error(first_err):
            raise

        logger.warning(
            f"レート制限 (429 / RESOURCE_EXHAUSTED) を検知しました。"
            f"{RATE_LIMIT_RETRY_WAIT_SEC} 秒待機してリトライします... ({item.get('title', 'Unknown')})"
        )
        time.sleep(RATE_LIMIT_RETRY_WAIT_SEC)

        try:
            return embedder.attach_embedding(item)
        except Exception as second_err:
            if is_rate_limit_error(second_err):
                raise DailyQuotaExceededError(
                    f"リトライ後もレート制限が継続しているため日次上限（RPD）到達と判断しました: {second_err}"
                ) from second_err
            raise


def embed_and_upsert_items(
    items: list[dict[str, Any]],
    embedder: GeminiEmbedder,
    db: SupabaseDB,
    batch_size: int,
    logger: logging.Logger,
) -> tuple[int, int]:
    """
    受け取った科目データリストを 1.0〜1.2 秒間隔でベクトル化し、batch_size ごとに Supabase へ UPSERT する。
    RPD 上限到達時は未保存バッチをフラッシュしてから安全停止する。
    :return: (成功件数, 処理対象総数)
    """
    total_items = len(items)
    processed_batch: list[dict[str, Any]] = []
    success_count = 0

    for idx, item in enumerate(items, start=1):
        try:
            item_with_vector = embed_with_rate_limit_guard(item, embedder, logger)
            processed_batch.append(item_with_vector)
            logger.info(
                f"[{idx}/{total_items}] ベクトル化成功: "
                f"{item.get('title', '無題')} ({item.get('department', '不明')})"
            )

            # TPM / RPM 超過防止のため 1.0〜1.2 秒待機（最終要素の後は待機不要）
            if idx < total_items:
                time.sleep(random.uniform(EMBED_INTERVAL_MIN_SEC, EMBED_INTERVAL_MAX_SEC))

        except DailyQuotaExceededError:
            # 停止前に蓄積済みの端数バッチを必ず DB へ保存
            if processed_batch:
                try:
                    db.upsert_batch(processed_batch)
                    success_count += len(processed_batch)
                    logger.info(
                        f"-> 安全停止前に未保存バッチ {len(processed_batch)} 件の Supabase 保存を完了しました。"
                    )
                    processed_batch.clear()
                except Exception as db_err:
                    logger.error(f"-> 安全停止前のバッチ保存に失敗しました: {db_err}")
            raise

        except Exception as e:
            logger.error(
                f"[{idx}/{total_items}] ベクトル化失敗 ({item.get('title', 'Unknown')}): {e}"
            )
            continue

        if len(processed_batch) >= batch_size:
            try:
                db.upsert_batch(processed_batch)
                success_count += len(processed_batch)
                logger.info(
                    f"-> Supabase へ {len(processed_batch)} 件のバッチ保存を完了しました。"
                )
                processed_batch.clear()
            except Exception as e:
                logger.error(f"-> Supabase バッチ保存失敗: {e}")

    if processed_batch:
        try:
            db.upsert_batch(processed_batch)
            success_count += len(processed_batch)
            logger.info(
                f"-> 残データ {len(processed_batch)} 件の Supabase 保存を完了しました。"
            )
        except Exception as e:
            logger.error(f"-> 残データ保存失敗: {e}")

    return success_count, total_items


def run_pipeline(
    start_dept: int = 2,
    limit: int = 0,
    target_year: str = "2026",
    batch_size: int = 10,
    headless: bool = False,
    use_json: str | None = None,
    force_reembed: bool = False,
) -> None:
    """
    データ収集 (scraper.py) -> ベクトル化 (embedder.py) -> DB保存 (db.py) の一括パイプラインを実行する。
    """
    logger = setup_logger()
    logger.info("==================================================")
    logger.info("HIU Course AI - データパイプライン開始")
    logger.info("==================================================")

    # 1. 環境変数のロードと確認
    load_dotenv(dotenv_path=ENV_PATH)
    base_url = os.getenv("SCRAPING_TARGET_URL", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    database_url = os.getenv("DATABASE_URL", "").strip()

    if not gemini_key or not database_url:
        logger.error(
            "【エラー】 必要な環境変数 (GEMINI_API_KEY, DATABASE_URL) が不足しています。.env を確認してください。"
        )
        sys.exit(1)

    if not use_json and not base_url:
        logger.error(
            "【エラー】 スクレイピング実行には SCRAPING_TARGET_URL が必要です。.env を確認してください。"
        )
        sys.exit(1)

    # 2. Embedder / DB モジュールの初期化
    try:
        embedder = GeminiEmbedder(api_key=gemini_key)
        db = SupabaseDB(db_url=database_url)
        logger.info("Embedder, DB モジュールの初期化成功")
    except Exception as e:
        logger.error(f"モジュール初期化エラー: {e}")
        sys.exit(1)

    total_target = 0
    total_saved = 0
    current_dept_index = start_dept
    last_dept_name = "不明"

    # 3. モード分岐: JSON直読み or Webスクレイピング連携
    if use_json:
        json_path = Path(use_json)
        if not json_path.is_absolute():
            json_path = (PROJECT_ROOT / json_path).resolve()

        logger.info(f"【モード: JSON直読み】 JSON ファイルからデータを読み込みます: {json_path}")
        try:
            with json_path.open("r", encoding="utf-8") as f:
                course_items: list[dict[str, Any]] = json.load(f)

            logger.info(f"JSON 読み込み完了: 全 {len(course_items)} 件")

            # DB 登録済みの科目を除外（--force 指定時を除く）
            if not force_reembed:
                existing_keys = fetch_existing_db_keys(database_url, logger)
                if existing_keys:
                    before_count = len(course_items)
                    course_items = [
                        item
                        for item in course_items
                        if (
                            item.get("course_id", ""),
                            item.get("academic_year", ""),
                            item.get("department", ""),
                            item.get("curriculum_year", ""),
                        )
                        not in existing_keys
                    ]
                    skipped_count = before_count - len(course_items)
                    logger.info(
                        f"DB 登録済み {skipped_count} 件をスキップしました -> 未登録処理対象: {len(course_items)} 件"
                    )

            if limit > 0:
                course_items = course_items[:limit]
                logger.info(f"※ --limit {limit} により先頭 {len(course_items)} 件に制限しました。")

        except Exception as e:
            logger.error(f"JSON ファイルの読み込みに失敗しました: {e}")
            sys.exit(1)

        if not course_items:
            logger.warning("新規処理対象の科目データが0件のため処理を終了します。")
            return

        try:
            total_saved, total_target = embed_and_upsert_items(
                items=course_items,
                embedder=embedder,
                db=db,
                batch_size=batch_size,
                logger=logger,
            )
        except DailyQuotaExceededError as e:
            logger.error("==================================================")
            logger.error(f"【安全停止】 {e}")
            logger.error(
                f"今回の保存完了数: {total_saved} 件。日次上限リセット後に以下で再開してください:"
            )
            logger.error(f"  python src/main.py --use-json {use_json}")
            logger.error("==================================================")
            sys.exit(2)

    else:
        limit_disp = f"{limit}件" if limit > 0 else "無制限"
        logger.info(
            f"【モード: Webスクレイピング連携】 開始学科(--dept)={start_dept} / "
            f"最大新規件数(--limit)={limit_disp} / 対象年度={target_year}"
        )
        try:
            scraper = SyllabusScraper(
                base_url=base_url,
                headless=headless,
            )

            # 学科ごとに新規取得されたバッチを逐次ベクトル化 & DB 保存
            for dept_batch in scraper.iter_scrape(
                start_dept=start_dept,
                limit=limit,
                target_year=target_year,
            ):
                last_dept_name = dept_batch[0].get("department", "不明")
                logger.info("--------------------------------------------------")
                logger.info(
                    f"学科バッチ処理開始 ({last_dept_name}: {len(dept_batch)} 件) -> ベクトル化 & Supabase 保存"
                )
                logger.info("--------------------------------------------------")

                saved, count = embed_and_upsert_items(
                    items=dept_batch,
                    embedder=embedder,
                    db=db,
                    batch_size=batch_size,
                    logger=logger,
                )
                total_saved += saved
                total_target += count
                current_dept_index += 1

        except DailyQuotaExceededError as e:
            logger.error("==================================================")
            logger.error(f"【安全停止】 {e}")
            logger.error(f"停止時の処理学科: {last_dept_name} (--dept {current_dept_index})")
            logger.error("日次上限リセット（日本時間 17:00）後に、以下の2ステップで再開してください:")
            logger.error("  1. python src/main.py --use-json data/syllabus_raw.json")
            logger.error(f"  2. python src/main.py --dept {current_dept_index} --year {target_year}")
            logger.error("==================================================")
            sys.exit(2)
        except RobotsDisallowedError as e:
            logger.error(f"robots.txt の制約により停止しました: {e}")
            sys.exit(1)
        except Exception as e:
            logger.error(f"パイプライン実行中にエラーが発生しました: {e}")
            sys.exit(1)

    if total_target == 0:
        logger.warning("新規対象の科目データが0件だったため、ベクトル化・DB保存はスキップされました。")
    else:
        logger.info("==================================================")
        logger.info(f"パイプライン全処理完了 (DB保存成功: {total_saved}/{total_target} 件)")
        logger.info("==================================================")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="HIU Course AI - シラバスデータ一括収集・ベクトル化・DB保存パイプライン"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="今回の実行で新規取得する最大件数（デフォルト: 0 = 無制限）",
    )
    parser.add_argument(
        "--dept",
        type=int,
        default=2,
        help="開始する学科の div:nth-child(?) 番号（1はlabelのため2以上を指定、デフォルト: 2）",
    )
    parser.add_argument(
        "--year",
        type=str,
        default="2026",
        help="対象のカリキュラム年度・開講年度（デフォルト: 2026）",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=10,
        help="Supabase への保存バッチサイズ（デフォルト: 10）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="ブラウザを表示せずヘッドレスモードで実行する場合に指定",
    )
    parser.add_argument(
        "--use-json",
        type=str,
        default=None,
        metavar="PATH",
        help="指定した JSON ファイルからデータを読み込み、Webスクレイピングをスキップします（例: --use-json data/syllabus_raw.json）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="--use-json 使用時、DB登録済みの科目もスキップせず全件再ベクトル化・上書き更新します",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_pipeline(
        start_dept=args.dept,
        limit=args.limit,
        target_year=args.year,
        batch_size=args.batch_size,
        headless=args.headless,
        use_json=args.use_json,
        force_reembed=args.force,
    )