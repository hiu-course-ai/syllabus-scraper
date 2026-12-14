import argparse
import json
import os
import random
import re
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup, Tag
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

# ==========================================
# パス・環境変数設定
# ==========================================
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
ENV_PATH = PROJECT_ROOT / ".env"
LOG_FILE_PATH = (SCRIPT_DIR / "../scraping.log").resolve()

URLS_CACHE_PATH = PROJECT_ROOT / "data/syllabus_urls.json"
OUTPUT_JSON_PATH = PROJECT_ROOT / "data/syllabus_raw.json"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class RobotsDisallowedError(RuntimeError):
    """robots.txt により対象URLへのアクセスが禁止されている場合の例外"""


def load_env_file(env_path: Path = ENV_PATH) -> None:
    """python-dotenv があれば使用し、未導入時は .env を直接パースして環境変数へ読み込む"""
    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=env_path)
        return
    except ImportError:
        pass

    if not env_path.exists():
        return

    with env_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key, val)


# ==========================================
# テキスト正規化・パースユーティリティ
# ==========================================
def normalize_text(text: str | None) -> str:
    """単一行テキストの前後空白・連続空白を正規化する"""
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def normalize_multiline(text: str | None) -> str:
    """複数行テキストの改行を保ちつつ前後空白を除去する"""
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines()]
    cleaned: list[str] = []
    for line in lines:
        if line or (cleaned and cleaned[-1] != ""):
            cleaned.append(line)
    return "\n".join(cleaned).strip()


def get_cell_multiline(el: Tag | None) -> str:
    """要素内の <br> を改行に変換して複数行テキストを取得する"""
    if not el:
        return ""
    clone = BeautifulSoup(str(el), "html.parser")
    for br in clone.find_all("br"):
        br.replace_with("\n")
    return normalize_multiline(clone.get_text())


def normalize_category(main_tab_name: str) -> str:
    """メインタブ名から category（'教養' / '専門'）を抽出する"""
    if "専門" in main_tab_name:
        return "専門"
    if "教養" in main_tab_name:
        return "教養"
    return main_tab_name.replace("教育科目", "").replace("科目", "").strip()


def parse_has_textbook_from_items(li_texts: list[str], fallback_text: str = "") -> bool:
    """教科書欄の li テキスト一覧から教科書有無を判定する"""
    no_textbook_patterns = (
        "なし",
        "無し",
        "指定なし",
        "使用しない",
        "特に指定しない",
        "未定",
        "-",
        "－",
        "―",
    )
    valid_items = [
        t for t in (normalize_text(x) for x in li_texts) if t and t not in no_textbook_patterns
    ]
    if valid_items:
        return True

    cleaned_fallback = normalize_text(fallback_text)
    if cleaned_fallback and cleaned_fallback not in no_textbook_patterns:
        return True

    return False


def parse_url_parts(url: str, fallback_year: str) -> tuple[str, str]:
    """詳細URL（.../detail/<academic_year>/<course_id>）から (academic_year, course_id) を抽出する"""
    match = re.search(r"/detail/([^/]+)/(.+?)(?:[?#].*)?$", url)
    if match:
        return match.group(1).strip(), match.group(2).strip("/")
    return fallback_year, url.rstrip("/").split("/")[-1]


def find_section_td_by_heading(root: Tag, keywords: list[str]) -> Tag | None:
    """nth-child がずれた場合のフォールバックとして、見出しテキストから該当テーブルの td を探す"""
    for div in root.find_all("div", recursive=False):
        heading_text = normalize_text(div.get_text())
        if any(kw in heading_text for kw in keywords):
            td = div.select_one("table tr td")
            if td:
                return td
    return None


