# SPDX-FileCopyrightText: 2026 Toyoaki Nishida
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of FUJIN-P.
# Copyright (C) 2026 Toyoaki Nishida
#
# FUJIN-P is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# FUJIN-P is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with FUJIN-P.  If not, see <https://www.gnu.org/licenses/>.
#
# Source: https://github.com/u-fukuchiyama/fujin-p

"""Claude への依頼文．見取り図 JSON の書式はここが正本（点検は schema.py）"""

REQUEST_TEXT = '''\
添付した FUJIN-P のアプリパッケージ（JSON）を読み，画面とボタンの操作権限を表す「見取り図」を1本の JSON ファイルにして渡してください．FUJIN-P の点検用アプリ「アプアナ」に読み込みます．アプリのコードは直さないでください．

## 進め方

1. パッケージの files から，経路の定義（@…route），権限の判定（デコレータ・before_request・関数の中の判定・呼び出している判定関数），テンプレート（HTML と JavaScript）をすべて読む．
2. 画面側で「ボタンを出す条件」と，処理側で「操作を通す条件」を，別々に読み取る．食い違っていても直したりそろえたりせず，コードのとおりに書く．
3. 判定関数の名前だけで判断せず，中身まで読む（admin を通すか，グループ名は何か，除外はあるか）．
4. 経路は一つも落とさない．画面から呼ばれていない経路は other_routes に書く．
5. 推測で埋めない．コードから決められないことは note に「未確認：…」と書く．
6. 書き終えたら，id の重複と，id の指し先がないものを機械的に点検してから渡す．

## 書式

全体は一つのオブジェクト．文字列は日本語で，画面の利用者が見る言葉を使う．使わない項目は省いてよい．

{
  "format": "fujinp_app_map",
  "format_version": 1,
  "generated_by": "モデル名",
  "generated_at": "YYYY-MM-DD HH:MM:SS",
  "app": {
    "name": "パッケージの app_name",
    "display_name": "表示名", "icon": "絵文字",
    "blueprints": ["registry.blueprints の name"],
    "summary": "何をするアプリかを1〜2文で",
    "package_generated_at": "パッケージの generated_at",
    "files": {"パッケージの files[].path": そのファイルの size（数）}
  },
  "roles":        [ 立場 ],
  "screens":      [ 画面 ],
  "actions":      [ ボタンなど ],
  "other_routes": [ 画面から呼ばれない経路 ],
  "findings":     [ 気づいた点 ]
}

### 立場 roles
{"id": "office", "label": "事務局", "kind": "group", "groups": ["連携審査_管理者"], "includes": [], "definition": "誰のことか．判定関数の中身", "source": "routes.py is_engagement_admin"}
- kind：public（ログイン不要）／login（ログインした人すべて）／category（ユーザ区分）／group（グループ）／relation（申請者本人，その案件の代理委員長など，データごとに決まる立場）
- groups：コードや設定に出てくるグループ名をそのまま書く．設定画面で選ぶ方式なら空にして definition に書く
- includes：この立場の人が自動的に持つ，ほかの立場の id．例：admin が事務局の判定も通るなら，admin の includes に "office"
- ログインした人すべてを表す立場には kind "login" を使う．どの立場の人にも自動的に当てはまる

### 権限 rule（画面・ボタンの shown と allowed に使う）
{"any": ["office", "chair"], "except": ["coi"], "when": "審議中の案件", "source": "routes.py api_vote"}
- any：どれか一つに当てはまれば可．except：当てはまれば不可（any より優先）
- when：立場以外の条件（状態，期限など）を短い言葉で．source：ファイル名と関数名や目印

### 画面 screens
{"id": "index", "title": "案件一覧", "kind": "page", "path": "/ext_engagement/", "allowed": rule, "shows": "何が見えるか．人によって見えるものが違えばそれも", "note": ""}
- kind：page（URL を持つ画面）／tab／modal（重ねて開く窓）／panel（画面の中の区画．見える人が画面と違うときに分ける）
- page 以外は parent に，それを含む画面の id を書く
- path は，コードの経路のとおり．可変部分は <case_id> のように書く（<int:case_id> の int: は省く）．page には必ず書く
- allowed は，処理側がその画面を通す条件．panel などで，画面側だけの条件で出し分けているものは shown に書く

### ボタンなど actions
{"id": "new_submit", "screen": "modal_new", "label": "登録する", "control": "button", "effect": "write", "selector": "#btn-submit-new", "shown": rule, "allowed": rule, "calls": [{"method": "POST", "path": "/ext_engagement/api/case/new"}], "to": "index", "note": ""}
- control：button／link／tab／form／auto（開いたときや入力中に自動で動くもの）
- effect：navigate（画面を移る・窓を開く）／read（読むだけ）／write（データが変わる）／download／notify（通知や送信だけ）．データも変わり通知も出るなら write とし，note に通知を書く
- shown は画面側で出す条件，allowed は処理側で通す条件．サーバを呼ばないものは allowed を省く
- to：押したあとに移る，または開く画面の id．同じ画面に残るだけなら省く．アプリの外へ出るときは to の代わりに "to_outside": "FUJIN-P ダッシュボード" のように書く
- selector：実物の画面でその部品を指す CSS セレクタ．決められなければ省く
- 「✕」「キャンセル」のような閉じるだけのボタンは書かなくてよい

### 画面から呼ばれない経路 other_routes
{"method": "GET", "path": "/…", "allowed": rule, "note": "何のためのものか"}

### 気づいた点 findings
{"level": "check", "title": "短い見出し", "detail": "何がどうなっているか．コードで確かめた事実だけ", "refs": ["関係する画面・ボタン・立場の id"], "source": "routes.py api_x"}
- level：check（人が確かめたほうがよい）／info（知っておくとよい）
- 書くもの：画面側と処理側の食い違い，判定のない書き込み，年度の入ったグループ名の直書き，押せるのに断られるボタン，コメントとコードの食い違い など

できあがった JSON は，ファイル名を app_map_<アプリ名>.json として渡してください．
'''
