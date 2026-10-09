# src/db.py
import os
from typing import Dict, Any, List, Optional
from supabase import create_client, Client


class SupabaseDB:
    def __init__(self, url: Optional[str] = None, service_key: Optional[str] = None):
        """
        SupabaseDB の初期化
        :param url: Supabase URL (未指定時は環境変数 SUPABASE_URL)
        :param service_key: Supabase Service Role Key (未指定時は環境変数 SUPABASE_SERVICE_ROLE_KEY)
        """
        self.url = url or os.getenv("SUPABASE_URL")
        self.service_key = service_key or os.getenv("SUPABASE_SERVICE_ROLE_KEY")

        if not self.url or not self.service_key:
            raise ValueError("SUPABASE_URL または SUPABASE_SERVICE_ROLE_KEY が設定されていません。")

        # Supabase クライアントの初期化
        self.client: Client = create_client(self.url, self.service_key)
        self.table_name = "syllabus_documents"

    def upsert_syllabus(self, data: Dict[str, Any], embedding: List[float]) -> Any:
        """
        スクレイピングデータと 768 次元のベクトルデータを Supabase に保存（UPSERT）します。
        course_id をキーとして既存データが存在する場合は更新、存在しない場合は挿入されます。
        """
        record = {
            "course_id": data["course_id"],
            "title": data["title"],
            "instructor": data["instructor"],
            "content": data["content"],
            "combined_text": data["combined_text"],
            "url": data["url"],
            "embedding": embedding,  # 768次元配列 (vector(768) に対応)
        }

        try:
            # on_conflict="course_id" で重複キー時の挙動を制御
            response = self.client.table(self.table_name).upsert(record, on_conflict="course_id").execute()
            return response
        except Exception as e:
            print(f"[ERROR] Supabase 保存失敗 (course_id: {data.get('course_id')}): {e}")
            raise e

    def upsert_batch(self, items: List[Dict[str, Any]]) -> None:
        """
        複数のシラバスデータとベクトルデータをまとめて一括保存（UPSERT）します。
        items の各要素には 'data' (辞書) と 'embedding' (768次元配列) が含まれている必要があります。
        """
        records = []
        for item in items:
            data = item["data"]
            records.append({
                "course_id": data["course_id"],
                "title": data["title"],
                "instructor": data["instructor"],
                "content": data["content"],
                "combined_text": data["combined_text"],
                "url": data["url"],
                "embedding": item["embedding"]
            })

        if not records:
            return

        try:
            self.client.table(self.table_name).upsert(records, on_conflict="course_id").execute()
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
        print("--- db.py 単体初期化テスト開始 ---")
        print(f"[SUCCESS] Supabase クライアント初期化成功 ({db.url})")
    except Exception as e:
        print(f"[ERROR] 初期化失敗: {e}")