import shutil
from pathlib import Path


def resolve_data_dir() -> Path:
    """スクリプトの配置場所（プロジェクトルート or src/）から data ディレクトリを特定する"""
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent if script_dir.name == "src" else script_dir
    return project_root / "data"


def cleanup_data_dir() -> None:
    data_dir = resolve_data_dir()

    if not data_dir.exists():
        print(f"削除対象が見つかりません（既に削除済みです）: {data_dir}")
        return

    if not data_dir.is_dir():
        raise RuntimeError(f"ディレクトリではないため削除を中止しました: {data_dir}")

    target_files = [p.name for p in data_dir.iterdir()]
    shutil.rmtree(data_dir)
    print(f"削除完了: {data_dir}")
    if target_files:
        print(f"削除されたファイル: {', '.join(target_files)}")


if __name__ == "__main__":
    cleanup_data_dir()