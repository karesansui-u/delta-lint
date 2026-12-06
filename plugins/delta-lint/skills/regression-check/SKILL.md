---
name: regression-check
description: >
  デグレ（リグレッション）チェックの入口。Checks whether a code change breaks existing
  behavior, at any stage: an idea or design before implementation, uncommitted changes,
  the last commit, a PR, a branch diff, or a post-release diff. Use this whenever the
  user asks about デグレ / リグレッション / regression, or whether a change affects or
  breaks something that already works: "/regression-check", "regression check",
  "デグレチェックして", "デグレないか確認", "デグレ確認", "リグレッション確認",
  "影響範囲確認", "この修正で他に影響ない？", "既存の動きが壊れていないか見て",
  "仕様検討でデグレ確認", "リリース前デグレ", "リリース後デグレ", even if they do not
  name this skill. Prefer this over delta-scan when the question is about one specific
  change; delta-scan scans the repository as a whole and manages findings.
  Infers the target from the request and the repository state, runs the matching scan,
  checks each finding against the change, and returns a unified result.
compatibility: Python 3.11+, git. macOS/Linux/Windows.
metadata:
  author: karesansui-u
  version: 0.2.0
---

# regression-check: デグレ（リグレッション）チェック

変更が既存の動作を壊していないかを、開発のどの段階でも同じ形で答える。
delta-lint でデグレを確かめるときの入口はこのスキル。対象を決め、合ったスキャンを流し、出た指摘を今回の変更と突き合わせてから、統一フォーマットで返す。

## Plugin Root

- この `SKILL.md` があるディレクトリから `../..` をプラグインルートとして解決する。
- コマンド例の `<DELTA_LINT_PLUGIN_ROOT>` は、解決した絶対パスへ置き換えてから実行する。未展開のままシェルへ渡してはいけない。
- CodexからLLM処理を実行する場合は、対応するCLIコマンドへ `--backend codex-cli` を追加する。

## 基本モデル

全段階で共通の処理軸：

```
入力
  1・2（仕様検討・設計相談）→ ユーザーが考えていること（仕様・設計のアイデア）
  3〜6（コードあり）        → 差分（未コミットの変更 / コミット / ブランチ間）

処理（全段階共通）
  → .delta-lint/knowledge/rules/design_review.md の観点でチェック
  → 過去バグ・インバリアント（knowledge/）との照合
  → 3〜6 はさらに差分ファイルの矛盾チェック（スキャン）を実行し、
    出た指摘が今回の変更で入ったものかを確かめる

出力
  1・2 → 考慮すべき点・影響範囲・テストが必要な箇所
  3〜6 → デグレの可能性有無・レポート
```

---

## Step 1: 対象を決める

依頼の言葉とリポジトリの状態から対象を決める。決められるなら聞かない。作業の流れの中で「デグレチェックして」と言われたとき、対象はたいてい直前まで触っていた変更で、選択肢を出して待たせる意味がない。

見るもの：

- 依頼文（「このPR」「feature と test-2023 の差分」「リリース後」「〜を追加しようと思う」など）
- `git status --short`（未コミットの変更の有無）と `git branch --show-current`
- 会話の直前までの作業

| # | 対象 | こういうとき | スキャンの指定 |
|---|------|--------------|----------------|
| 1 | 仕様検討 | 実装前。何を作るかの相談 | スキャンなし（Step 3 のみ） |
| 2 | 設計相談 | 実装前。作り方の相談 | スキャンなし（Step 3 のみ） |
| 3a | 未コミットの変更 | 作業ツリーに変更が残っている | `--files <変更ファイル…>` |
| 3b | 直前のコミット | コミット済みの1件を見たい | `--scope pr --base HEAD~1` |
| 4 | PR | PR・作業ブランチ全体 | `--scope pr`（必要なら `--base origin/<ベース>`） |
| 4b | 修正PR | 関連PRがマージ済みで、その続きの修正 | `--scope pr --depth deep` |
| 5 | ブランチ差分 | 2つのブランチを名指し | `--scope pr --base origin/<比較先> --profile strict` |
| 6 | リリース後確認 | 商用リリース後の差分 | `--scope pr --base origin/<商用側のリリースブランチ> --profile strict` |

指定を選ぶときの注意（どれも実際に踏んだ落とし穴）：

