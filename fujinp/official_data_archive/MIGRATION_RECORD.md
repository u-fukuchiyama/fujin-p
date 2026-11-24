# 公式データ集のデータマイグレーション機能の記録

2026-11-24 の改修で，公式データ集から「データマイグレーション」（全部一括JSONの書き出しと取り込み）を撤去した．
ここにはその機能が何をしていたかと，撤去の理由を残す．
撤去前のコードは GitHub の履歴（2026-10-26 版 v20261026.194814-bb2d29 の routes.py と index.html）で読める．

## 何をしていたか

公式テーブル（登録簿・DDL・全行），単一指標，複合指標を1本のJSON（export_type `official_data_archive_migration`，format_version 3）にまとめて書き出し，別のサイトで読み込んで丸ごと再現した．
書き出しも取り込みもブラウザが組み立て役になり，サーバとはテーブル単位（大きいテーブルは行を約2MBずつに分けて）の短いリクエストでやり取りした．
取り込みは3段階で，最初に移行先の公式データ集を全消去（登録簿の公式テーブルとデータ更新のバックアップ表を DROP し，固有5テーブルを空にする）し，次にテーブルを1本ずつ DDL から作り直して全行を入れ，最後に登録簿・単一指標・複合指標を作り直した．
DDL からは外部キー制約を外して持ち運んだ．
管理グループはサイト間で id が一致しないため名前で持ち運んだ．

撤去したエンドポイントは次の6つである．

- GET /api/migration/manifest（書き出しの目録）
- GET /api/migration/table（1テーブルの DDL と行のページ）
- GET /api/migration/import/plan（移行先の現状）
- POST /api/migration/import/wipe（全消去）
- POST /api/migration/import/table（1テーブルの作り直しと行の投入）
- POST /api/migration/import/definitions（登録簿・指標の作り直し）

あわせて，_strip_foreign_keys，_migration_* の各関数，_mig_is_admin，_mig_ddl_ok，MIG_* の定数を撤去した．
転記で使っていた保護対象の表名（MIG_PROTECTED_TABLES／MIG_PROTECTED_PREFIXES）と名前の検査（_mig_table_ok）は，WRITE_PROTECTED_TABLES／WRITE_PROTECTED_PREFIXES と _write_table_ok に名前を変えて残した．

## 使われ方と撤去の理由

2026-09-30 に，fujinpshowcase 版から新しいプラットフォームの fujinp 版へ公式データ集を移すために作った．
2026-10-26 に fujinpshowcase の全部一括JSONを fujinp へ取り込み直し，その日に fujinpshowcase の廃止を決めた．
これで移行の役目は終わった．

急いで作った機能で，取り込みは移行先の公式データ集を全部消してから作り直す破壊的な作りだった．
今後，公式テーブルはテーブルを個別に運ぶ．
データ更新の記録（版）を残す仕組みが入ったので，全消去で記録ごと消える機能を置いておく理由もなくなった．

画面の「🚚 データマイグレーション」タブは「📦 一括ダウンロード」に戻した．
一覧ドキュメント（指標の動き・テーブル一覧）と定義情報の一括取り出しはそのまま残した．
