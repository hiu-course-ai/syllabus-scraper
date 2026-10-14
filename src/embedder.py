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
        scraper.py で取得した 1 件の辞書データを受け取り、
        combined_text をベクトル化して 'embedding' キーを追加して返します。
        """
        text = item.get("combined_text", "")
        vector = self.embed_text(text)
        item["embedding"] = vector
        return item

    def attach_embeddings_batch(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        scraper.py で取得した辞書データのリストを受け取り、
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
            "title": "アルゴリズムとデータ構造",
            "combined_text": "開講年度: 2026\n科目名: アルゴリズムとデータ構造\n概要: 基本的なデータ構造とアルゴリズムについて学ぶ。"
        }
        res = embedder.attach_embedding(dummy_item)
        print(f"[SUCCESS] ベクトル化成功: {len(res['embedding'])} 次元の配列を取得しました。")
    except Exception as e:
        print(f"[ERROR] ベクトル化失敗: {e}")