import os
from typing import Dict, Any, List, Optional
from google import genai
from google.genai import types


class GeminiEmbedder:
    def __init__(self, api_key: Optional[str] = None):
        """
        GeminiEmbedder の初期化
        :param api_key: Gemini API Key
        """
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY が設定されていません。")

        # google-genai SDK クライアントの初期化
        self.client = genai.Client(api_key=self.api_key)
        self.model = "models/gemini-embedding-001"

    def _generate_combined_text(self, item: Dict[str, Any]) -> str:
        """
        JSON の各属性からベクトル化対象の combined_text を動的に生成します。
        (category と category_type は連結せず、そのままそれぞれの位置へ配置)
        """
        has_textbook_str = "あり" if item.get("has_textbook") else "なし"
        prerequisites_str = item.get("prerequisites") or "特になし"

        return f"""開講年度: {item.get('academic_year', '')}
カリキュラム年度: {item.get('curriculum_year', '')}
対象学科: {item.get('department', '')}
履修区分: {item.get('category_type', '')}
科目名: {item.get('title', '')}
科目ID: {item.get('course_id', '')}
担当教員・研究室: {item.get('instructor', '')}
配当年次: {item.get('year_level', '')} | 学期: {item.get('semester', '')} | 種別: {item.get('category', '')} | 単位数: {item.get('credits', '')} | 授業形態: {item.get('course_type', '')}
教科書: {has_textbook_str}
単位習得が望ましい科目: {prerequisites_str}

【授業概要】
{item.get('summary', '')}

【到達目標】
{item.get('goals', '')}

【成績評価の方法および基準】
{item.get('evaluation', '')}"""

    def embed_text(self, text: str) -> List[float]:
        """
        単一のテキストを 768 次元のベクトル配列に変換します。
        """
        if not text or not text.strip():
            raise ValueError("ベクトル化対象のテキストが空です。")

        response = self.client.models.embed_content(
            model=self.model,
            contents=text,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=768
            )
        )
        return response.embeddings[0].values

    def attach_embedding(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """
        1 件の辞書データを受け取り、combined_text を取得・生成したうえで
        ベクトル化して 'embedding' キーを追加して返します。
        """
        text = item.get("combined_text")
        
        # combined_text が存在しない場合は動的に生成して item に格納
        if not text:
            text = self._generate_combined_text(item)
            item["combined_text"] = text

            print(f"==================== [DEBUG] combined_text (ID: {item.get('course_id')}) ====================")
            print(text)
            print("========================================================================================\n")

        vector = self.embed_text(text)
        item["embedding"] = vector
        return item

    def attach_embeddings_batch(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        辞書データのリストを受け取り、
        順次ベクトル化して 'embedding' キーを追加したリストを返します。
        """
        for item in items:
            self.attach_embedding(item)
        return items


# 単体動作テスト用
if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    try:
        embedder = GeminiEmbedder()
        print("--- GeminiEmbedder 単体テスト開始 ---")
        dummy_item = {
            "course_id": "10010401/23002",
            "academic_year": "2026",
            "curriculum_year": "2026",
            "department": "システム情報学科",
            "category_type": "必修",
            "title": "日本語表現",
            "instructor": "金 銀珠",
            "year_level": "1年",
            "semester": "前期",
            "category": "教養",
            "credits": "2",
            "course_type": "講義",
            "summary": "日本語による表現力の基礎を身につけます。",
            "goals": "1. 適切な日本語表現ができる。\n2. レポートを記述できる。",
            "evaluation": "小テスト: 70%\n演習課題: 30%",
            "has_textbook": False,
            "prerequisites": "特になし",
            "url": "https://syllabus.do-johodai.ac.jp/detail/2026/10010401/23002"
        }
        res = embedder.attach_embedding(dummy_item)
        print(f"[SUCCESS] ベクトル化成功: {len(res['embedding'])} 次元の配列を取得しました。")
    except Exception as e:
        print(f"[ERROR] ベクトル化失敗: {e}")