- **`--scope diff` は使わない。`--scope` も `--files` も付けずに流すのも同じ。** 名前に反して「直近3か月（コミットが少なければ最長1年）に変更されたファイル全部」が対象になり、今回の変更だけを見る指定ではない。小さな変更でも上限の10バッチまで走って数分かかり、無関係な指摘が並ぶ。
- **`--scope pr` はコミット済みの差分しか見ない。** 未コミットの変更が残っているときは 3a を使う。ブランチ全体も見たいなら 4 と 3a を両方流す。
- **5・6 は比較元のブランチをチェックアウトした状態で流す。** 現在のブランチが比較元でなければ、切り替えてよいかユーザーに確認する。
- **4b は、先に関連する変更を把握する。** `git log --merges -10` などで直近マージされた関連PRを確認し、その内容と合わせて評価する。
- **6 はコミット単位のチェリーピック漏れを見つけない。** 構造上の食い違いだけが対象なので、`git log` での突き合わせを併用するようユーザーに伝える。

### ベースブランチ

`--scope pr` は「ベースとの分岐点から HEAD まで」を対象にする。PR があればベースは自動で取れる。PR が無いときの自動判定は `origin/main` と `origin/master` だけなので、別のブランチから切る運用のリポジトリでは `--base` で渡す。

切った元は、会話、プロジェクトの決まり（CLAUDE.md など）、`git reflog show <ブランチ名> | tail -1` から分かることが多い。それでも分からなければユーザーに聞く。ベースを取り違えると無関係な差分まで対象になり、時間も結果もずれるので、ここは推測で進めない。

### 決められないとき

依頼が `/regression-check` だけで、状態からも絞れないときに限り、選択肢を出して聞く：

```
regression-check を開始します。チェックしたい対象を教えてください：

1. 仕様検討　　　　— 実装前の影響範囲・テスト範囲の確認
2. 設計相談　　　　— 設計イメージのデグレ・考慮漏れ確認
3. コード差分チェック — コミット前・後の変更のデグレチェック
4. PR　　　　　　— PR 全体のデグレチェック
5. ブランチ差分　　— 2ブランチ間のデグレチェック
6. リリース後確認　— 商用リリース後の差分チェック
```

ユーザーが自然言語で答えた場合も意図を解釈して対象を決める。
（例: 「今書いたコード」→ 3、「feature ブランチ vs test-2023」→ 5）

---

## Step 2: スキャンを流す（対象 3〜6）

```bash
cd <DELTA_LINT_PLUGIN_ROOT>/scripts && python3 cli.py scan --repo "<repo>" <Step 1 の指定> \
  --severity medium --no-open > "<作業用フォルダ>/regression.md" 2> "<作業用フォルダ>/regression.log"
```

3a の変更ファイルは次で取り、ソースコードのファイルだけを渡す（画像・ロックファイル・生成物は除く）：

```bash
git -C "<repo>" diff --name-only --diff-filter=ACMR HEAD      # 変更したファイル
git -C "<repo>" ls-files --others --exclude-standard          # 新しく作った未追跡ファイル
```

- **流す前に確認で止まらない。** 既定のバックエンドは `claude -p` で、サブスクリプションの中で動き API 課金はない。`regression.log` に「claude CLI が使えないので API に切り替える」旨の警告が出たときだけ、止めてユーザーに知らせる。
- **数分かかるので、バックグラウンドで流して Step 3 を先に進める。** 終わるまで待つだけにしない。
- **終了コード 1 は失敗ではない。** 高重要度の指摘があったという意味。`regression.log` に Python の Traceback か `Error:` で始まる行があるときだけ失敗として扱う。
- **結果は stdout（`regression.md`）、進捗は stderr（`regression.log`）。** バッチに分かれると、バッチごとの結果が stdout に続けて出る。「No structural contradictions detected.」のあとに指摘ありのブロックが続くことがあるので、最後まで読む。
- **`--severity medium` を付ける。** 既定は high だけの表示で、中の指摘が結果から落ち、ログを掘り直すことになる。
- **`--profile strict` は対象リポジトリの `.delta-lint/profiles/strict.yml` を読む。** 無いリポジトリでは警告が出て既定の設定で動いてしまうので、代わりに `--depth deep --semantic` を付ける。

---

## Step 3: 差分を knowledge の観点で読む（全対象）

スキャンが見るのは構造矛盾（モジュール間の前提の食い違い）だけ。設定の変更、クエリ数、メモリのようなデグレや、過去に踏んだバグの再発は、チームが `.delta-lint/knowledge/` に蓄えた観点で読まないと拾えない。3〜6 ではスキャンを待つ間にこれを進める。

入力：

- 1・2 は、ユーザーが考えている内容。まだ聞いていなければ「どんな機能・変更を検討していますか？」と確認する。
- 3a は `git diff HEAD`、3b〜6 は `git diff <ベース>...HEAD`。

`.delta-lint/knowledge/` があるとき：

- `rules/design_review.md` の観点を1つずつ当て、影響ありの項目を拾う。
- `rules/invariants.md` に反していないか確かめる。
- `bugs/` と `architecture/` は、変更が触る領域のファイルだけ読む。全部を毎回読むと量が多く、関係のない注意点が結果に混ざる。

