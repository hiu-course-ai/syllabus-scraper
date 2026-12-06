import json
import os
import random
import re
import time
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


def load_env_file(env_path: Path) -> None:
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


load_env_file(ENV_PATH)

SCRAPING_TARGET_URL = os.getenv("SCRAPING_TARGET_URL", "").strip()

# ==========================================
# スクレイピング対象条件設定
# ==========================================
CURRICULUM_YEAR = "2026"
OPENING_YEAR = "2026"
DEPARTMENT_LABEL = "システム情報学科"

# 動作確認時は 5 などに設定し、全件取得時は None に変更してください
MAX_DETAIL_FETCH: int | None = 5

# Phase 2 で詳細ページを開いた後の描画待機時間（ミリ秒）
DETAIL_RENDER_WAIT_MS = 1500

# リクエスト間隔設定（ベース5秒 + ランダム1〜3秒）と途中保存の間隔（件数）
BASE_INTERVAL_SEC = 5.0
RANDOM_INTERVAL_MIN_SEC = 1.0
RANDOM_INTERVAL_MAX_SEC = 3.0
SAVE_EVERY_N = 20

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def sleep_with_jitter() -> float:
    """ベース5秒 + ランダム1〜3秒待機し、実際の待機秒数を返す"""
    wait_sec = BASE_INTERVAL_SEC + random.uniform(
        RANDOM_INTERVAL_MIN_SEC, RANDOM_INTERVAL_MAX_SEC
    )
    time.sleep(wait_sec)
    return wait_sec


# ==========================================
# ロギング・robots.txt 確認処理
# ==========================================
def append_log(text: str) -> None:
    """../scraping.log へテキストを追記する"""
    LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE_PATH.open("a", encoding="utf-8") as f:
        f.write(text)
        if not text.endswith("\n"):
            f.write("\n")


