`python src/main.py --use-json <filepath>`でJSONファイルからデータを投入(UPSERT)



scraper.pyの実行コマンド例
デフォルト実行（2番目の学科から開始し、5件取得して終了）
python src/scraper.py

4番目の学科（div:nth-child(4)）から開始し、10件取得して終了
python src/scraper.py --limit 10 --dept 4

全学科の残りを件数制限なしで最後まで全件取得（本番収集時）
python src/scraper.py --limit 0 --dept 2


--deptは2以上 (2=経営情報学部システム情報学科、3=経営情報学部先端経営学科、4=情報メディア学部情報メディア学科...)
--limit 0で無制限に取得


src/main.py

テスト実行（4番目の学科から最大10件を取得 → ベクトル化 → DB保存）
python src/main.py --limit 10 --dept 4

既存の data/syllabus_raw.json を使ってベクトル化・DB保存のみ実行
python src/main.py --use-json data/syllabus_raw.json --limit 5

全学科の本番一括収集・DB登録（件数無制限・2番目の学科から末尾まで）
python src/main.py

VM(などの非GUI環境)で実行するときは --headless を忘れずに(忘れるとエラー)