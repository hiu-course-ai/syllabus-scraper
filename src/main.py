import argparse
import logging
import os
import sys
from typing import List, Optional
from dotenv import load_dotenv

from scraper import SyllabusScraper, RobotsDisallowedError
from embedder import GeminiEmbedder
from db import SupabaseDB


def setup_logger() -> logging.Logger:
    """メイン処理用ロガーの設定"""
    logger = logging.getLogger("HIU_Course_AI_Pipeline")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    # 標準出力
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    # ファイル出力
    file_handler = logging.FileHandler("pipeline.log", encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


def run_pipeline(
    departments: Optional[List[str]] = None,
    batch_size: int = 10,
    headless: bool = True
) -> None:
    """
    データ収集・ベクトル化・DB保存の一括パイプラインを実行します。
    :param departments: スクレイピング対象学科のリスト（Noneの場合は自動全件取得）
    :param batch_size: Supabase への保存バッチサイズ
    :param headless: ブラウザのヘッドレスモードフラグ
    """
    logger = setup_logger()
    logger.info("==================================================")
    logger.info("HIU Course AI - データパイプライン開始")
    logger.info("==================================================")

    # 1. 環境変数のロードと確認
    load_dotenv()
    base_url = os.getenv("SCRAPING_TARGET_URL")
    gemini_key = os.getenv("GEMINI_API_KEY")
    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

    if not gemini_key or not supabase_url or not supabase_key:
        logger.error("【エラー】 必要な環境変数 (GEMINI_API_KEY, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY) が不足しています。")
        sys.exit(1)

    # 2. 各モジュールの初期化
    try:
        scraper = SyllabusScraper(
            base_url=base_url,
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
            headless=headless,
            log_file="scraping.log"
        )
        embedder = GeminiEmbedder(api_key=gemini_key)
        db = SupabaseDB(url=supabase_url, service_key=supabase_key)
        logger.info("全モジュール (Scraper, Embedder, DB) の初期化成功")
    except Exception as e:
        logger.error(f"モジュール初期化エラー: {e}")
        sys.exit(1)

    # 3. Webスクレイピングの実行
    try:
        logger.info("Webスクレイピングを開始します...")
        scraped_items = scraper.run_full_scrape(departments=departments, max_items=args.max_items)
        total_items = len(scraped_items)
        logger.info(f"スクレイピング完了: 計 {total_items} 件の科目データを取得しました。")
    except RobotsDisallowedError as e:
        logger.error(f"robots.txt の制約により停止しました: {e}")
        sys.exit(1)
    except Exception as e:
        logger.error(f"スクレイピング処理中にエラーが発生しました: {e}")
        sys.exit(1)

    if total_items == 0:
        logger.warning("取得対象の科目データが0件のため、ベクトル化・DB保存処理をスキップします。")
        return

    # 4. ベクトル化 & DB一括保存 (バッチ処理)
    logger.info("--------------------------------------------------")
    logger.info("ベクトル化および Supabase への保存を開始します")
    logger.info("--------------------------------------------------")

    processed_batch = []
    success_count = 0

    for idx, item in enumerate(scraped_items, start=1):
        try:
            # 768次元ベクトルの生成と付与
            item_with_vector = embedder.attach_embedding(item)
            processed_batch.append(item_with_vector)
            logger.info(f"[{idx}/{total_items}] ベクトル化成功: {item['title']} ({item['department']})")

        except Exception as e:
            logger.error(f"[{idx}/{total_items}] ベクトル化失敗 ({item.get('title', 'Unknown')}): {e}")
            continue

        # バッチサイズごとに Supabase に保存
        if len(processed_batch) >= batch_size:
            try:
                db.upsert_batch(processed_batch)
                success_count += len(processed_batch)
                logger.info(f"-> Supabase へ {len(processed_batch)} 件のバッチ保存を完了しました。")
                processed_batch.clear()
            except Exception as e:
                logger.error(f"-> Supabase バッチ保存失敗: {e}")

    # 残データがあれば最後にまとめて保存
    if processed_batch:
        try:
            db.upsert_batch(processed_batch)
            success_count += len(processed_batch)
            logger.info(f"-> 残データ {len(processed_batch)} 件の Supabase 保存を完了しました。")
        except Exception as e:
            logger.error(f"-> 残データ保存失敗: {e}")

    logger.info("==================================================")
    logger.info(f"パイプライン全処理完了 (成功: {success_count}/{total_items} 件)")
    logger.info("==================================================")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="HIU Course AI - シラバスデータ一括収集・ベクトル化パイプライン")
    parser.add_argument(
        "--dept",
        nargs="+",
        help="対象学科名を指定。指定しない場合は全学科を自動処理。"
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=10,
        help="Supabase への保存バッチサイズ (デフォルト: 10)"
    )
    parser.add_argument(
        "--no-headless",
        action="store_true",
        help="ブラウザ画面を表示して動作確認する場合に指定"
    )
    parser.add_argument(
    "--max-items",
    type=int,
    default=None,
    help="スクレイピングする最大件数 (テスト用、例: --max-items 5)"
    )

    args = parser.parse_args()

    run_pipeline(
        departments=args.dept,
        batch_size=args.batch_size,
        headless=not args.no_headless
    )