def parse_detail_page(html: str, meta: dict[str, str]) -> dict[str, Any]:
    """詳細ページのHTMLを指定の18項目JSONスキーマへパース・正規化する"""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("body > main > div > div")

    # 1. title: body > main > div > div > h4 （h4 > small は除外）
    title = ""
    if root:
        h4 = root.select_one(":scope > h4") or root.select_one("h4")
        if h4:
            for small in h4.select("small"):
                small.decompose()
            title = normalize_text(h4.get_text())

    # 2. 基本情報テーブル（div:nth-child(3) > div > table）
    instructor = ""
    year_level = ""
    semester = ""
    category_type = ""
    credits = ""
    course_type = ""

    if root:
        info_block = root.select_one(":scope > div:nth-child(3)")
        if info_block:
            outer_tr = info_block.select_one("div > table > tbody > tr") or info_block.select_one(
                "div > table > tr"
            )
            if outer_tr:
                outer_tds = outer_tr.find_all("td", recursive=False)

                if len(outer_tds) >= 1:
                    inst_tds = outer_tds[0].select("table tr td:first-child")
                    inst_names = [
                        normalize_text(td.get_text())
                        for td in inst_tds
                        if normalize_text(td.get_text())
                    ]
                    instructor = ", ".join(dict.fromkeys(inst_names))

                if len(outer_tds) >= 2:
                    raw_year = normalize_text(outer_tds[1].get_text())
                    year_match = re.search(r"\d+", raw_year)
                    year_level = f"{year_match.group(0)}年" if year_match else raw_year

                if len(outer_tds) >= 3:
                    semester = normalize_text(outer_tds[2].get_text())

                if len(outer_tds) >= 4:
                    raw_cat_type = normalize_text(outer_tds[3].get_text())
                    if "必修" in raw_cat_type:
                        category_type = "必修"
                    elif "選択" in raw_cat_type:
                        category_type = "選択"
                    else:
                        category_type = raw_cat_type

                if len(outer_tds) >= 5:
                    raw_credits = normalize_text(outer_tds[4].get_text())
                    cred_match = re.search(r"\d+(?:\.\d+)?", raw_credits)
                    credits = cred_match.group(0) if cred_match else raw_credits

                if len(outer_tds) >= 6:
                    ctype_tds = outer_tds[5].select("table tr td")
                    ctypes = [
                        normalize_text(td.get_text())
                        for td in ctype_tds
                        if normalize_text(td.get_text())
                    ]
                    course_type = (
                        "・".join(dict.fromkeys(ctypes))
                        if ctypes
                        else normalize_text(outer_tds[5].get_text())
                    )

    # 3. 各詳細セクション（div:nth-child(6), (7), (9), (11), (13)）
    summary = ""
    goals = ""
    evaluation = ""
    has_textbook = False
    prerequisites = "なし"

    if root:
        summary_td = root.select_one(
            ":scope > div:nth-child(6) > div > table tr td"
        ) or find_section_td_by_heading(root, ["授業概要", "講義概要"])
        summary = get_cell_multiline(summary_td)

        goals_td = root.select_one(
            ":scope > div:nth-child(7) > div > table tr td"
        ) or find_section_td_by_heading(root, ["到達目標", "学習目標"])
        goals = get_cell_multiline(goals_td)

        eval_td = root.select_one(
            ":scope > div:nth-child(9) > div > table tr td"
        ) or find_section_td_by_heading(root, ["成績評価"])
        evaluation = get_cell_multiline(eval_td)

        tb_block = root.select_one(":scope > div:nth-child(11)")
        tb_lis = tb_block.select("div > table tr td > ul > li") if tb_block else []
        tb_li_texts = [li.get_text() for li in tb_lis]
        tb_td = (
            tb_block.select_one("div > table tr td")
            if tb_block
            else find_section_td_by_heading(root, ["教科書", "テキスト"])
        )
        has_textbook = parse_has_textbook_from_items(
            tb_li_texts, tb_td.get_text() if tb_td else ""
        )

        prereq_td = root.select_one(
            ":scope > div:nth-child(13) > div > table tr td"
        ) or find_section_td_by_heading(root, ["履修条件", "単位修得が望ましい", "前提科目"])
        raw_prereq = get_cell_multiline(prereq_td)
        prerequisites = raw_prereq if raw_prereq else "なし"

    url = meta["url"]
    curriculum_year = meta["curriculum_year"]
    department = meta["department"]
    academic_year, course_id = parse_url_parts(url, curriculum_year)
    category = meta.get("category", "")

    return {
        "course_id": course_id,
        "academic_year": academic_year,
        "curriculum_year": curriculum_year,
        "department": department,
        "category_type": category_type,
        "title": title,
        "instructor": instructor,
        "year_level": year_level,
        "semester": semester,
        "category": category,
        "credits": credits,
        "course_type": course_type,
        "summary": summary,
        "goals": goals,
        "evaluation": evaluation,
        "has_textbook": has_textbook,
        "prerequisites": prerequisites,
        "url": url,
    }