無いとき：変更した関数・フック・データ形式の呼び出し元と利用箇所を検索し、既存の使い方と食い違っていないかを見る。

### ミドルウェア・インフラ・バージョンアップ調査の原則

バージョンアップ・ミドルウェア変更・インフラ変更（MySQL, PHP, Redis, WordPress, AWS, nginx 等）に関する調査を行う場合は、以下をすべて実行してから結果を返すこと。指示がなくても自律的に実行すること。

1. **Web調査（必須）**: 該当バージョン間の公式 breaking changes・非互換・既知バグをネットから取得する（公式ドキュメント・リリースノート・トラッカー・コミュニティ情報）
2. **コードベース照合**: 取得した変更点のそれぞれについて、コードベースに影響するパターンを grep/検索で当てる
3. **網羅的な観点で報告**: 「現在問題が起きているもの」だけでなく「将来リスクになりうるもの」も含める

---

## Step 4: 指摘を確かめて仕分ける（対象 3〜6）

スキャンは、対象ファイルにある矛盾を今回の変更と関係なく出す。デグレチェックの答えは「この変更で壊れたか」なので、出た指摘をそのまま件数に数えると、以前からある問題や誤検出で判断を誤らせる。1件ずつ次を確かめる。

1. **実在するか** — 指摘された2か所を Read で読み、食い違いが本当にあるか。
2. **今回の変更が原因か** — 変更した行が関わっているか。ベース側（`git show <ベース>:<ファイル>`）にも同じ食い違いがあれば、以前からある。
3. **実際に通るか** — 呼び出し元や発火する条件があるか。

| 確かめた結果 | 扱い | findings の状態 |
|--------------|------|-----------------|
| 実在し、今回の変更で入った | デグレの可能性として報告 | `confirmed` |
| 実在するが、以前からある | 「既存の問題」として別枠に出す。件数には数えない | `confirmed` |
| 実在しそうだが確証が持てない | 確証がない旨を添えて報告 | `suspicious` |
| 呼び出し元がない・意図どおりの作り | 報告しない | `wontfix` |
| 食い違い自体が無い | 報告しない | `false_positive` |

Step 3 で自分が見つけたものも、同じ基準で扱う。

確かめた指摘は findings の状態も更新する。スキャンは指摘を `found` で記録するので、そのまま残すと次回以降の事前チェックに誤検出が出続ける。更新するのは今回のスキャンで出た指摘（ファイルの組が一致するもの）だけで、以前からの `found` には触らない。

```bash
cd <DELTA_LINT_PLUGIN_ROOT>/scripts && python3 cli.py findings list --repo "<repo>" --status found --format json
cd <DELTA_LINT_PLUGIN_ROOT>/scripts && python3 cli.py findings update --repo "<repo>" --repo-name "<リポジトリのフォルダ名>" <finding_id> <状態>
```

---

## Step 5: 結果を返す

### 1・2（仕様検討・設計相談）

```
regression-check 結果 ／ 仕様検討
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
影響範囲:
- <影響するモジュール・機能の一覧>

テストが必要な箇所:
- <変更によってテストが必要になる箇所>

検討ポイント（design_review.md 観点）:
- <変数・関数 / フック / DB / ACF・ACP / JS・CSS / メモリ / クエリ数 で影響ありの項目>

考慮すべき過去バグ・ルール:
- <関連する invariants / bugs からの注意点>
```

### 3〜6（コードあり）

スキャン結果は以下のフォーマットに変換して返す。findings の生のリストは表示しない。

**デグレなしの場合：**
```
regression-check 結果 ／ <対象>
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
✅ デグレなし

確認範囲: <ベース>...<比較元>（Nファイル）／スキャン＋観点チェック
```

**デグレの可能性がある場合：**
```
regression-check 結果 ／ <対象>
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ デグレの可能性あり（N件）

- [高] <ファイルパス>:<行> → <何が壊れるか>（dl-xxxxxxxx）
- [中] <ファイルパス>:<行> → <何が壊れるか>

確認範囲: <ベース>...<比較元>（Nファイル）／スキャン＋観点チェック
```

- 件数は Step 4 で「今回の変更で入った」と確かめたものだけを数える。
- スキャン由来の指摘には finding ID（`dl-` で始まる）を付ける。Step 3 の観点チェックで見つけたものには ID が無い。
- 以前からある問題が見つかったときは、`確認範囲` の前に `既存の問題（今回の変更とは無関係）: M件` と1行ずつの内容を足す。
- 「デグレなし」は確認範囲の中での結論。3a と 4 の片方しか流していないなど、見ていない変更があればその旨を1行添える。
