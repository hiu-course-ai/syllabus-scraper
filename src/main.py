import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from db import SupabaseDB
from embedder import GeminiEmbedder
from scraper import RobotsDisallowedError, SyllabusScraper

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"
PIPELINE_LOG_PATH = PROJECT_ROOT / "pipeline.log"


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


def embed_and_upsert_items(
    items: list[dict[str, Any]],
    embedder: GeminiEmbedder,
    db: SupabaseDB,
    batch_size: int,
    logger: logging.Logger,
) -> tuple[int, int]:
    """
    受け取った科目データリストを順次ベクトル化し、batch_size ごとに Supabase へ UPSERT する。
    :return: (成功件数, 処理対象総数)
    """
    total_items = len(items)
    processed_batch: list[dict[str, Any]] = []
    success_count = 0

    for idx, item in enumerate(items, start=1):
        try:
            item_with_vector = embedder.attach_embedding(item)
            processed_batch.append(item_with_vector)
            logger.info(
                f"[{idx}/{total_items}] ベクトル化成功: "
                f"{item.get('title', '無題')} ({item.get('department', '不明')})"
            )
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
    limit: int = 5,
    target_year: str = "2026",
    batch_size: int = 10,
    headless: bool = False,
    use_json: str | None = None,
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

    # 3. モード分岐: JSON直読み or Webスクレイピング連携
    if use_json:
        json_path = Path(use_json)
        if not json_path.is_absolute():
            json_path = (PROJECT_ROOT / json_path).resolve()

        logger.info(f"【モード: JSON直読み】 JSON ファイルからデータを読み込みます: {json_path}")
        try:
            with json_path.open("r", encoding="utf-8") as f:
                course_items: list[dict[str, Any]] = json.load(f)

            if limit > 0:
                course_items = course_items[:limit]
                logger.info(f"※ --limit {limit} により先頭 {len(course_items)} 件に制限しました。")

            logger.info(f"JSON 読み込み完了: 計 {len(course_items)} 件")
        except Exception as e:
            logger.error(f"JSON ファイルの読み込みに失敗しました: {e}")
            sys.exit(1)

        if not course_items:
            logger.warning("対象の科目データが0件のため処理を終了します。")
            return

        total_saved, total_target = embed_and_upsert_items(
            items=course_items,
            embedder=embedder,
            db=db,
            batch_size=batch_size,
            logger=logger,
        )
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
                dept_label = dept_batch[0].get("department", "不明")
                logger.info("--------------------------------------------------")
                logger.info(
                    f"学科バッチ処理開始 ({dept_label}: {len(dept_batch)} 件) -> ベクトル化 & Supabase 保存"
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
        help="今回の実行で新規取得する最大件数（デフォルト: 5、0以下を指定すると無制限）",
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
        help="ブラウザ画面を表示せずヘッドレスモードで実行する場合に指定",
    )
    parser.add_argument(
        "--use-json",
        type=str,
        default=None,
        metavar="PATH",
        help="指定した JSON ファイルからデータを読み込み、Webスクレイピングをスキップします（例: --use-json data/syllabus_raw.json）",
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
    )