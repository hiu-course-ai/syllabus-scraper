import logging
import random
import time
import urllib.request
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser
from typing import Dict, Any, List, Optional
from playwright.sync_api import sync_playwright, Page, BrowserContext


class RobotsDisallowedError(Exception):
    """robots.txt によりベース URL へのアクセスが拒否されている場合の例外"""
    pass


class SyllabusScraper:
    def __init__(self, target_url: str, user_agent: str = "*", headless: bool = True, log_file: str = "scraping.log"):
        """
        SyllabusScraper の初期化
        :param target_url: スクレイピング対象のベースURL (SCRAPING_TARGET_URL)
        :param user_agent: robots.txt の判定およびブラウザで使用する User-Agent
        :param headless: ヘッドレスモードで動かすか否か (GCE環境では True)
        :param log_file: ログ出力ファイル名 (scraping.log)
        """
        self.target_url = target_url
        self.user_agent = user_agent
        self.headless = headless
        self.log_file = log_file

        # robots.txt パーサーの保持
        self.rp = RobotFileParser()

        # ロガーの初期化
        self._setup_logger()

    def _setup_logger(self) -> None:
        """標準出力と scraping.log の両方にログを出力する設定"""
        self.logger = logging.getLogger("SyllabusScraper")
        self.logger.setLevel(logging.INFO)
        self.logger.handlers.clear()

        formatter = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

        # ファイル出力 (scraping.log)
        file_handler = logging.FileHandler(self.log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        self.logger.addHandler(file_handler)

        # 標準出力
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        self.logger.addHandler(stream_handler)

    def verify_and_log_robots_txt(self) -> None:
        """
        1. サーバーから robots.txt をリアルタイム取得して内容を scraping.log に転記。
        2. ベース URL へのアクセス可否を判定（非許可の場合は例外を発生させて停止）。
        """
        parsed_url = urlparse(self.target_url)
        robots_url = f"{parsed_url.scheme}://{parsed_url.netloc}/robots.txt"

        self.logger.info("==================================================")
        self.logger.info(f"robots.txt 確認開始: {robots_url}")
        self.logger.info("==================================================")

        self.rp.set_url(robots_url)
        robots_content = ""

        try:
            req = urllib.request.Request(robots_url, headers={"User-Agent": self.user_agent})
            with urllib.request.urlopen(req, timeout=10) as response:
                robots_content = response.read().decode("utf-8", errors="ignore")
                self.rp.parse(robots_content.splitlines())

            # --- ログファイルに robots.txt の内容をそのまま転記 ---
            self.logger.info("--- [robots.txt 取得内容 ここから] ---")
            for line in robots_content.splitlines():
                self.logger.info(line)
            self.logger.info("--- [robots.txt 取得内容 ここまで] ---")

        except Exception as e:
            self.logger.warning(f"robots.txt の取得に失敗しました ({e})。robots.txt が存在しない場合はデフォルト許可として続行します。")

        # ベース URL のアクセス可否確認
        if not self.rp.can_fetch(self.user_agent, self.target_url):
            error_msg = f"【エラー停止】 ベース URL ({self.target_url}) は robots.txt の規則 (Disallow) によりアクセスが拒否されています。"
            self.logger.error(error_msg)
            raise RobotsDisallowedError(error_msg)

        self.logger.info(f"ベース URL アクセス確認成功: {self.target_url}")
        self.logger.info("--------------------------------------------------")
        self.logger.info("スクレイピング対象 URL ログ (1行1URL)")
        self.logger.info("--------------------------------------------------")

    def _setup_route_blocking(self, page: Page) -> None:
        """GCE (e2-small) のメモリと通信量を節約するため、静的アセットをブロック"""
        def block_assets(route):
            if route.request.resource_type in ["image", "media", "font", "stylesheet"]:
                route.abort()
            else:
                route.continue_()

        page.route("**/*", block_assets)

    def sleep_random(self, min_sec: float = 5.0, max_sec: float = 10.0) -> None:
        """5〜10秒のランダムスリープ（サーバー負荷軽減）"""
        wait_time = random.uniform(min_sec, max_sec)
        time.sleep(wait_time)

    def fetch_syllabus_detail(self, page: Page, course_id: str) -> Optional[Dict[str, Any]]:
        """1件のシラバス詳細を取得・パース"""
        url = f"{self.target_url.rstrip('/')}/detail?id={course_id}"

        # --- 個別 URL の Disallow / ディレクトリ禁止判定 ---
        if not self.rp.can_fetch(self.user_agent, url):
            self.logger.warning(f"[DISALLOWED_SKIPPED] {url}")
            return None

        # 許可されているアクセス先 URL を 1行に1つ 記録
        self.logger.info(f"[ACCESSED_URL] {url}")

        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if not response or response.status != 200:
                self.logger.warning(f"[HTTP_ERROR_{response.status if response else 'NONE'}] {url}")
                return None

            title_elem = page.query_selector("h1.course-title")
            title = title_elem.inner_text().strip() if title_elem else ""

            instructor_elem = page.query_selector(".instructor-name")
            instructor = instructor_elem.inner_text().strip() if instructor_elem else ""

            content_elem = page.query_selector(".syllabus-content")
            content = content_elem.inner_text().strip() if content_elem else ""

            if not title or not content:
                self.logger.warning(f"[PARSING_FAILED] {url}")
                return None

            combined_text = f"科目名: {title}\n担当教員: {instructor}\n概要・内容:\n{content}"

            return {
                "course_id": course_id,
                "title": title,
                "instructor": instructor,
                "content": content,
                "combined_text": combined_text,
                "url": url
            }
        except Exception as e:
            self.logger.error(f"[ERROR] {url} - {e}")
            return None

    def run_batch(self, course_ids: List[str]) -> List[Dict[str, Any]]:
        """
        バッチ実行エントリーポイント
        最初に robots.txt を取得・ログ転記し、個別 URL をチェックしながらアクセスします。
        """
        # 1. robots.txt の取得、ログ全文転記、ベース URL の検証
        self.verify_and_log_robots_txt()

        # 2. スクレイピングの実行
        results = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context: BrowserContext = browser.new_context(
                user_agent=self.user_agent,
                viewport={"width": 1280, "height": 720}
            )
            page = context.new_page()
            self._setup_route_blocking(page)

            for idx, cid in enumerate(course_ids):
                data = self.fetch_syllabus_detail(page, cid)
                if data:
                    results.append(data)

                if idx < len(course_ids) - 1:
                    self.sleep_random(5.0, 10.0)

            browser.close()

        self.logger.info("==================================================")
        self.logger.info(f"スクレイピング処理完了 (成功件数: {len(results)}/{len(course_ids)})")
        self.logger.info("==================================================")
        return results


# 単体動作テスト用
if __name__ == "__main__":
    import os
    from dotenv import load_dotenv

    load_dotenv()
    target_url = os.getenv("SCRAPING_TARGET_URL", "https://example.com")

    try:
        scraper = SyllabusScraper(
            target_url=target_url,
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
            headless=True
        )
        print("--- robots.txt 解析 ＆ scraping.log 記録テスト ---")
        results = scraper.run_batch(["TEST001", "TEST002"])
    except RobotsDisallowedError as e:
        print(f"\n[安全制御により停止] {e}")
        exit(1)