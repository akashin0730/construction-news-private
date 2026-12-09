# construction-news-private（個人用・非公開）

建設業ニュースの**見出しとリンク**を Google News の RSS 検索で集める置き場です。公開の [construction-db](https://github.com/akashin0730/construction-db) とは分けています。

- Google News の利用規約は自動取得と再表示を認めていないため、**このリポジトリは非公開のまま**にし、中身を公開サイトや他の人に出さないでください。
- 本文は取りません。見出し・媒体名・日付・Google News のリンク・媒体のドメイン・当たった検索語だけです。
- 探す語は `scripts/queries.json`（テーマ35語）と、公開側 `groups.json` の主要企業42社。
- 関連企業（法人番号）とテーマは公開側の `scripts/news.py` と `news_themes.json` で付けます。
- データは Releases の `data-latest`：`gnews_articles.parquet`（1行=1記事）、`gnews_company.parquet`（記事×会社）、`gnews_raw.jsonl.gz`（取得の記録）、`gnews_stats.json`。
- 過去分は 2012年〜を3か月ずつ（100件に達した期間は1か月・10日に分けて）さかのぼります。進み具合は `gnews_progress.json`。

手元で見る例（DuckDB）:

```sql
SELECT date, media, title FROM 'gnews_articles.parquet'
WHERE themes LIKE '%shokunin%' ORDER BY date DESC LIMIT 50;
```
