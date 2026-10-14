import os
from typing import Dict, Any, List, Optional
from supabase import create_client, Client


class SupabaseDB:
    def __init__(self, url: Optional[str] = None, service_key: Optional[str] = None):
        """
        SupabaseDB の初期化
        :param url: Supabase URL
        :param service_key: Supabase Service Role Key
        """
        self.url = url or os.getenv("SUPABASE_URL")
        self.service_key = service_key or os.getenv("SUPABASE_SERVICE_ROLE_KEY")

        if not self.url or not self.service_key:
            raise ValueError("SUPABASE_URL または SUPABASE_SERVICE_ROLE_KEY が設定されていません。")

        self.client: Client = create_client(self.url, self.service_key)
        self.table_name = "syllabus_documents"

    def _format_record(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """
        scraper.py / embedder.py の出力辞書を Supabase のテーブル定義（スネークケース）へ整形します。
        """
        return {
            "course_id": item["course_id"],
            "academic_year": item["academic_year"],
            "curriculum_year": item["curriculum_year"],
            "department": item["department"],
            "category_type": item["category_type"],
            "title": item["title"],
            "instructor": item.get("instructor"),
            "year_level": item.get("year_level"),
            "semester": item.get("semester"),
            "category": item.get("category"),
            "credits": item.get("credits"),
            "course_type": item.get("course_type"),
            "summary": item.get("summary"),
            "goals": item.get("goals"),
            "evaluation": item.get("evaluation"),
            "has_textbook": item.get("has_textbook", False),
            "prerequisites": item.get("prerequisites"),
            "combined_text": item["combined_text"],
            "url": item["url"],
            "embedding": item.get("embedding"),  # 768次元配列
        }

    def upsert_syllabus(self, item: Dict[str, Any]) -> Any:
        """
        1件のシラバスデータを Supabase に保存（UPSERT）します。
        複合キー（course_id, academic_year, department, curriculum_year）の衝突時は既存レコードを更新します。
        """
        record = self._format_record(item)
        try:
            response = (
                self.client.table(self.table_name)
                .upsert(
                    record,
                    on_conflict="course_id, academic_year, department, curriculum_year",
                )
                .execute()
            )
            return response
        except Exception as e:
            print(f"[ERROR] Supabase 保存失敗 ({record['course_id']} / {record['department']}): {e}")
            raise e

    def upsert_batch(self, items: List[Dict[str, Any]]) -> None:
        """
        複数のシラバスデータをまとめて一括保存（UPSERT）します。
        """
        if not items:
            return

        records = [self._format_record(item) for item in items]
        try:
            self.client.table(self.table_name).upsert(
                records,
                on_conflict="course_id, academic_year, department, curriculum_year",
            ).execute()
            print(f"[SUCCESS] {len(records)} 件のデータを Supabase に一括保存しました。")
        except Exception as e:
            print(f"[ERROR] Supabase 一括保存失敗: {e}")
            raise e


# 単体動作テスト用
if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    try:
        db = SupabaseDB()
        print("--- SupabaseDB 初期化テスト開始 ---")
        print(f"[SUCCESS] Supabase クライアント初期化成功 ({db.url})")
    except Exception as e:
        print(f"[ERROR] 初期化失敗: {e}")