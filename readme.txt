`python src/main.py --use-json <filepath>`でJSONファイルからデータを投入(UPSERT)



scraper.pyの実行コマンド例
デフォルト実行（2番目の学科から開始し、5件取得して終了）

python src/scraper.py
4番目の学科（div:nth-child(4)）から開始し、10件取得して終了


python src/scraper.py --limit 10 --dept 4
全学科の残りを件数制限なしで最後まで全件取得（本番収集時）

PowerShell
python src/scraper.py --limit 0 --dept 2