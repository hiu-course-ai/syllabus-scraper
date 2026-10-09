import os
from typing import List, Optional
from google import genai
from google.genai import types


class GeminiEmbedder:
    def __init__(self, api_key: Optional[str] = None):
        """
        GeminiEmbedder の初期化
        :param api_key: Gemini API Key（指定がない場合は環境変数 GEMINI_API_KEY を使用）
        """
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY が設定されていません。")

        # google-genai SDK クライアント初期化
        self.client = genai.Client(api_key=self.api_key)
        self.model = "models/gemini-embedding-001"

    def embed_text(self, text: str) -> List[float]:
        """
        単一のテキストを 768 次元のベクトル配列に変換します。
        インジェスチョン（DB保存）用の画像・テキスト検索データであるため、
        task_type には RETRIEVAL_DOCUMENT を指定します。
        """
        if not text.strip():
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

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        """
        複数のテキストを順次ベクトル化します。
        """
        return [self.embed_text(t) for t in texts]


# 単体動作テスト用
if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    try:
        embedder = GeminiEmbedder()
        print("--- embedder.py 単体テスト開始 ---")
        test_text = "科目名: アルゴリズムとデータ構造\n担当教員: 情報 太郎\n概要: 計算量アライメントと基本データ構造を学ぶ。"
        vector = embedder.embed_text(test_text)
        print(f"[SUCCESS] ベクトル化成功: {len(vector)} 次元の配列を取得しました。")
    except Exception as e:
        print(f"[ERROR] ベクトル化失敗: {e}")