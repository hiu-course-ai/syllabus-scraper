import logging
import random
import time
import urllib.request
from datetime import datetime
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser
from typing import Dict, Any, List, Optional
from playwright.sync_api import sync_playwright, Page, BrowserContext


class RobotsDisallowedError(Exception):
    """robots.txt によりベース URL へのアクセスが拒否されている場合の例外"""
    pass


def get_target_years() -> List[str]:
    """
    現在日付から今年度と次年度の西暦（文字列）を取得します。
    例: 4月〜12月実行 -> 今年度(当年), 次年度(翌年)
        1月〜3月実行   -> 今年度(前年), 次年度(当年)
    """
    now = datetime.now()
    current_academic_year = now.year if now.month >= 4 else now.year - 1
    next_academic_year = current_academic_year + 1
    return [str(current_academic_year), str(next_academic_year)]


class SyllabusScraper:
    def __init__(
        self,
        base_url: str = "https://syllabus.do-johodai.ac.jp",
        user_agent: str = "*",
        headless: bool = True,
        log_file: str = "scraping.log"
    ):
        """
        SyllabusScraper の初期化
        :param base_url: シラバスサイトのベースURL
        :param user_agent: robots.txt 判定およびブラウザで使用する User-Agent
        :param headless: ヘッドレスモードの有効化
        :param log_file: ログ出力ファイル名
        """
        self.base_url = base_url.rstrip('/')
        self.user_agent = user_agent
        self.headless = headless
        self.log_file = log_file

        self.rp = RobotFileParser()
        self._setup_logger()

    def _setup_logger(self) -> None:
        """標準出力と scraping.log の両方にログを出力する設定"""
        self.logger = logging.getLogger("SyllabusScraper")
        self.logger.setLevel(logging.INFO)
        self.logger.handlers.clear()

        formatter = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

        file_handler = logging.FileHandler(self.log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        self.logger.addHandler(file_handler)

        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        self.logger.addHandler(stream_handler)

    def verify_and_log_robots_txt(self) -> None:
        """
        1. サーバーから robots.txt をリアルタイム取得して内容を scraping.log に転記。
        2. ベース URL へのアクセス可否を判定（非許可の場合は例外を発生させて停止）。
        """
        parsed_url = urlparse(self.base_url)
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

            self.logger.info("--- [robots.txt 取得内容 ここから] ---")
            for line in robots_content.splitlines():
                self.logger.info(line)
            self.logger.info("--- [robots.txt 取得内容 ここまで] ---")

        except Exception as e:
            self.logger.warning(f"robots.txt の取得に失敗しました ({e})。デフォルト許可として処理を続行します。")

        if not self.rp.can_fetch(self.user_agent, self.base_url):
            error_msg = f"【エラー停止】 ベース URL ({self.base_url}) は robots.txt によりアクセスが拒否されています。"
            self.logger.error(error_msg)
            raise RobotsDisallowedError(error_msg)

        self.logger.info(f"ベース URL アクセス確認成功: {self.base_url}")
        self.logger.info("--------------------------------------------------")
        self.logger.info("スクレイピング対象 URL ログ (1行1URL)")
        self.logger.info("--------------------------------------------------")

    def _setup_route_blocking(self, page: Page) -> None:
        """GCE (e2-small) のメモリおよび通信量節約のため、静的アセットをブロック"""
        def block_assets(route):
            if route.request.resource_type in ["image", "media", "font", "stylesheet"]:
                route.abort()
            else:
                route.continue_()

        page.route("**/*", block_assets)

    def sleep_random(self, min_sec: float = 5.0, max_sec: float = 10.0) -> None:
        """サーバー負荷軽減のためのランダムスリープ"""
        wait_time = random.uniform(min_sec, max_sec)
        time.sleep(wait_time)

    def get_departments(self, page: Page) -> List[str]:
        """
        カリキュラム検索画面から最新の学科リストを動的に取得します。
        """
        curriculum_url = f"{self.base_url}/?active=curriculum"
        if not self.rp.can_fetch(self.user_agent, curriculum_url):
            self.logger.warning(f"[DISALLOWED_SKIPPED] {curriculum_url}")
            return []

        self.logger.info(f"[ACCESSED_URL] {curriculum_url}")
        page.goto(curriculum_url, wait_until="domcontentloaded")

        # 学科ドロップダウン/選択要素から選択肢テキストを全取得
        departments = []
        options = page.query_selector_all("select#department_select option, select[name='department'] option")
        for option in options:
            dept_text = option.inner_text().strip()
            val = option.get_attribute("value")
            if dept_text and val and val != "":
                departments.append(dept_text)

        return departments

    def search_curriculum_courses(
        self,
        page: Page,
        curriculum_year: str,
        department: str
    ) -> List[Dict[str, Any]]:
        """
        カリキュラム検索画面でGUI操作を行い、教養教育科目および専門教育科目（専門必修・専門選択）の対象科目一覧を取得します。
        ※ 卒業要件外（教職・自由科目など）は完全に排除します。
        """
        curriculum_url = f"{self.base_url}/?active=curriculum"
        if not self.rp.can_fetch(self.user_agent, curriculum_url):
            self.logger.warning(f"[DISALLOWED_SKIPPED] {curriculum_url}")
            return []

        self.logger.info(f"[ACCESSED_URL] {curriculum_url}")
        page.goto(curriculum_url, wait_until="domcontentloaded")

        # 1. カリキュラム年度（入学年度）の選択
        year_select = page.query_selector("select#year_select, select[name='curriculum_year']")
        if year_select:
            year_select.select_option(label=curriculum_year)

        # 2. 学科の選択
        dept_select = page.query_selector("select#department_select, select[name='department']")
        if dept_select:
            dept_select.select_option(label=department)

        # 3. 検索実行ボタンをクリック
        search_btn = page.query_selector("button#search_btn, input[type='submit']")
        if search_btn:
            search_btn.click()
            page.wait_for_load_state("domcontentloaded")

        target_course_targets = []

        # ----------------------------------------------------
        # Tab 1: 教養教育科目
        # ----------------------------------------------------
        liberal_tab = page.query_selector("a#liberal-tab, [data-tab='liberal']")
        if liberal_tab:
            liberal_tab.click()
            page.wait_for_timeout(1000)

            # 教養教育科目一覧からリンクを取得 (卒業要件外は除外)
            course_links = page.query_selector_all(".liberal-section a[href*='/detail/']")
            for link in course_links:
                href = link.get_attribute("href")
                if href:
                    target_course_targets.append({
                        "href": href,
                        "curriculumYear": curriculum_year,
                        "department": department,
                        "categoryType": "教養"
                    })

        # ----------------------------------------------------
        # Tab 2: 専門教育科目 (専門必修 / 専門選択)
        # ----------------------------------------------------
        specialized_tab = page.query_selector("a#specialized-tab, [data-tab='specialized']")
        if specialized_tab:
            specialized_tab.click()
            page.wait_for_timeout(1000)

            # 専門必修のエリア
            required_links = page.query_selector_all(".specialized-required a[href*='/detail/']")
            for link in required_links:
                href = link.get_attribute("href")
                if href:
                    target_course_targets.append({
                        "href": href,
                        "curriculumYear": curriculum_year,
                        "department": department,
                        "categoryType": "専門必修"
                    })

            # 専門選択のエリア
            elective_links = page.query_selector_all(".specialized-elective a[href*='/detail/']")
            for link in elective_links:
                href = link.get_attribute("href")
                if href:
                    target_course_targets.append({
                        "href": href,
                        "curriculumYear": curriculum_year,
                        "department": department,
                        "categoryType": "専門選択"
                    })

        # 教職・自由・その他卒業要件外科目タブやエリアは意図的に処理せずスルーします。
        return target_course_targets

    def fetch_syllabus_detail(
        self,
        page: Page,
        target_info: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """
        1件のシラバス詳細ページにアクセスし、指定項目を抽出します。
        対象 URL パターン: /detail/{academic_year}/{course_id}/{sub_id} 等
        """
        raw_href = target_info["href"]
        full_url = raw_href if raw_href.startswith("http") else f"{self.base_url}{raw_href}"

        # URL から開講年度をチェック（今年度・次年度以外は事前にスキップ）
        target_years = get_target_years()
        is_valid_year = any(f"/detail/{y}/" in full_url for y in target_years)
        if not is_valid_year:
            # 開講年度がターゲット外の場合はログを出さずにスキップ
            return None

        # robots.txt チェック
        if not self.rp.can_fetch(self.user_agent, full_url):
            self.logger.warning(f"[DISALLOWED_SKIPPED] {full_url}")
            return None

        self.logger.info(f"[ACCESSED_URL] {full_url}")

        try:
            response = page.goto(full_url, wait_until="domcontentloaded", timeout=30000)
            if not response or response.status != 200:
                self.logger.warning(f"[HTTP_ERROR_{response.status if response else 'NONE'}] {full_url}")
                return None

            # ----------------------------------------------------
            # データパース処理
            # ----------------------------------------------------
            # URLから開講年度とcourse_idを算出
            # URL例: https://syllabus.do-johodai.ac.jp/detail/2026/10010401/29107
            path_parts = urlparse(full_url).path.strip('/').split('/')
            academic_year = path_parts[1] if len(path_parts) > 1 else ""
            course_id = "/".join(path_parts[2:]) if len(path_parts) > 2 else ""

            # 科目名
            title_elem = page.query_selector("h1.course-title, .syllabus-title")
            title = title_elem.inner_text().strip() if title_elem else ""

            # 担当教員・研究室
            instructor_elem = page.query_selector(".instructor-name, .instructor-info")
            instructor = instructor_elem.inner_text().strip() if instructor_elem else ""

            # 配当年次
            year_level_elem = page.query_selector(".year-level, [data-field='year_level']")
            year_level = year_level_elem.inner_text().strip() if year_level_elem else ""

            # 学期
            semester_elem = page.query_selector(".semester, [data-field='semester']")
            semester = semester_elem.inner_text().strip() if semester_elem else ""

            # 種別
            category_elem = page.query_selector(".category, [data-field='category']")
            category = category_elem.inner_text().strip() if category_elem else ""

            # 単位数
            credits_elem = page.query_selector(".credits, [data-field='credits']")
            credits_val = credits_elem.inner_text().strip() if credits_elem else ""

            # 授業形態
            course_type_elem = page.query_selector(".course-type, [data-field='course_type']")
            course_type = course_type_elem.inner_text().strip() if course_type_elem else ""

            # 授業概要
            summary_elem = page.query_selector(".syllabus-summary, #summary-section")
            summary = summary_elem.inner_text().strip() if summary_elem else ""

            # 授業における学修の到達目標
            goals_elem = page.query_selector(".syllabus-goals, #goals-section")
            goals = goals_elem.inner_text().strip() if goals_elem else ""

            # 成績評価の方法およびその基準
            evaluation_elem = page.query_selector(".syllabus-evaluation, #evaluation-section")
            evaluation = evaluation_elem.inner_text().strip() if evaluation_elem else ""

            # 教科書 (あるかないか)
            textbook_elem = page.query_selector(".syllabus-textbook, #textbook-section")
            textbook_text = textbook_elem.inner_text().strip() if textbook_elem else ""
            has_textbook = bool(textbook_text and "なし" not in textbook_text and "指定しない" not in textbook_text)

            # 単位習得が望ましい科目
            prerequisites_elem = page.query_selector(".syllabus-prerequisites, #prerequisites-section")
            prerequisites = prerequisites_elem.inner_text().strip() if prerequisites_elem else ""

            if not title:
                self.logger.warning(f"[PARSING_FAILED] {full_url}")
                return None

            # ベクトル化および提案検索用統合テキスト
            combined_text = f"""
開講年度: {academic_year}
カリキュラム年度: {target_info['curriculumYear']}
対象学科: {target_info['department']}
履修区分: {target_info['categoryType']}
科目名: {title}
科目ID: {course_id}
担当教員・研究室: {instructor}
配当年次: {year_level} | 学期: {semester} | 種別: {category} | 単位数: {credits_val} | 授業形態: {course_type}
教科書: {"あり" if has_textbook else "なし"}
単位習得が望ましい科目: {prerequisites}

【授業概要】
{summary}

【到達目標】
{goals}

【成績評価の方法および基準】
{evaluation}
""".strip()

            return {
                "course_id": course_id,
                "academic_year": academic_year,
                "curriculum_year": target_info["curriculumYear"],
                "department": target_info["department"],
                "category_type": target_info["categoryType"],
                "title": title,
                "instructor": instructor,
                "year_level": year_level,
                "semester": semester,
                "category": category,
                "credits": credits_val,
                "course_type": course_type,
                "summary": summary,
                "goals": goals,
                "evaluation": evaluation,
                "has_textbook": has_textbook,
                "prerequisites": prerequisites,
                "combined_text": combined_text,
                "url": full_url
            }

        except Exception as e:
            self.logger.error(f"[ERROR] {full_url} - {e}")
            return None

    def run_full_scrape(
        self,
        departments: Optional[List[str]] = None,
        max_items: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """
        全工程を実行する一括処理エントリーポイント
        1. robots.txt 検証 & ログ出力
        2. 今年度・次年度の取得
        3. 各学科 x 各カリキュラム年度ごとにGUI検索を行い対象科目を抽出
        4. 詳細ページにアクセスしてデータ整形（max_items で取得上限件数を指定可能）

        :param departments: スクレイピング対象学科のリスト（Noneの場合は自動全件取得）
        :param max_items: スクレイピング成功件数の上限（動作確認やテスト用、Noneで無制限）
        """
        # 1. robots.txt のリアルタイム取得と検証
        self.verify_and_log_robots_txt()

        target_years = get_target_years()
        self.logger.info(f"対象開講年度 / カリキュラム年度: {target_years}")

        results = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context: BrowserContext = browser.new_context(
                user_agent=self.user_agent,
                viewport={"width": 1280, "height": 720}
            )
            page = context.new_page()
            self._setup_route_blocking(page)

            # 指定がない場合は動的に学科リストを取得
            if not departments:
                departments = self.get_departments(page)
                self.logger.info(f"取得した学科一覧: {departments}")

            # すべての検索対象ターゲットを取得
            all_course_targets = []
            for c_year in target_years:
                for dept in departments:
                    self.logger.info(f"カリキュラム検索実行: {c_year}年度 / {dept}")
                    targets = self.search_curriculum_courses(page, c_year, dept)
                    all_course_targets.extend(targets)
                    self.sleep_random(2.0, 4.0)

            self.logger.info(f"抽出対象科目数（重複含む・卒業要件外除外済み）: {len(all_course_targets)}件")
            if max_items is not None:
                self.logger.info(f"※ max_items={max_items} が指定されているため、最大 {max_items} 件で取得を終了します。")

            # 各詳細ページを順番にスクレイピング
            for idx, target_info in enumerate(all_course_targets):
                if max_items is not None and len(results) >= max_items:
                    self.logger.info(f"指定された上限件数 ({max_items}件) に達したため、スクレイピングを終了します。")
                    break

                data = self.fetch_syllabus_detail(page, target_info)
                if data:
                    results.append(data)

                if idx < len(all_course_targets) - 1 and (max_items is None or len(results) < max_items):
                    self.sleep_random(5.0, 10.0)

            browser.close()

        self.logger.info("==================================================")
        self.logger.info(f"スクレイピング処理完了 (取得成功件数: {len(results)}件)")
        self.logger.info("==================================================")

        return results


# 単体テスト用
if __name__ == "__main__":
    import os
    from dotenv import load_dotenv

    load_dotenv()
    base_url = os.getenv("SCRAPING_TARGET_URL")

    try:
        scraper = SyllabusScraper(
            base_url=base_url,
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
            headless=True
        )
        print("--- SyllabusScraper 実行テスト (最大3件取得) ---")
        # テスト実行（「システム情報学科」を指定、max_items=3 で件数制限）
        scraped_data = scraper.run_full_scrape(departments=["システム情報学科"], max_items=3)
        print(f"取得成功データ件数: {len(scraped_data)}")
        for i in scraped_data:
            print("")
            print(i)
            print("")
    except RobotsDisallowedError as e:
        print(f"\n[安全制御により停止] {e}")
        exit(1)