def log_accessed_url(url: str, context_label: str = "") -> None:
    """アクセスした URL をタイムスタンプ付きで ../scraping.log に追記する"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    prefix = f"[{ts}] [ACCESS]"
    if context_label:
        prefix += f" [{context_label}]"
    append_log(f"{prefix} {url}")


def check_and_log_robots_txt(target_url: str) -> None:
    """
    スクレイピング開始前に robots.txt を取得・確認し、
    取得した robots.txt の内容をそのまま ../scraping.log に追記する。
    """
    parsed = urlparse(target_url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"SCRAPING_TARGET_URL の形式が不正です: {target_url}")

    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    append_log(f"\n==================== SCRAPING SESSION START ({ts}) ====================")
    log_accessed_url(robots_url, "robots.txt")

    res = requests.get(robots_url, headers={"User-Agent": USER_AGENT}, timeout=15)
    robots_body = (
        res.text
        if res.status_code == 200
        else f"(HTTP {res.status_code} - robots.txt 取得不可)"
    )

    append_log(f"--- robots.txt ({robots_url}) [HTTP {res.status_code}] ---")
    append_log(robots_body)
    append_log("--- end of robots.txt ---")

    if res.status_code == 200:
        rp = RobotFileParser()
        rp.set_url(robots_url)
        rp.parse(robots_body.splitlines())
        if not rp.can_fetch("*", target_url):
            append_log(
                f"[{ts}] [BLOCKED] robots.txt によりアクセスが禁止されています: {target_url}"
            )
            raise RuntimeError(
                f"robots.txt により対象URLへのアクセスが禁止されています: {target_url}"
            )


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


def parse_url_parts(url: str) -> tuple[str, str]:
    """詳細URL（.../detail/<academic_year>/<course_id>）から (academic_year, course_id) を抽出する"""
    match = re.search(r"/detail/([^/]+)/(.+?)(?:[?#].*)?$", url)
    if match:
        return match.group(1).strip(), match.group(2).strip("/")
    return OPENING_YEAR, url.rstrip("/").split("/")[-1]


def find_section_td_by_heading(root: Tag, keywords: list[str]) -> Tag | None:
    """nth-child がずれた場合のフォールバックとして、見出しテキストから該当テーブルの td を探す"""
    for div in root.find_all("div", recursive=False):
        heading_text = normalize_text(div.get_text())
        if any(kw in heading_text for kw in keywords):
            td = div.select_one("table tr td")
            if td:
                return td
    return None


# ==========================================
# 詳細ページ HTML パース処理
# ==========================================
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

                # td:nth-child(1) > table > tbody > tr > td:nth-child(1) -> instructor
                if len(outer_tds) >= 1:
                    inst_tds = outer_tds[0].select("table tr td:first-child")
                    inst_names = [
                        normalize_text(td.get_text())
                        for td in inst_tds
                        if normalize_text(td.get_text())
                    ]
                    instructor = ", ".join(dict.fromkeys(inst_names))

                # td:nth-child(2) -> year_level
                if len(outer_tds) >= 2:
                    raw_year = normalize_text(outer_tds[1].get_text())
                    year_match = re.search(r"\d+", raw_year)
                    year_level = f"{year_match.group(0)}年" if year_match else raw_year

                # td:nth-child(3) -> semester
                if len(outer_tds) >= 3:
                    semester = normalize_text(outer_tds[2].get_text())

                # td:nth-child(4) -> category_type
                if len(outer_tds) >= 4:
                    raw_cat_type = normalize_text(outer_tds[3].get_text())
                    if "必修" in raw_cat_type:
                        category_type = "必修"
                    elif "選択" in raw_cat_type:
                        category_type = "選択"
                    else:
                        category_type = raw_cat_type

                # td:nth-child(5) -> credits
                if len(outer_tds) >= 5:
                    raw_credits = normalize_text(outer_tds[4].get_text())
                    cred_match = re.search(r"\d+(?:\.\d+)?", raw_credits)
                    credits = cred_match.group(0) if cred_match else raw_credits

                # td:nth-child(6) > table > tbody > tr > td -> course_type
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
        # summary: div:nth-child(6) > div > table > tbody > tr > td
        summary_td = root.select_one(
            ":scope > div:nth-child(6) > div > table tr td"
        ) or find_section_td_by_heading(root, ["授業概要", "講義概要"])
        summary = get_cell_multiline(summary_td)

        # goals: div:nth-child(7) > div > table > tbody > tr > td
        goals_td = root.select_one(
            ":scope > div:nth-child(7) > div > table tr td"
        ) or find_section_td_by_heading(root, ["到達目標", "学習目標"])
        goals = get_cell_multiline(goals_td)

        # evaluation: div:nth-child(9) > div > table > tbody > tr > td
        eval_td = root.select_one(
            ":scope > div:nth-child(9) > div > table tr td"
        ) or find_section_td_by_heading(root, ["成績評価"])
        evaluation = get_cell_multiline(eval_td)

        # has_textbook: div:nth-child(11) > div > table > tbody > tr > td > ul > li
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

        # prerequisites: div:nth-child(13) > div > table > tbody > tr > td
        prereq_td = root.select_one(
            ":scope > div:nth-child(13) > div > table tr td"
        ) or find_section_td_by_heading(root, ["履修条件", "単位修得が望ましい", "前提科目"])
        raw_prereq = get_cell_multiline(prereq_td)
        prerequisites = raw_prereq if raw_prereq else "なし"

    url = meta["url"]
    academic_year, course_id = parse_url_parts(url)
    category = meta.get("category", "")

    return {
        "course_id": course_id,
        "academic_year": academic_year,
        "curriculum_year": CURRICULUM_YEAR,
        "department": DEPARTMENT_LABEL,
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
# Phase 1: Playwright による URL 収集
# ==========================================
def select_materialize_dropdown(page, input_selector: str, target_text: str) -> None:
    """Materialize CSS のプルダウン（input + data-target の ul）を選択する"""
    input_el = page.locator(input_selector)
    input_el.wait_for(state="visible", timeout=10000)

    current_val = normalize_text(input_el.input_value())
    if re.fullmatch(rf"{re.escape(target_text)}(?:年度|年)?", current_val):
        print(f"  プルダウン選択済み: {current_val}")
        return

    input_el.click()
    page.wait_for_timeout(300)

    ul_id = input_el.get_attribute("data-target")
    dropdown_ul = page.locator(f"#{ul_id}") if ul_id else input_el.locator("..").locator("ul")
    dropdown_ul.wait_for(state="visible", timeout=5000)

    option_pattern = re.compile(rf"^\s*{re.escape(target_text)}(?:年度|年)?\s*$")
    target_li = dropdown_ul.locator("li").filter(has_text=option_pattern).first

    if target_li.count() == 0:
        available = [normalize_text(t) for t in dropdown_ul.locator("li").all_inner_texts()]
        raise RuntimeError(
            f"プルダウンに '{target_text}' が見つかりません。実際の選択肢: {available}"
        )

    target_li.click()
    page.wait_for_timeout(300)


def close_bottom_sheet_modal(page) -> None:
    """開いている Materialize CSS のボトムシートモーダルを確実に閉じる"""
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


def collect_urls_from_subject_row(context, page, row_locator) -> list[str]:
    """
    科目行（tr）をクリックしてボトムシートモーダルを開き、
    モーダル内の詳細リンク（li）をクリックして詳細URLを収集する。
    """
    found_urls: list[str] = []
    modal = page.locator("#syllabus4-tsuugaku-curriculum-ajax")

    try:
        close_bottom_sheet_modal(page)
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
            if OPENING_YEAR in normalize_text(link_items.nth(idx).inner_text())
        ]
        if not target_indices:
            target_indices = list(range(item_count))

        for idx in target_indices:
            item = link_items.nth(idx)
            try:
                with context.expect_page(timeout=8000) as new_page_info:
                    item.scroll_into_view_if_needed()
                    item.click()
                detail_page = new_page_info.value
                detail_page.wait_for_load_state("domcontentloaded")
                detail_url = detail_page.url
                log_accessed_url(detail_url, "Phase 1 - detail tab")
                if "/detail/" in detail_url:
                    found_urls.append(detail_url)
                detail_page.close()

                wait_sec = sleep_with_jitter()
                print(f"    -> 待機完了 ({wait_sec:.2f}秒)")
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
        close_bottom_sheet_modal(page)

    return found_urls


def collect_syllabus_urls(target_url: str) -> list[dict[str, str]]:
    """Phase 1: Playwright で検索フォームを操作し、全タブの詳細URLと区分情報を収集する"""
    collected: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(user_agent=USER_AGENT)
        page = context.new_page()

        page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "media", "font")
            else route.continue_(),
        )

        print(f"[Phase 1] アクセス中: {target_url}")
        log_accessed_url(target_url, "Phase 1 - search top")
        page.goto(target_url, wait_until="domcontentloaded")

        container_prefix = "#syllabus4-tsuugaku-curriculum-container-internal"
        page.wait_for_selector(container_prefix, timeout=15000)

        select_materialize_dropdown(
            page,
            f"{container_prefix} > div:nth-child(1) > div > input",
            CURRICULUM_YEAR,
        )

        dept_label = (
            page.locator(f"{container_prefix} > div:nth-child(2) label")
            .filter(has_text=DEPARTMENT_LABEL)
            .first
        )
        dept_label.click()
        page.wait_for_timeout(300)

        if OPENING_YEAR != CURRICULUM_YEAR:
            page.locator(f"{container_prefix} > div.switch > label").click()
            page.wait_for_timeout(300)
            select_materialize_dropdown(
                page,
                f"{container_prefix} > div:nth-child(4) > div > input",
                OPENING_YEAR,
            )

        page.locator(f"{container_prefix} > div.input-field.right-align > button").click()

        result_root = page.locator("body > main > div:nth-child(2)")
        result_root.wait_for(state="visible", timeout=15000)
        page.wait_for_timeout(500)

        if page.url != target_url:
            log_accessed_url(page.url, "Phase 1 - search result")

        main_tabs = result_root.locator("div > div.row > ul > li > a")
        tab_count = main_tabs.count()
        print(f"[Phase 1] メインタブ数: {tab_count}")

        for i in range(tab_count):
            if MAX_DETAIL_FETCH is not None and len(collected) >= MAX_DETAIL_FETCH:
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
                if MAX_DETAIL_FETCH is not None and len(collected) >= MAX_DETAIL_FETCH:
                    break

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
                    if MAX_DETAIL_FETCH is not None and len(collected) >= MAX_DETAIL_FETCH:
                        break

                    row = subject_rows.nth(r)
                    detail_urls = collect_urls_from_subject_row(context, page, row)
                    for d_url in detail_urls:
                        if d_url not in seen_urls:
                            seen_urls.add(d_url)
                            collected.append(
                                {
                                    "url": d_url,
                                    "category": category,
                                    "sub_tab": sub_tab_name or "",
                                }
                            )
                            print(f"    -> URL収集 ({len(collected)}): {d_url}")

        browser.close()

    URLS_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with URLS_CACHE_PATH.open("w", encoding="utf-8") as f:
        json.dump(collected, f, ensure_ascii=False, indent=2)

    print(f"[Phase 1] 完了: {len(collected)} 件のURLを {URLS_CACHE_PATH} に保存しました。")
    return collected


# ==========================================
# Phase 2: Playwright による詳細ページ取得 & パース
# ==========================================
def save_records(records: list[dict[str, Any]]) -> None:
    OUTPUT_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_JSON_PATH.open("w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)


def fetch_all_details(url_entries: list[dict[str, str]]) -> list[dict[str, Any]]:
    """
    Phase 2: 収集した詳細URLを Playwright で開き、JS描画完了のため1.5秒待機してから
    HTMLを取得・パースして保存する（レジューム対応）
    """
    existing_records: list[dict[str, Any]] = []
    if OUTPUT_JSON_PATH.exists():
        with OUTPUT_JSON_PATH.open("r", encoding="utf-8") as f:
            existing_records = json.load(f)

    done_keys = {
        (
            r.get("course_id"),
            r.get("academic_year"),
            r.get("curriculum_year"),
            r.get("department"),
        )
        for r in existing_records
    }

    records = list(existing_records)
    newly_fetched = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(user_agent=USER_AGENT)
        page = context.new_page()

        page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "media", "font")
            else route.continue_(),
        )

        for idx, meta in enumerate(url_entries, start=1):
            if MAX_DETAIL_FETCH is not None and len(records) >= MAX_DETAIL_FETCH:
                break

            url = meta["url"]
            academic_year, course_id = parse_url_parts(url)
            unique_key = (course_id, academic_year, CURRICULUM_YEAR, DEPARTMENT_LABEL)

            if unique_key in done_keys:
                continue

            try:
                log_accessed_url(url, "Phase 2 - detail")
                page.goto(url, wait_until="domcontentloaded", timeout=15000)

                # 基本情報テーブルの描画を待ち、さらに1.5秒待機してJSの非同期描画を完了させる
                try:
                    page.wait_for_selector(
                        "body > main > div > div > div:nth-child(3) table",
                        timeout=10000,
                    )
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_timeout(DETAIL_RENDER_WAIT_MS)

                html = page.content()
                record = parse_detail_page(html, meta)
                records.append(record)
                done_keys.add(unique_key)
                newly_fetched += 1

                wait_sec = sleep_with_jitter()
                print(
                    f"[Phase 2] ({idx}/{len(url_entries)}) 取得完了 (待機 {wait_sec:.2f}秒): "
                    f"{record['course_id']} | {record['title']} "
                    f"[{record['category']}/{record['category_type']}] "
                    f"教員:{record['instructor']} / {record['year_level']} / {record['semester']}"
                )

                if newly_fetched % SAVE_EVERY_N == 0:
                    save_records(records)
                    print(f"  -> 途中保存完了（計 {len(records)} 件）")

            except Exception as e:
                print(f"[Phase 2] エラー ({url}): {e}")
                append_log(
                    f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [ERROR] {url} -> {e}"
                )

        browser.close()

    save_records(records)
    print(f"[Phase 2] 完了: 合計 {len(records)} 件を {OUTPUT_JSON_PATH} に保存しました。")
    return records


def main() -> None:
    if not SCRAPING_TARGET_URL:
        raise ValueError(
            "環境変数 SCRAPING_TARGET_URL が設定されていません。.env ファイルを確認してください。"
        )

    # 1. robots.txt の確認と ../scraping.log への記録
    check_and_log_robots_txt(SCRAPING_TARGET_URL)

    # 2. Phase 1: URLリスト収集（キャッシュがあれば再利用）
    if URLS_CACHE_PATH.exists():
        print(f"既存のURLキャッシュを読み込みます: {URLS_CACHE_PATH}")
        with URLS_CACHE_PATH.open("r", encoding="utf-8") as f:
            url_entries = json.load(f)
    else:
        url_entries = collect_syllabus_urls(SCRAPING_TARGET_URL)

    # 3. Phase 2: 詳細ページを Playwright で取得（1.5秒描画待機）& パース
    fetch_all_details(url_entries)


if __name__ == "__main__":
    main()