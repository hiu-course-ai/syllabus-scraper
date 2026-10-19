# src/scraper.py
import argparse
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
    現在日付から今年度の西暦（文字列）のみを取得します。
    ※ 2027年度等の未公開年度へのアクセスを防止します。
    """
    now = datetime.now()
    current_academic_year = now.year if now.month >= 4 else now.year - 1
    return [str(current_academic_year)]


class SyllabusScraper:
    def __init__(
        self,
        base_url: str = "https://syllabus.do-johodai.ac.jp",
        user_agent: str = "*",
        headless: bool = True,
        log_file: str = "scraping.log"
    ):
        if not base_url:
            base_url = "https://syllabus.do-johodai.ac.jp"
        self.base_url = base_url.rstrip('/')
        self.user_agent = user_agent
        self.headless = headless
        self.log_file = log_file

        self.rp = RobotFileParser()
        self._setup_logger()

    def _setup_logger(self) -> None:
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
        def block_assets(route):
            if route.request.resource_type in ["image", "media", "font"]:
                route.abort()
            else:
                route.continue_()

        page.route("**/*", block_assets)

    def sleep_random(self, min_sec: float = 5.0, max_sec: float = 10.0) -> None:
        wait_time = random.uniform(min_sec, max_sec)
        time.sleep(wait_time)

    def get_department_mapping(self, page: Page) -> Dict[str, str]:
        """
        トップ画面から全学科の『学科名 -> 組織コード(organization)』のマッピング辞書を取得します。
        """
        curriculum_url = f"{self.base_url}/?active=curriculum"
        if not self.rp.can_fetch(self.user_agent, curriculum_url):
            self.logger.warning(f"[DISALLOWED_SKIPPED] {curriculum_url}")
            return {}

        page.goto(curriculum_url, wait_until="networkidle")

        dept_mapping = {}
        radios = page.query_selector_all("input[type='radio']")

        for radio in radios:
            org_code = radio.get_attribute("value")
            label_text = page.evaluate(r"""
                (el) => {
                    const label = document.querySelector(`label[for="${el.id}"]`);
                    if (label) return label.innerText.trim();
                    return el.parentElement ? el.parentElement.innerText.trim() : "";
                }
            """, radio)

            if org_code and label_text:
                dept_mapping[label_text] = org_code

        if "システム情報学科" not in "".join(dept_mapping.keys()):
            dept_mapping["システム情報学科"] = "10010401"

        return dept_mapping

    def get_organization_code(self, dept_mapping: Dict[str, str], department_name: str) -> Optional[str]:
        """学科名キーワードから該当する組織コード(organization)を検索します"""
        clean_target = department_name.replace(" ", "").replace(" ", "")
        for label, code in dept_mapping.items():
            clean_label = label.replace(" ", "").replace(" ", "")
            if clean_target in clean_label:
                return code
        return None

    def get_curriculum_targets(
        self,
        page: Page,
        curriculum_year: str,
        department_name: str,
        organization_code: str
    ) -> List[Dict[str, Any]]:
        """
        カリキュラム一覧ページへ直接アクセスし、対象科目 tr のインデックスリストを取得します。
        """
        direct_url = f"{self.base_url}/curriculum?curriculum={curriculum_year}&organization={organization_code}"
        if not self.rp.can_fetch(self.user_agent, direct_url):
            self.logger.warning(f"[DISALLOWED_SKIPPED] {direct_url}")
            return []

        self.logger.info(f"[ACCESSED_URL] {direct_url}")
        page.goto(direct_url, wait_until="networkidle")

        try:
            page.wait_for_selector("tr.syllabus4-tsuugaku-curriculum-subject", timeout=10000)
        except Exception:
            self.logger.info(f"指定年度 ({curriculum_year}年) / {department_name} のカリキュラムデータが存在しないためスキップします。")
            return []

        tr_elements = page.query_selector_all("tr.syllabus4-tsuugaku-curriculum-subject")
        target_course_targets = []

        for idx, tr in enumerate(tr_elements):
            # 卒業要件外（自由科目・教職課程科目）の除外判定
            is_outside = page.evaluate(r"""
                (el) => {
                    const catContainer = el.closest("div[id^='category-']");
                    if (!catContainer) return false;
                    const catId = catContainer.id;
                    const tabLink = document.querySelector(`a[href="#${catId}"]`);
                    if (tabLink && tabLink.innerText.includes("卒業要件外")) {
                        return true;
                    }
                    return false;
                }
            """, tr)

            if is_outside:
                continue

            subject_code = tr.get_attribute("data-syllabus4-tsuugaku-curriculum-subject_code") or ""
            subject_name = tr.get_attribute("data-syllabus4-tsuugaku-curriculum-subject_name") or ""

            target_course_targets.append({
                "tr_index": idx,
                "listUrl": direct_url,
                "subjectCode": subject_code,
                "subjectName": subject_name,
                "curriculumYear": curriculum_year,
                "department": department_name,
                "organizationCode": organization_code,
                "categoryType": "卒業要件内"
            })

        return target_course_targets

    def fetch_syllabus_detail_by_click(
        self,
        page: Page,
        target_info: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """
        一覧ページ上で tr をクリックし、アコーディオン展開後に表示される 
        li をクリックして【新しいタブ】で開いた詳細ページからデータ抽出後、タブを閉じて復帰します。
        """
        list_url = target_info["listUrl"]
        tr_index = target_info["tr_index"]

        if page.url != list_url:
            page.goto(list_url, wait_until="networkidle")

        detail_page: Optional[Page] = None

        try:
            page.wait_for_selector("tr.syllabus4-tsuugaku-curriculum-subject", timeout=10000)
            tr_locator = page.locator("tr.syllabus4-tsuugaku-curriculum-subject").nth(tr_index)

            # 1. 対象の tr 行を画面内へスクロールしてクリック（アコーディオンを展開）
            tr_locator.scroll_into_view_if_needed()
            tr_locator.click(force=True)
            page.wait_for_timeout(600)

            # 2. 新しいタブのオープンを待機・捕捉しながら li をクリック
            context = page.context

            try:
                with context.expect_page(timeout=10000) as new_page_info:
                    click_success = page.evaluate(r"""
                        (index) => {
                            const trs = Array.from(document.querySelectorAll("tr.syllabus4-tsuugaku-curriculum-subject"));
                            const tr = trs[index];
                            if (!tr) return false;

                            let targetLi = tr.querySelector("li.syllabus4-tsuugaku-curriculum-syllabus-link");
                            if (!targetLi && tr.parentElement) {
                                const lis = Array.from(tr.parentElement.querySelectorAll("li.syllabus4-tsuugaku-curriculum-syllabus-link"));
                                targetLi = lis.find(el => el.offsetWidth > 0 && el.offsetHeight > 0);
                            }
                            if (!targetLi) {
                                const allLis = Array.from(document.querySelectorAll("li.syllabus4-tsuugaku-curriculum-syllabus-link"));
                                targetLi = allLis.find(el => el.offsetWidth > 0 && el.offsetHeight > 0);
                            }

                            if (targetLi) {
                                targetLi.scrollIntoView({ block: 'center', inline: 'center' });
                                const evt = new MouseEvent('click', { bubbles: true, cancelable: true, view: window });
                                targetLi.dispatchEvent(evt);
                                if (typeof targetLi.click === 'function') {
                                    targetLi.click();
                                }
                                return true;
                            }
                            return false;
                        }
                    """, tr_index)

                    if not click_success:
                        self.logger.warning(f"展開された li 要素が見つからないかクリックに失敗しました (tr_index={tr_index})。")
                        return None

                detail_page = new_page_info.value

            except Exception as e:
                self.logger.warning(f"新しいタブの検出に失敗またはタイムアウトしました (tr_index={tr_index}): {e}")
                return None

            # 3. 新しく開いた詳細タブ (detail_page) の読み込み完了を待機し、URLをログ出力
            detail_page.wait_for_load_state("networkidle")
            full_url = detail_page.url
            self.logger.info(f"[ACCESSED_URL] {full_url}")

            if "/detail/" not in full_url:
                self.logger.warning(f"開いたタブが詳細ページではありません。URL: {full_url}")
                detail_page.close()
                return None

            path_parts = urlparse(full_url).path.strip('/').split('/')
            academic_year = path_parts[1] if len(path_parts) > 1 else target_info["curriculumYear"]
            course_id = "/".join(path_parts[2:]) if len(path_parts) > 2 else target_info["subjectCode"]

            try:
                detail_page.wait_for_selector("main.animsition .card .card-content h4, h4, h1", timeout=5000)
            except Exception:
                pass

            # 新規タブ (detail_page) から各項目を抽出
            title = ""
            title_candidates = [
                "main.animsition .card .card-content h4",
                ".card-content h4",
                "h4",
                "h1"
            ]
            for sel in title_candidates:
                elem = detail_page.query_selector(sel)
                if elem:
                    txt = elem.inner_text().strip()
                    if txt and len(txt) > 1 and "シラバス" not in txt:
                        title = txt
                        break

            if not title:
                title = target_info.get("subjectName", "")

            instructor_elem = detail_page.query_selector(".instructor-name, .instructor-info, td:has-text('教員')")
            instructor = instructor_elem.inner_text().strip() if instructor_elem else ""

            year_level_elem = detail_page.query_selector(".year-level, [data-field='year_level']")
            year_level = year_level_elem.inner_text().strip() if year_level_elem else ""

            semester_elem = detail_page.query_selector(".semester, [data-field='semester']")
            semester = semester_elem.inner_text().strip() if semester_elem else ""

            category_elem = detail_page.query_selector(".category, [data-field='category']")
            category = category_elem.inner_text().strip() if category_elem else ""

            credits_elem = detail_page.query_selector(".credits, [data-field='credits']")
            credits_val = credits_elem.inner_text().strip() if credits_elem else ""

            course_type_elem = detail_page.query_selector(".course-type, [data-field='course_type']")
            course_type = course_type_elem.inner_text().strip() if course_type_elem else ""

            summary_elem = detail_page.query_selector(".syllabus-summary, #summary-section, td:has-text('概要')")
            summary = summary_elem.inner_text().strip() if summary_elem else ""

            goals_elem = detail_page.query_selector(".syllabus-goals, #goals-section, td:has-text('目標')")
            goals = goals_elem.inner_text().strip() if goals_elem else ""

            evaluation_elem = detail_page.query_selector(".syllabus-evaluation, #evaluation-section, td:has-text('評価')")
            evaluation = evaluation_elem.inner_text().strip() if evaluation_elem else ""

            textbook_elem = detail_page.query_selector(".syllabus-textbook, #textbook-section")
            textbook_text = textbook_elem.inner_text().strip() if textbook_elem else ""
            has_textbook = bool(textbook_text and "なし" not in textbook_text and "指定しない" not in textbook_text)

            prerequisites_elem = detail_page.query_selector(".syllabus-prerequisites, #prerequisites-section")
            prerequisites = prerequisites_elem.inner_text().strip() if prerequisites_elem else ""

            if not title:
                self.logger.warning(f"[PARSING_FAILED] {full_url}")
                detail_page.close()
                return None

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

            result_data = {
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

            # 4. 詳細タブを閉じ、元の一覧タブへ自動的に復帰
            detail_page.close()

            return result_data

        except Exception as e:
            self.logger.error(f"[ERROR] 科目取得失敗 tr_index={tr_index} - {e}")
            if detail_page:
                try:
                    detail_page.close()
                except Exception:
                    pass
            return None

    def run_full_scrape(
        self,
        departments: Optional[List[str]] = None,
        max_items: Optional[int] = None
    ) -> List[Dict[str, Any]]:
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

            # 1. 学科名 -> 組織コード マッピングを構築
            dept_mapping = self.get_department_mapping(page)

            target_depts = departments or ["システム情報学科"]
            all_course_targets = []

            for c_year in target_years:
                for dept_name in target_depts:
                    org_code = self.get_organization_code(dept_mapping, dept_name)
                    if not org_code:
                        self.logger.warning(f"学科 ({dept_name}) に対応する組織コードが見つかりませんでした。")
                        continue

                    self.logger.info(f"カリキュラム一覧直接取得: {c_year}年度 / {dept_name} (organization={org_code})")
                    targets = self.get_curriculum_targets(page, c_year, dept_name, org_code)
                    all_course_targets.extend(targets)

            self.logger.info(f"抽出対象科目数（重複含む・卒業要件外除外済み）: {len(all_course_targets)}件")

            if max_items is not None and max_items > 0:
                all_course_targets = all_course_targets[:max_items]
                self.logger.info(f"※ max_items={max_items} が指定されているため、アクセス対象を先頭 {len(all_course_targets)} 件に制限します。")

            # 2. 対象科目を 1 件ずつクリック遷移して詳細情報を取得
            for idx, target_info in enumerate(all_course_targets):
                data = self.fetch_syllabus_detail_by_click(page, target_info)
                if data:
                    results.append(data)

                if idx < len(all_course_targets) - 1:
                    self.sleep_random(2.0, 4.0)

            browser.close()

        self.logger.info("==================================================")
        self.logger.info(f"スクレイピング処理完了 (取得成功件数: {len(results)}件)")
        self.logger.info("==================================================")

        return results


if __name__ == "__main__":
    import os
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description="SyllabusScraper 単体テスト用スクリプト")
    parser.add_argument(
        "--no-headless",
        action="store_true",
        help="ブラウザを表示して実行します。"
    )
    args = parser.parse_args()

    load_dotenv()
    base_url = os.getenv("SCRAPING_TARGET_URL")

    try:
        scraper = SyllabusScraper(
            base_url=base_url,
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
            headless=not args.no_headless
        )
        print("--- SyllabusScraper 実行テスト (最大3件取得) ---")
        scraped_data = scraper.run_full_scrape(departments=["システム情報学科"], max_items=3)
        print(f"取得成功データ件数: {len(scraped_data)}")
        for i in scraped_data:
            print("")
            print(i)
            print("")
    except RobotsDisallowedError as e:
        print(f"[安全制御により停止] {e}")