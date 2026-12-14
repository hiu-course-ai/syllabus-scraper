import os
import logging
from datetime import datetime
from typing import List, Dict, Any
import psycopg2
from psycopg2.extras import execute_values
from pgvector.psycopg2 import register_vector


class SupabaseDB:
    def __init__(self, db_url: str = None, url: str = None, service_key: str = None):
        """
        Direct Connection 用の DB クライアント。
        :param db_url: PostgreSQL 接続文字列 (postgresql://...)
        """
        self.logger = logging.getLogger("HIU_Course_AI_Pipeline")

        # db_url が明示指定されていない場合は環境変数 DATABASE_URL を参照
        self.db_url = db_url or os.getenv("DATABASE_URL")

        if not self.db_url:
            raise ValueError("【エラー】 DATABASE_URL が設定されていません。.env を確認してください。")

        self.table_name = "syllabus_documents"

    def _get_connection(self):
        """PostgreSQL への接続を取得し、pgvector 型を登録します"""
        conn = psycopg2.connect(self.db_url)
        register_vector(conn)
        return conn

    def _generate_combined_text(self, item: Dict[str, Any], combined_category_type: str) -> str:
        """JSON の各属性から検索用の combined_text を動的に生成します"""
        has_textbook_str = "あり" if item.get("has_textbook") else "なし"
        prerequisites_str = item.get("prerequisites") or "特になし"
        category_str = item.get("category", "")

        return f"""開講年度: {item.get('academic_year', '')}
カリキュラム年度: {item.get('curriculum_year', '')}
対象学科: {item.get('department', '')}
履修区分: {combined_category_type}
科目名: {item.get('title', '')}
科目ID: {item.get('course_id', '')}
担当教員・研究室: {item.get('instructor', '')}
配当年次: {item.get('year_level', '')} | 学期: {item.get('semester', '')} | 種別: {category_str} | 単位数: {item.get('credits', '')} | 授業形態: {item.get('course_type', '')}
教科書: {has_textbook_str}
単位習得が望ましい科目: {prerequisites_str}

【授業概要】
{item.get('summary', '')}

【到達目標】
{item.get('goals', '')}

【成績評価の方法および基準】
{item.get('evaluation', '')}"""

    def upsert_batch(self, items: List[Dict[str, Any]]) -> None:
        """
        科目データリストを pgvector 付きで一括保存 (UPSERT) します。
        主キー id (academic_year_curriculum_year_department_course_id) を基準に
        重複時は最新情報で上書き更新されます。
        """
        if not items:
            return

        sql = f"""
            INSERT INTO public.{self.table_name} (
                id,
                course_id,
                academic_year,
                curriculum_year,
                department,
                category_type,
                title,
                instructor,
                year_level,
                semester,
                credits,
                course_type,
                summary,
                goals,
                evaluation,
                has_textbook,
                prerequisites,
                combined_text,
                url,
                embedding,
                updated_at
            ) VALUES %s
            ON CONFLICT (id)
            DO UPDATE SET
                course_id = EXCLUDED.course_id,
                academic_year = EXCLUDED.academic_year,
                curriculum_year = EXCLUDED.curriculum_year,
                department = EXCLUDED.department,
                category_type = EXCLUDED.category_type,
                title = EXCLUDED.title,
                instructor = EXCLUDED.instructor,
                year_level = EXCLUDED.year_level,
                semester = EXCLUDED.semester,
                credits = EXCLUDED.credits,
                course_type = EXCLUDED.course_type,
                summary = EXCLUDED.summary,
                goals = EXCLUDED.goals,
                evaluation = EXCLUDED.evaluation,
                has_textbook = EXCLUDED.has_textbook,
                prerequisites = EXCLUDED.prerequisites,
                combined_text = EXCLUDED.combined_text,
                url = EXCLUDED.url,
                embedding = EXCLUDED.embedding,
                updated_at = EXCLUDED.updated_at;
        """

        now = datetime.now()
        deduped_records: Dict[str, tuple[Any, ...]] = {}

        for item in items:
            # 4要素を文字列化・前後空白除去して正規化
            course_id = str(item.get("course_id") or "").strip()
            academic_year = str(item.get("academic_year") or "").strip()
            curriculum_year = str(item.get("curriculum_year") or "").strip()
            department = str(item.get("department") or "").strip()

            # 複合ユニークキーと1対1で一致する主キー id を常に組み立てる
            record_id = f"{academic_year}_{curriculum_year}_{department}_{course_id}"

            # category ("教養") と category_type ("必修") を連結 (例: "教養必修")
            raw_category = str(item.get("category") or "").strip()
            raw_category_type = str(item.get("category_type") or "").strip()
            combined_category_type = f"{raw_category}{raw_category_type}".strip() or "卒業要件内"

            # JSON に combined_text が存在しない場合は動的に生成
            combined_text = item.get("combined_text")
            if not combined_text:
                combined_text = self._generate_combined_text(item, combined_category_type)

            # ベクトルの取得 (768次元の数値リスト)
            vector_data = item.get("embedding")

            # バッチ内で同一 record_id が重複した場合は後続データで上書き
            deduped_records[record_id] = (
                record_id,
                course_id,
                academic_year,
                curriculum_year,
                department,
                combined_category_type,
                item.get("title", ""),
                item.get("instructor", ""),
                item.get("year_level", ""),
                item.get("semester", ""),
                item.get("credits", ""),
                item.get("course_type", ""),
                item.get("summary", ""),
                item.get("goals", ""),
                item.get("evaluation", ""),
                item.get("has_textbook", False),
                item.get("prerequisites", ""),
                combined_text,
                item.get("url", ""),
                vector_data,
                now,
            )

        records = list(deduped_records.values())

        conn = None
        try:
            conn = self._get_connection()
            with conn.cursor() as cur:
                # execute_values を用いて高速一括バッチ挿入
                execute_values(cur, sql, records)
            conn.commit()
            self.logger.info(f"Supabase (Direct Connection) へ {len(records)} 件のデータを保存完了しました。")

        except Exception as e:
            if conn:
                conn.rollback()
            self.logger.error(f"DB 直接書き込み失敗: {e}")
            raise e

        finally:
            if conn:
                conn.close()