# ==========================================
# メインスクレイパークラス
# ==========================================
class SyllabusScraper:
    """公開シラバスサイトから全学科の講義データを収集するスクレイパー"""

    def __init__(
        self,
        base_url: str | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        headless: bool = False,
        log_file: Path | str = LOG_FILE_PATH,
        detail_render_wait_ms: int = 1500,
        base_interval_sec: float = 5.0,
        random_interval_min_sec: float = 1.0,
        random_interval_max_sec: float = 3.0,
        save_every_n: int = 20,
    ) -> None:
        load_env_file(ENV_PATH)
        self.target_url = (base_url or os.getenv("SCRAPING_TARGET_URL", "")).strip()
        if not self.target_url:
            raise ValueError(
                "環境変数 SCRAPING_TARGET_URL が設定されていません。.env ファイルを確認してください。"
            )

        self.user_agent = user_agent
        self.headless = headless
        self.log_file_path = Path(log_file).resolve()
        self.detail_render_wait_ms = detail_render_wait_ms
        self.base_interval_sec = base_interval_sec
        self.random_interval_min_sec = random_interval_min_sec
        self.random_interval_max_sec = random_interval_max_sec
        self.save_every_n = save_every_n

    # ------------------------------------------
    # ログ・待機・ファイル保存ユーティリティ
    # ------------------------------------------
    def _sleep_with_jitter(self) -> float:
        wait_sec = self.base_interval_sec + random.uniform(
            self.random_interval_min_sec, self.random_interval_max_sec
        )
        time.sleep(wait_sec)
        return wait_sec

    def _append_log(self, text: str) -> None:
        self.log_file_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file_path.open("a", encoding="utf-8") as f:
            f.write(text)
            if not text.endswith("\n"):
                f.write("\n")

    def _log_accessed_url(self, url: str, context_label: str = "") -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prefix = f"[{ts}] [ACCESS]"
        if context_label:
            prefix += f" [{context_label}]"
        self._append_log(f"{prefix} {url}")

    @staticmethod
    def _save_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def check_and_log_robots_txt(self) -> None:
        """
        スクレイピング開始前に robots.txt を取得・確認し、
        取得した robots.txt の内容をそのまま ../scraping.log に追記する。
        """
        parsed = urlparse(self.target_url)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError(f"SCRAPING_TARGET_URL の形式が不正です: {self.target_url}")

        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        self._append_log(
            f"\n==================== SCRAPING SESSION START ({ts}) ===================="
        )
        self._log_accessed_url(robots_url, "robots.txt")

        res = requests.get(robots_url, headers={"User-Agent": self.user_agent}, timeout=15)
        robots_body = (
            res.text
            if res.status_code == 200
            else f"(HTTP {res.status_code} - robots.txt 取得不可)"
        )

        self._append_log(f"--- robots.txt ({robots_url}) [HTTP {res.status_code}] ---")
        self._append_log(robots_body)
        self._append_log("--- end of robots.txt ---")

        if res.status_code == 200:
            rp = RobotFileParser()
            rp.set_url(robots_url)
            rp.parse(robots_body.splitlines())
            if not rp.can_fetch("*", self.target_url):
                self._append_log(
                    f"[{ts}] [BLOCKED] robots.txt によりアクセスが禁止されています: {self.target_url}"
                )
                raise RobotsDisallowedError(
                    f"robots.txt により対象URLへのアクセスが禁止されています: {self.target_url}"
                )

    # ------------------------------------------
    # Playwright 操作メソッド
    # ------------------------------------------
    @staticmethod
    def _select_materialize_dropdown(page, input_selector: str, target_text: str) -> None:
        input_el = page.locator(input_selector)
        input_el.wait_for(state="visible", timeout=10000)

        current_val = normalize_text(input_el.input_value())
        if re.fullmatch(rf"{re.escape(target_text)}(?:年度|年)?", current_val):
            return

        input_el.click()
        page.wait_for_timeout(300)

        ul_id = input_el.get_attribute("data-target")
        dropdown_ul = (
            page.locator(f"#{ul_id}") if ul_id else input_el.locator("..").locator("ul")
        )
        dropdown_ul.wait_for(state="visible", timeout=5000)

        option_pattern = re.compile(rf"^\s*{re.escape(target_text)}(?:年度|年)?\s*$")
        target_li = dropdown_ul.locator("li").filter(has_text=option_pattern).first

        if target_li.count() == 0:
            available = [
                normalize_text(t) for t in dropdown_ul.locator("li").all_inner_texts()
            ]
            raise RuntimeError(
                f"プルダウンに '{target_text}' が見つかりません。実際の選択肢: {available}"
            )

        target_li.click()
        page.wait_for_timeout(300)

    @staticmethod
    def _close_bottom_sheet_modal(page) -> None:
        modal = page.locator("#syllabus4-tsuugaku-curriculum-ajax")
        if modal.count() == 0 or not modal.is_visible():
            return

        try:
            page.keyboard.press("Escape")
            modal.wait_for(state="hidden", timeout=1500)
            return
        except PlaywrightTimeoutError:
            pass

        overlay = page.locator(".modal-overlay:visible").first
        if overlay.count() > 0:
            try:
                overlay.click(position={"x": 10, "y": 10}, timeout=2000)
                modal.wait_for(state="hidden", timeout=1500)
                return
            except Exception:
                pass

        page.evaluate(
            """() => {
                const el = document.querySelector('#syllabus4-tsuugaku-curriculum-ajax');
                if (el && window.M && window.M.Modal) {
                    const inst = window.M.Modal.getInstance(el);
                    if (inst) inst.close();
                }
            }"""
        )
        try:
            modal.wait_for(state="hidden", timeout=3000)
        except PlaywrightTimeoutError:
            pass

    def _collect_urls_from_subject_row(
        self, context, page, row_locator, opening_year: str
    ) -> list[str]:
        found_urls: list[str] = []
        modal = page.locator("#syllabus4-tsuugaku-curriculum-ajax")

        try:
            self._close_bottom_sheet_modal(page)
            row_locator.scroll_into_view_if_needed()
            row_locator.click()
            modal.wait_for(state="visible", timeout=10000)

            link_items = modal.locator("li.syllabus4-tsuugaku-curriculum-syllabus-link")
            try:
                link_items.first.wait_for(state="visible", timeout=5000)
            except PlaywrightTimeoutError:
                return found_urls

            item_count = link_items.count()
            if item_count == 0:
                return found_urls

            target_indices = [
                idx
                for idx in range(item_count)
                if opening_year in normalize_text(link_items.nth(idx).inner_text())
            ]
            if not target_indices:
                target_indices = list(range(item_count))

            for idx in target_indices:
                item = link_items.nth(idx)
                item_text = normalize_text(item.inner_text())
                if "国際情報プログラム" in item_text:
                    print(f"      -> スキップ（国際情報プログラム）: {item_text}")
                    continue

                try:
                    with context.expect_page(timeout=8000) as new_page_info:
                        item.scroll_into_view_if_needed()
                        item.click()
                    detail_page = new_page_info.value
                    detail_page.wait_for_load_state("domcontentloaded")
                    detail_url = detail_page.url
                    self._log_accessed_url(detail_url, "Phase 1 - detail tab")
                    if "/detail/" in detail_url:
                        found_urls.append(detail_url)
                    detail_page.close()

                    wait_sec = self._sleep_with_jitter()
                    print(f"      -> 待機完了 ({wait_sec:.2f}秒)")
                except PlaywrightTimeoutError:
                    pass
                finally:
                    for extra in context.pages:
                        if extra != page:
                            try:
                                extra.close()
                            except Exception:
                                pass
        finally:
            self._close_bottom_sheet_modal(page)

        return found_urls

    def _collect_department_urls(
        self,
        context,
        page,
        dept_nth: int,
        curriculum_year: str,
        opening_year: str,
        done_keys: set[tuple[Any, ...]],
        max_new_needed: int | None,
    ) -> tuple[str | None, list[dict[str, str]]]:
        self._log_accessed_url(self.target_url, f"Phase 1 - search top (dept #{dept_nth})")
        page.goto(self.target_url, wait_until="domcontentloaded")

        container_prefix = "#syllabus4-tsuugaku-curriculum-container-internal"
        page.wait_for_selector(container_prefix, timeout=15000)

        self._select_materialize_dropdown(
            page,
            f"{container_prefix} > div:nth-child(1) > div > input",
            curriculum_year,
        )

        dept_block = page.locator(
            f"{container_prefix} > div:nth-child(2) > div:nth-child({dept_nth})"
        )
        if dept_block.count() == 0:
            return None, []

        dept_label_el = dept_block.locator("label").first
        if dept_label_el.count() == 0:
            return "", []

        department_name = normalize_text(dept_label_el.inner_text())
        if not department_name:
            return "", []

        if "医療情報学部" in department_name:
            print(f"\n[Phase 1] 学科 #{dept_nth} スキップ（対象外学部）: {department_name}")
            return "", []

        print(f"\n[Phase 1] 学科 #{dept_nth} 開始: {department_name}")
        dept_label_el.click()
        page.wait_for_timeout(300)

        if opening_year != curriculum_year:
            page.locator(f"{container_prefix} > div.switch > label").click()
            page.wait_for_timeout(300)
            self._select_materialize_dropdown(
                page,
                f"{container_prefix} > div:nth-child(4) > div > input",
                opening_year,
            )

        page.locator(f"{container_prefix} > div.input-field.right-align > button").click()

        result_root = page.locator("body > main > div:nth-child(2)")
        result_root.wait_for(state="visible", timeout=15000)
        page.wait_for_timeout(500)

        if page.url != self.target_url:
            self._log_accessed_url(page.url, f"Phase 1 - search result ({department_name})")

        # body > main > div:nth-child(2) > div > div.row > ul > li > a
        main_tabs = result_root.locator("div > div.row > ul > li > a")
        tab_count = main_tabs.count()
        print(f"  メインタブ数: {tab_count}")

        collected: list[dict[str, str]] = []
        seen_urls_in_dept: set[str] = set()

        for i in range(tab_count):
            if max_new_needed is not None and len(collected) >= max_new_needed:
                break

            tab = main_tabs.nth(i)
            main_tab_name = normalize_text(tab.inner_text())

            if "卒業要件外" in main_tab_name:
                print(f"  [{main_tab_name}] 卒業要件外のためスキップ")
                continue

            category = normalize_category(main_tab_name)
            tab.click()
            page.wait_for_timeout(400)

            sub_tabs = result_root.locator("div[id^='category-']:visible > ul > li > a")
            has_sub_tabs = sub_tabs.count() > 0

            scopes: list[tuple[str | None, Any]] = []
            if has_sub_tabs:
                for j in range(sub_tabs.count()):
                    st = sub_tabs.nth(j)
                    scopes.append((normalize_text(st.inner_text()), st))
            else:
                scopes.append((None, None))

            for sub_tab_name, sub_tab_el in scopes:
                if max_new_needed is not None and len(collected) >= max_new_needed:
                    break

                if sub_tab_name and "卒業要件外" in sub_tab_name:
                    print(f"  [{main_tab_name} / {sub_tab_name}] 卒業要件外のためスキップ")
                    continue

                if sub_tab_el is not None:
                    sub_tab_el.click()
                    page.wait_for_timeout(400)

                subject_rows = result_root.locator(
                    "tr.syllabus4-tsuugaku-curriculum-subject:visible"
                )
                if subject_rows.count() == 0:
                    subject_rows = result_root.locator("table tbody tr:visible")

                row_count = subject_rows.count()
                print(f"  [{main_tab_name} / {sub_tab_name or '区分なし'}] 科目行数: {row_count}")

                for r in range(row_count):
                    if max_new_needed is not None and len(collected) >= max_new_needed:
                        break

                    row = subject_rows.nth(r)
                    row_text = normalize_text(row.inner_text())
                    if "国際情報プログラム" in row_text:
                        print(f"    -> スキップ（国際情報プログラム）: {row_text}")
                        continue

                    detail_urls = self._collect_urls_from_subject_row(
                        context, page, row, opening_year
                    )
                    for d_url in detail_urls:
                        if max_new_needed is not None and len(collected) >= max_new_needed:
                            break
                        if d_url in seen_urls_in_dept:
                            continue
                        seen_urls_in_dept.add(d_url)

                        ac_year, c_id = parse_url_parts(d_url, curriculum_year)
                        unique_key = (c_id, ac_year, curriculum_year, department_name)
                        if unique_key in done_keys:
                            continue

                        collected.append(
                            {
                                "url": d_url,
                                "category": category,
                                "sub_tab": sub_tab_name or "",
                                "curriculum_year": curriculum_year,
                                "department": department_name,
                            }
                        )
                        print(f"    -> URL収集 ({len(collected)}): {d_url}")

        print(f"[Phase 1] {department_name}: 新規対象URL {len(collected)} 件を収集しました。")
        return department_name, collected

    def _fetch_details_batch(
        self,
        page,
        url_entries: list[dict[str, str]],
        records: list[dict[str, Any]],
        done_keys: set[tuple[Any, ...]],
        newly_fetched_total: int,
        limit: int | None,
    ) -> list[dict[str, Any]]:
        """学科単位のURLリストを詳細取得し、今回新規取得したレコード一覧を返す"""
        dept_new_records: list[dict[str, Any]] = []

        for idx, meta in enumerate(url_entries, start=1):
            if limit is not None and (newly_fetched_total + len(dept_new_records)) >= limit:
                break

            url = meta["url"]
            curriculum_year = meta["curriculum_year"]
            department_name = meta["department"]
            academic_year, course_id = parse_url_parts(url, curriculum_year)
            unique_key = (course_id, academic_year, curriculum_year, department_name)

            if unique_key in done_keys:
                continue

            try:
                self._log_accessed_url(url, f"Phase 2 - detail ({department_name})")
                page.goto(url, wait_until="domcontentloaded", timeout=15000)

                try:
                    page.wait_for_selector(
                        "body > main > div > div > div:nth-child(3) table",
                        timeout=10000,
                    )
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_timeout(self.detail_render_wait_ms)

                html = page.content()
                record = parse_detail_page(html, meta)

                if "国際情報プログラム" in record.get("title", ""):
                    wait_sec = self._sleep_with_jitter()
                    print(
                        f"[Phase 2] ({idx}/{len(url_entries)}) スキップ（国際情報プログラム） "
                        f"(待機 {wait_sec:.2f}秒): {record['course_id']} | {record['title']}"
                    )
                    continue

                records.append(record)
                dept_new_records.append(record)
                done_keys.add(unique_key)

                current_total = newly_fetched_total + len(dept_new_records)
                wait_sec = self._sleep_with_jitter()
                limit_disp = f"{current_total}/{limit}" if limit is not None else f"{current_total}"
                print(
                    f"[Phase 2] ({idx}/{len(url_entries)} | 累計新規 {limit_disp}) 取得完了 "
                    f"(待機 {wait_sec:.2f}秒): {record['department']} | "
                    f"{record['course_id']} | {record['title']} "
                    f"[{record['category']}/{record['category_type']}]"
                )

                if current_total % self.save_every_n == 0:
                    self._save_json(OUTPUT_JSON_PATH, records)
                    print(f"  -> 途中保存完了（合計 {len(records)} 件）")

            except Exception as e:
                print(f"[Phase 2] エラー ({url}): {e}")
                self._append_log(
                    f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [ERROR] {url} -> {e}"
                )

        self._save_json(OUTPUT_JSON_PATH, records)
        return dept_new_records

    # ------------------------------------------
    # 公開パイプライン API
    # ------------------------------------------
    def iter_scrape(
        self,
        start_dept: int = 2,
        limit: int | None = 5,
        target_year: str = "2026",
    ) -> Iterator[list[dict[str, Any]]]:
        """
        start_dept (div:nth-child(?), 2以上) から順に全学科を走査し、
        学科ごとに新規取得したレコードリストを yield する（main.py パイプライン連携用）。
        """
        if start_dept < 2:
            raise ValueError(
                f"start_dept には 2 以上を指定してください（1はラベル要素です）。指定値: {start_dept}"
            )

        effective_limit: int | None = limit if (limit is not None and limit > 0) else None
        target_year = target_year.strip()

        self.check_and_log_robots_txt()

        existing_records: list[dict[str, Any]] = []
        if OUTPUT_JSON_PATH.exists():
            with OUTPUT_JSON_PATH.open("r", encoding="utf-8") as f:
                existing_records = json.load(f)

        done_keys: set[tuple[Any, ...]] = {
            (
                r.get("course_id"),
                r.get("academic_year"),
                r.get("curriculum_year"),
                r.get("department"),
            )
            for r in existing_records
        }

        all_collected_urls: list[dict[str, str]] = []
        if URLS_CACHE_PATH.exists():
            with URLS_CACHE_PATH.open("r", encoding="utf-8") as f:
                all_collected_urls = json.load(f)

        records = list(existing_records)
        newly_fetched_total = 0

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context = browser.new_context(user_agent=self.user_agent)
            page = context.new_page()

            page.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in ("image", "media", "font")
                else route.continue_(),
            )

            page.goto(self.target_url, wait_until="domcontentloaded")
            container_prefix = "#syllabus4-tsuugaku-curriculum-container-internal"
            page.wait_for_selector(container_prefix, timeout=15000)

            total_dept_children = page.locator(
                f"{container_prefix} > div:nth-child(2) > div"
            ).count()
            print(
                f"学科コンテナ内の総要素数: {total_dept_children}"
                f"（{start_dept}番目〜{total_dept_children}番目を走査）"
            )

            if start_dept > total_dept_children:
                print(
                    f"指定された開始学科インデックス {start_dept} は要素総数（{total_dept_children}）を超えているため終了します。"
                )
                browser.close()
                return

            for dept_nth in range(start_dept, total_dept_children + 1):
                if effective_limit is not None and newly_fetched_total >= effective_limit:
                    break

                remaining = (
                    (effective_limit - newly_fetched_total)
                    if effective_limit is not None
                    else None
                )

                dept_name, dept_urls = self._collect_department_urls(
                    context=context,
                    page=page,
                    dept_nth=dept_nth,
                    curriculum_year=target_year,
                    opening_year=target_year,
                    done_keys=done_keys,
                    max_new_needed=remaining,
                )

                if dept_name is None:
                    break
                if dept_name == "" or not dept_urls:
                    continue

                all_collected_urls.extend(dept_urls)
                self._save_json(URLS_CACHE_PATH, all_collected_urls)

                dept_new_records = self._fetch_details_batch(
                    page=page,
                    url_entries=dept_urls,
                    records=records,
                    done_keys=done_keys,
                    newly_fetched_total=newly_fetched_total,
                    limit=effective_limit,
                )

                if dept_new_records:
                    newly_fetched_total += len(dept_new_records)
                    yield dept_new_records

            browser.close()

        self._save_json(OUTPUT_JSON_PATH, records)
        print(
            f"\n[Scraper] 全処理完了: 今回新規取得 {newly_fetched_total} 件 / "
            f"累計保存 {len(records)} 件 -> {OUTPUT_JSON_PATH}"
        )

    def run(
        self,
        start_dept: int = 2,
        limit: int | None = 5,
        target_year: str = "2026",
    ) -> list[dict[str, Any]]:
        """今回新規取得した全レコードをまとめて返す"""
        collected_new: list[dict[str, Any]] = []
        for batch in self.iter_scrape(
            start_dept=start_dept,
            limit=limit,
            target_year=target_year,
        ):
            collected_new.extend(batch)
        return collected_new


# ==========================================
# 単体実行 CLI
# ==========================================
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="公開シラバススクレイパー（全学科連続実行・開始学科/最大件数指定対応）"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=5,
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
        "--headless",
        action="store_true",
        help="ブラウザを表示せずヘッドレスモードで実行する",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    scraper = SyllabusScraper(headless=args.headless)
    scraper.run(
        start_dept=args.dept,
        limit=args.limit,
        target_year=args.year,
    )


if __name__ == "__main__":
    main()