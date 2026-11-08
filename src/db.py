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

    def upsert_batch(self, items: List[Dict[str, Any]]) -> None:
        """
        科目データリストを pgvector 付きで一括保存 (UPSERT) します。
        複合ユニークキー (course_id, academic_year, department, curriculum_year)
        または id 重複時に最新情報で更新されます。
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
            ON CONFLICT (course_id, academic_year, department, curriculum_year) 
            DO UPDATE SET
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
        records = []

        for item in items:
            # ID が指定されていない場合は複合キーから生成
            record_id = item.get("id") or f"{item['academic_year']}_{item['course_id']}"
            
            # category ("教養") と category_type ("必修") を連結 (例: "教養必修")
            raw_category = item.get("category", "")
            raw_category_type = item.get("category_type", "")
            combined_category_type = f"{raw_category}{raw_category_type}".strip() or "卒業要件内"

            # ベクトルの取得 (768次元の数値リスト)
            vector_data = item.get("embedding")

            records.append((
                record_id,
                item.get("course_id", ""),
                item.get("academic_year", ""),
                item.get("curriculum_year", ""),
                item.get("department", ""),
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
                item.get("combined_text", ""),
                item.get("url", ""),
                vector_data,
                now
            ))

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