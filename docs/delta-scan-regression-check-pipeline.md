# delta-lint `/delta-scan` and `/regression-check` pipeline export

作成日: 2026-05-23

この文書は、Claude Code skill としての `delta-lint` のうち、`/delta-scan` と `/regression-check` が「何を、どの順番で、どのプロンプトで、どの CLI に渡しているか」を移植しやすい形で整理したものです。

## 1. Source of truth

調査対象はこのリポジトリ内の delta-lint plugin 実装です。

| 種別 | パス | 役割 |
|---|---|---|
| `/delta-scan` skill | `plugins/delta-lint/skills/delta-scan/SKILL.md` | Claude Code 側のルーティング、運用ルール、自動調査指示 |
| `/delta-scan` workflow | `plugins/delta-lint/skills/delta-scan/references/workflow-scan.md` | 通常スキャンの手順、フォールバック、記録、自動調査 |
| `/delta-scan --lens stress` workflow | `plugins/delta-lint/skills/delta-scan/references/workflow-stress.md` | ストレステストの非同期実行と進捗報告 |
| `/regression-check` skill | `plugins/delta-lint/skills/regression-check/SKILL.md` | 対象選択、用途別 scan ルーティング、出力フォーマット |
| CLI entrypoint | `plugins/delta-lint/scripts/cli.py` | argparse、config/profile 読み込み、scan/init/view/findings/fix への分岐 |
| scan orchestration | `plugins/delta-lint/scripts/cmd_scan.py` | scope 別ファイル選択、batch 実行、scanner 呼び出し、保存、dashboard |
| core pipeline | `plugins/delta-lint/scripts/scanner.py` | context -> detect -> verify -> filter |
| retrieval | `plugins/delta-lint/scripts/retrieval.py` | 対象ファイル、依存、hook/event、document context 構築 |
| detection | `plugins/delta-lint/scripts/detector.py` | detection prompt 構築、LLM 呼び出し、JSON parse |
| verification | `plugins/delta-lint/scripts/verifier.py` | verification prompt 構築、2段階目の LLM 検証 |
| LLM backend | `plugins/delta-lint/scripts/llm.py` | `claude -p` / Anthropic API / Codex CLI 抽象化 |
| persistence | `plugins/delta-lint/scripts/findings.py` | JSONL findings、scan history、dashboard、status |

注意: skill 文書内のサンプルコマンドは主に `~/.claude/skills/delta-lint/scripts` を参照していますが、この環境ではそのインストール先は見つからず、リポジトリ内 `plugins/delta-lint/scripts` を実装実体として確認しました。

## 2. Executive summary

`/delta-scan` は単なる linter ではありません。変更されたコードと周辺モジュールを LLM に渡し、「別モジュール同士が同じ前提を共有しているのに振る舞いが食い違っている場所」を検出します。

大きく分けると以下の二層です。

1. Claude Code skill layer
   - ユーザー入力を読み、通常 scan / PR scan / branch diff / release diff / stress / suppress / findings / dl-ID 調査へルーティングする。
   - 言語、ペルソナ、期間、PR mode、fallback を決める。
   - CLI が返した findings を読み、必要なら人間の代わりにコード精読して status を更新する。

2. Python CLI layer
   - `python cli.py scan ...` が実体。
   - 対象ファイルを選ぶ。
   - 依存関係、sibling_map、framework hook、ドキュメントを context に詰める。
   - LLM detection prompt で候補を広く出す。
   - LLM verification prompt で候補を厳しく確認する。
   - severity / suppress / policy でフィルタする。
   - `.delta-lint/findings/*.jsonl` と `.delta-lint/scan_history.jsonl` に保存し、dashboard を再生成する。

`/regression-check` は独立した検出エンジンではなく、対象を聞いて `/delta-scan` の適切な scan mode にルーティングする統一入口です。仕様検討や設計相談では `.delta-lint/knowledge/` を読む agent workflow、コード差分や PR では `cli.py scan` を呼ぶ workflow になります。

## 3. High-level architecture

```mermaid
flowchart TD
  U["User command"] --> S["Claude Code skill"]
  S --> R["Routing: scan / PR / branch diff / release / stress / finding investigation"]
  R --> C["python cli.py scan"]
  C --> F["File selection by scope"]
  F --> CTX["Build ModuleContext"]
  CTX --> D["Phase 1: detect prompt"]
  D --> V["Phase 2: verify prompt"]
  V --> FIL["Severity / suppress / policy filters"]
  FIL --> P["Persist findings JSONL + scan history"]
  P --> DASH["Dashboard generation"]
  P --> A["Skill-layer auto investigation/status update"]
```

重要な移植ポイント:

- `scanner.py` は core pipeline だけを行う。JSONL 保存、dashboard、batch、fallback、自動調査は外側の責務。
- skill の Step 7「found が 0 になるまで調査して status update」は Python CLI 内に完全実装されているわけではない。移植先でも agent/orchestrator 側に同等の loop が必要。
- exit code `1` は「high severity finding あり」を意味し、Python エラーではない。stderr に traceback や `Error:` がある場合だけ実行エラーとして扱う。

## 4. `/delta-scan` skill layer

### 4.1 Trigger and routing

`delta-scan/SKILL.md` は以下の自然言語を拾います。

| 入力例 | ルート |
|---|---|
| `delta-scan`, `/delta-scan`, `構造矛盾チェック`, `デグレチェック` | 通常 Scan |
| `PRレビュー`, `PR scan`, `review PR`, `プルリクチェック` | PR Scan |
| `AとBの差分`, `ブランチ比較` | Branch Diff Scan |
| `リリース後確認`, `チェリーピック確認`, `リリースミスチェック` | Release Diff Scan |
| `ストレステスト`, `地雷マップ作って`, `--lens stress` | Stress Test |
| `dl-xxxxxxxx` | finding investigation |
| `suppress ...` | suppress workflow |
| `findings` | findings workflow |

Routing default は Scan です。

### 4.2 Skill-level scan flow

`workflow-scan.md` の手順を移植用に展開するとこうなります。

1. Auto-init 判定
   - `{repo}/.delta-lint/stress-test/structure.json` がなければ init workflow を先に実行。
   - init は構造解析、sibling_map、CLAUDE.md guard、dashboard のセットアップであり、矛盾検出 scan はしない。

2. Persona 判定
   - `--for pm` / `PM向け` / `わかりやすく` -> `pm`
   - `--for qa` / `QA向け` / `テストケース` -> `qa`
   - `--for engineer` / 技術的な指示 -> `engineer`
   - 明示がなければ `.delta-lint/config.json` の `persona`、なければ `engineer`

3. Language 判定
   - 日本語入力なら `--lang ja`
   - 英語入力なら `--lang en`
   - `.delta-lint/config.json` に `"lang": "ja"` があれば `ja`

4. Time window 判定
   - Skill 文書上の指定なしは `3months`
   - 実 CLI は `--since` 未指定時に `_adaptive_since()` を使い、直近3ヶ月の commit 数に応じて `3months` / `6months` / `9months` / `1year` を選ぶ
   - `1週間` -> `1week`
   - `2週間` -> `2weeks`
   - `1ヶ月` -> `1month`
   - `半年` -> `6months`
   - `1年` -> `1year`
   - `2年` -> `2years`
   - `N日` -> `Ndays`

5. PR mode 判定
   - PR 系キーワード、または `GITHUB_BASE_REF` があれば `--scope pr`
   - main/master 以外の branch で scope 未指定の scan を求められた場合、Skill は PR mode を提案する
   - ベースが曖昧なら `--base origin/<branch>` を付ける

6. CLI 実行
   - 通常:
     ```bash
     python cli.py scan --repo "<repo_path>" --lang <lang> --verbose
     ```
   - 期間指定:
     ```bash
     python cli.py scan --repo "<repo_path>" --lang <lang> --since 1year --verbose
     ```
   - PR:
     ```bash
     python cli.py scan --repo "<repo_path>" --lang <lang> --scope pr --verbose
     ```

7. exit code 解釈
   - `0`: high severity finding なし
   - `1` かつ traceback なし: high severity finding あり。正常系として結果処理へ進む。
   - traceback / `Error:` あり: 実行エラー

8. 自己診断 fallback
   - `0件` のとき `.delta-lint/last_scan_diag.json` を読む。
   - `medium_filtered > 0` なら `--severity medium` で再 scan。
   - `truncated: true` なら `--scope smart --severity medium`。
   - それでも 0 なら `--since 1year --severity medium`。

9. 結果説明
   - pattern、矛盾している二箇所、なぜ問題か、true/false positive の見立てを提示。

10. Auto-triage
   - 既存 Issue/PR 検索。
   - caller 有無確認。
   - 他ブランチで修正済みか確認。
   - 到達可能性確認。
   - by design / test expectation / internal evidence を確認。

11. Findings 記録
   - Skill 仕様では LIVE + DORMANT のみ `findings add` し、DEAD / FIXED / KNOWN は記録しない。
   - 現 Python CLI は verifier outcome を `confirmed` / `suspicious` / `unverified` / `false_positive` / `rejected` の event として JSONL 保存する。
   - `found` のまま保存するのは、明示 triage がまだ走っていない手動追加や旧データに限る。

12. 自動調査と status update
   - 全 finding の `file_a` / `file_b` を読み、矛盾実在、caller、到達可能性、意図、内部証拠を確認。
   - `findings triage --statuses found,unverified,suspicious` を明示的に実行する。
   - `found` / `unverified` が 0 になるまで `findings update` または `findings triage`。
   - 最後に dashboard 再生成。

### 4.3 Status mapping

| Skill triage label | findings status | 意味 |
|---|---|---|
| CONFIRMED | `confirmed` | OSS に Issue/PR を出せる確定バグ |
| UNVERIFIED | `unverified` | verifier 未実行 / backend 不在 / parse 不能 |
| SUSPICIOUS | `suspicious` | 高確率だが内部証拠や影響が弱い |
| DORMANT | `suspicious` | 条件付きで到達可能 |
| DEAD | `wontfix` | caller ゼロ / dead code |
| FIXED | `wontfix` | 他ブランチ等で修正済み |
| KNOWN | `duplicate` | 既存 Issue/PR あり |
| BY_DESIGN | `wontfix` | テストやコメントで意図が確認できる |
| LLM false detection | `false_positive` | コード精読で矛盾なし |

## 5. `/delta-scan` Python CLI layer

### 5.1 CLI entry

`cli.py` は以下の順で実行します。

1. argparse で `scan` subcommand と flags を定義。
2. `--repo` と `--profile` を事前走査。
3. `.delta-lint/config.json` と `~/.delta-lint/config.json` を読み、parser defaults に適用。
4. `--profile` があれば repo profile または built-in profile を読み、parser defaults に適用。
5. parse 後、`_normalize_scan_axes()` で 3軸に正規化。
6. `--watch` なら `cmd_watch()`。
7. `--lens stress` なら `cmd_scan_full()`。
8. それ以外は `cmd_scan()`。

3軸モデル:

| 軸 | 値 | 意味 |
|---|---|---|
| scope | `diff` | 直近変更ファイル。デフォルト。 |
| scope | `pr` | merge-base(base, HEAD) から HEAD までの PR 差分。自動で depth deep。 |
| scope | `smart` | git history の高リスクファイル優先。 |
| scope | `wide` | 全ソースファイル。 |
| depth | `default` | 直接依存 1-hop。 |
| depth | `deep` | 最大 3-hop。PR は自動 deep。 |
| lens | `default` | 構造矛盾 + debt patterns。 |
| lens | `security` | security lens prompt 追記。 |
| lens | `stress` | stress_test engine。通常 scanner は使わない。 |

### 5.2 Scope-specific file selection

| scope | 実装 | 対象 |
|---|---|---|
| `diff` | `get_recent_changed_files(repo, since)` | git log `--since=<period>` の変更ファイル + staged/unstaged |
| `pr` | `get_pr_changed_files(repo, base)` | `git merge-base base HEAD` から HEAD までの changed files |
| `smart` | `get_priority_batches(repo)` | git history priority。高 churn / fan-out / hotspot を batch 化 |
| `wide` | `collect_all_source_files(repo)` | 全ソースファイルを batch 化 |
| `files` | `--files` | 明示ファイル。ただし skill では外部から手動指定禁止。batch child process 用に CLI 内部では使う。 |

`filter_source_files()` は language-agnostic な exclude-list 方式です。画像、docs、vendor、node_modules、build、test files などを除外します。

diff mode の `since` は、CLI flag で明示されなければ adaptive です。直近3ヶ月の commit 数が 30件以上なら `3months`、10件以上なら `6months`、3件以上なら `9months`、それ未満なら `1year` になります。

smart mode は 24ヶ月の git history を見て、churn、recency、`structure.json` の hotspot、fan-out をスコア化し、上位100ファイルまでを batch 化します。

### 5.3 Batching

`pr` / `smart` / `wide` / 大きすぎる `diff` は `_pack_batches()` で batch 分割します。

- default parallel workers: `3`
- 各 batch は子プロセスとして `python cli.py scan --files ... --no-open` を実行。
- 子プロセスは `--files` を使うが、これは内部 batch 用。
- 親プロセスが dashboard open と最終 exit code を管理する。
- `smart` / `wide` / `pr` の batch child は scan_history を skip し、親がまとめて記録する。
- large `diff` の batch child は `_scope="files"` になるため、現実装では child と parent の両方が scan_history を書く可能性がある。
- large `diff` は最大10 batch に cap され、残りファイルは skip される。`_pack_batches()` は 200 bytes 未満の小さいファイルも skip する。
- batch timeout は原則 600 秒。

### 5.4 Core scanner pipeline

`scanner.scan()` の実行順は以下です。

```mermaid
flowchart TD
  A["source_files"] --> B["build_context"]
  B --> C{"semantic?"}
  C -- yes --> C2["expand_context_semantic"]
  C -- no --> D["context hash cache lookup"]
  C2 --> D
  D --> E{"cache hit?"}
  E -- no --> F["detector.detect"]
  E -- yes --> G["cached findings"]
  F --> H{"no_verify?"}
  G --> H
  H -- no --> I["verifier.verify_findings"]
  H -- yes --> J["raw findings"]
  I --> K["save cache"]
  J --> K
  K --> L["filter_findings: severity + suppress"]
  L --> M["apply_policy"]
  M --> N["category severity boost"]
  N --> O["ScanResult"]
```

### 5.5 Context construction

`build_context()` が LLM に渡す `ModuleContext` を作ります。

1. target files
   - scan 対象ファイルを読み込む。
   - `MAX_CONTEXT_CHARS` と `MAX_FILE_CHARS` を超える場合は warning / smart truncate。

2. sibling_map dependencies
   - `.delta-lint/sibling_map.yml` にある既知 sibling を先に追加。
   - confidence `0.90`。

3. import dependencies
   - JS/TS/Python/Go/Rust/PHP/Ruby/Java/Kotlin/C#/C/C++/Swift などを regex で import 抽出。
   - Tier 1 same-dir explicit import: confidence `0.95`
   - Tier 2 relative cross-dir import: confidence `0.85`
   - Tier 3 project-scope name match: confidence `0.50`
   - default は 1-hop。`deep` / `pr` は最大 3-hop、hop ごとに confidence decay `0.85`。

4. architecture-aware hook dependencies
   - WordPress action/filter、Django signal、Rails callback など import に出ない関係を検出。
   - `.delta-lint/hook_graph.json` に best-effort 保存。
   - confidence `0.80`。

5. document contract surfaces
   - `--docs` 指定時、README / ADR / docs などを仕様契約として context に含める。
   - `--docs` を引数なしで渡すと、README、ARCHITECTURE、`docs/**/*.md` などを auto-discover する。
   - profile/policy の `docs: true` または `docs: [...]` からも document surfaces を有効化できる。
   - prompt 上では `(DOCUMENT — treat as specification contract)` としてマークされる。

6. critical path warning
   - `.delta-lint/critical_paths.yml` に一致する場合、context warning に追加。

`ModuleContext.to_prompt_string()` は以下の形式で LLM user prompt に入ります。

```text
=== path/to/target.ts (CHANGED) ===
<content>

=== path/to/dep.ts (DEPENDENCY, confidence=85%, relative import) ===
<content>

=== README.md (DOCUMENT — treat as specification contract) ===
<content>
```

### 5.6 Detection prompt

Default prompt source:

```text
plugins/delta-lint/scripts/prompts/detect.md
```

System prompt の解決順:

1. `policy.detect_prompt` があれば、それを full override として使う。値は inline text または repo-relative file path。
2. `policy.detect_prompt` がない場合、`{repo}/.delta-lint/detect.md` があれば、それを full override として使う。
3. なければ built-in `prompts/detect.md`。
4. repo override / built-in prompt の場合は `{lang_instruction}` を `ja` / `en` 用 instruction に置換する。
5. repo override / built-in prompt の場合のみ、`--lens security` の security instructions を末尾に追記する。
6. profile / policy の `prompt_append` があれば `Team-Specific Instructions` として追記する。

注意: `policy.detect_prompt` は `detector.load_system_prompt()` を経由しないため、`{lang_instruction}` 置換と security lens 追記は自動では適用されません。必要なら override prompt 自体に含める必要があります。

User prompt は `detector.build_user_prompt()` が構築します。

含まれるもの:

- repository name
- changed / dependency / document files
- git diff text
- architectural context from policy
- known constraints from `.delta-lint/constraints.yml` and `structure.json`
- project-specific rules from policy

Detection prompt の主要仕様:

| 項目 | 内容 |
|---|---|
| 役割 | structural contradiction detector |
| 基本方針 | scope-blind constraint check。開発者の変更範囲外にある sibling を探す。 |
| 検出パターン | ① Asymmetric Defaults, ② Semantic Mismatch, ③ External Spec Divergence, ④ Guard Non-Propagation, ⑤ Paired-Setting Override, ⑥ Lifecycle Ordering |
| debt patterns | ⑦ Dead Code, ⑧ Duplication Drift, ⑨ Interface Mismatch, ⑩ Missing Abstraction |
| recall 方針 | 30% confidence でも出す。false positive は verifier が落とす。 |
| 禁止 | style、TODO、performance、missing null check 単体、test-vs-source、同一関数内分岐など |
| output | JSON array |
| 0件時 | escalation protocol を実行してから `[]` |

Detection output schema:

```json
{
  "pattern": "①",
  "category": "contradiction",
  "severity": "high",
  "mechanism": "one_sided_evolution",
  "location": {
    "file_a": "path/to/file.ts",
    "detail_a": "function foo(), line ~42: `value ?? 'default'`",
    "file_b": "path/to/other.ts",
    "detail_b": "function bar(), line ~87: `if (value === undefined)`"
  },
  "contradiction": "foo() treats missing value as 'default'...",
  "impact": "When value is not provided...",
  "internal_evidence": "utils.ts:142 handles the same case correctly..."
}
```

Language instruction for `--lang ja`:

- `contradiction`, `impact`, `internal_evidence` は日本語。
- `pattern`, `severity`, `location` は英語/コード表記のまま。

### 5.7 Verification prompt

Default prompt source:

```text
plugins/delta-lint/scripts/prompts/verify.md
```

Verification は detection 後の候補を一括で LLM に渡します。

User prompt format:

````
## Findings to Verify

```json
<detected findings>
```

## Source Code

<ModuleContext.to_prompt_string()>
````

Verification criteria:

1. Both locations exist.
2. Cross-module conflict exists.
3. Production-reachable.
4. Not intentional.
5. Description and impact are accurate.

Verifier output schema:

```json
[
  {
    "index": 0,
    "verdict": "confirmed",
    "confidence": 0.95,
    "certainty": "definite",
    "reason": "Brief explanation",
    "reproducibility": "Specific trigger condition"
  }
]
```

Acceptance rule:

- `verdict == confirmed` and `confidence >= 0.7` -> pass
- otherwise reject
- verifier が index を返さない finding は `missing_verdict` として reject
- verifier backend が使えない / `--no-verify` の候補は pass ではなく `unverified`
- `certainty` は final taxonomy に変換される:
  - detection severity high + verifier definite + confidence >= 0.85 -> `definite`
  - verifier definite/probable + confidence >= 0.6 -> `probable`
  - else -> `uncertain`

### 5.8 Filtering and persistence

Filter order:

1. suppress matching
   - match すれば hidden。
   - code hash が変わっていれば expired suppress として再表示。
2. severity filter
   - default は `high`。
3. policy filter
   - `accepted` で除外。
   - `severity_overrides` で調整。
4. category severity boost
   - `.delta-lint/config.json` の categories があれば severity を補正。

Persistence:

| ファイル | 内容 |
|---|---|
| `.delta-lint/findings/<repo>.jsonl` | finding event log。same id は latest line wins。 |
| `.delta-lint/scan-logs/delta_lint_*.json` | その scan の full log。filtered/suppressed/rejected も含む。 |
| `.delta-lint/scan_history.jsonl` | scan history。coverage matrix / Chao1 推定に使用。 |
| `.delta-lint/cache/<hash>.json` | context hash による detection result cache。 |
| `.delta-lint/last_scan_diag.json` | 0件時の fallback 判断材料。 |
| `.delta-lint/findings/dashboard.html` | dashboard。 |

Verifier outcome persistence:

- confirmed + definite/high confidence -> `confirmed`
- confirmed but probable/uncertain -> `suspicious`
- explicit verifier reject -> `false_positive`
- missing verifier verdict -> `rejected`
- skipped/no backend/no verify -> `unverified`

`rejected` / `false_positive` は scan-log だけでなく `.delta-lint/findings/*.jsonl` に event として残す。

Finding ID:

- `dl-` prefix。
- `file_b` と `pattern` がある場合、`repo + sorted(file_a,file_b) + pattern` から SHA256 8桁。
- LLM の文言揺れで ID が変わりにくい。

### 5.9 Exit codes

| exit code | 意味 |
|---|---|
| `0` | high severity shown findings なし |
| `1` | 通常は high severity shown findings あり。`policy.debt_budget` 超過でも `1` になる |
| other | 実行エラーの可能性 |

移植時は、exit code `1` を基本的に「検出あり / quality gate failed」として正常処理すること。traceback や `Error:` がある場合だけ実行エラーとして扱います。

## 6. `/delta-scan --lens stress`

Stress test は通常の `scanner.scan()` ではなく、`stress_test.py` を使う別 pipeline です。

Skill workflow:

1. ユーザーへ即時に「バックグラウンドで 10-30 分実行」と返す。
2. `stress_test.py --repo ... --parallel 10 --verbose --visualize --max-wall-time 2400 --lang ja` を background で起動。
3. 5分ごとに `.delta-lint/stress-test/results.json` を poll。
4. DONE / TIMEOUT で summary を出す。
5. `ingest_stress_test_debt(repo)` で high-risk files を debt findings 化。

CLI lens workflow:

- `python cli.py scan --lens stress` は `cmd_scan_full()` に分岐し、同じ `run_stress_test()` を同期実行する。
- `cmd_scan_full()` は scan parser の `--parallel` default `3` を継承する。Skill workflow の background 実行例は `--parallel 10`。
- `cli.py scan --lens stress` には `--max-wall-time` flag が定義されていないため、CLI 経由では `cmd_scan_full()` 内の default `2400` 秒を使う。

Python pipeline:

```mermaid
flowchart TD
  A["List source files"] --> B["Structural analysis prompt"]
  B --> C["structure.json: modules / hotspots / dev_patterns"]
  C --> D["Existing bug scan on hotspot clusters"]
  D --> E["Virtual modification generation prompt"]
  E --> F["Scan each virtual modification"]
  F --> G["results.json + coverage"]
  G --> H["Treemap / debt findings"]
```

Stress prompt inventory:

| Prompt | パス | 用途 |
|---|---|---|
| structure analysis | `scripts/prompts/structure_analysis.md` | モジュール役割、key exports、依存、implicit constraints、hotspots、dev_patterns を JSON で出す |
| existing bug detection | `scripts/prompts/detect_existing.md` | hotspot cluster から現在存在する矛盾を検出。`user_impact` と `reproduction` を要求 |
| virtual modification generation | `scripts/prompts/generate_modifications.md` | 構造解析と git history から現実的な仮想改修を N 件生成 |
| focused modifications | `scripts/prompts/generate_focused_modifications.md` | 既存 findings などを踏まえた焦点付き仮想改修 |
| virtual modification inline context | inline in `stress_test.py::_scan_one()` | `[virtual-modification]` という synthetic target file を context の先頭に挿入し、「この改修が入った前提で矛盾を探す」と指示する |

## 7. `/regression-check`

`/regression-check` は統一入口です。検出エンジンそのものはほぼ `/delta-scan` に委譲します。

### 7.1 Startup flow

起動時に対象を確認します。

| 選択 | 対象 | 主な処理 |
|---|---|---|
| 1 | 仕様検討 | `.delta-lint/knowledge/` と design_review 観点で影響範囲・テスト範囲確認 |
| 2 | 設計相談 | 同上。設計アイデアのデグレ・考慮漏れ確認 |
| 3 | コード差分チェック | knowledge/design-review 照合 + `python cli.py scan --repo <repo> --scope diff` |
| 4 | PR | knowledge/design-review 照合 + `python cli.py scan --repo <repo> --scope pr` |
| 4b | 修正PR | 直近 merge commit を見てから knowledge/design-review 照合 + `--scope pr --depth deep` |
| 5 | ブランチ差分 | knowledge/design-review 照合 + `python cli.py scan --repo <repo> --scope pr --base origin/<base_branch> --profile strict` |
| 6 | リリース後確認 | knowledge/design-review 照合 + `python cli.py scan --repo <repo> --scope pr --base origin/<main-release-branch> --profile strict` |

自然言語も解釈します。

- `今書いたコード` -> 3
- `feature ブランチ vs test-2023` -> 5
- `リリース前デグレ` -> 6

### 7.2 Spec/design mode

仕様検討・設計相談では CLI scan ではなく、Claude Code agent が以下を読む前提です。

- `.delta-lint/knowledge/rules/design_review.md`
- `.delta-lint/knowledge/bugs/`
- `.delta-lint/knowledge/invariants.md`
- その他 `.delta-lint/knowledge/` 配下

Agent workflow:

1. ユーザーに検討中の機能・変更内容を確認する。
2. `.delta-lint/knowledge/` 配下の全ファイルを読む。少なくとも `rules/design_review.md`、`bugs/`、`invariants.md` を含める。
3. design_review.md の7観点で、変更が触る変数・関数、hook、DB、ACF/ACP、JS/CSS、memory、query count 等を洗い出す。
4. 過去バグと invariants に同種の条件、同じ領域、同じデータ契約がないか照合する。
5. 影響範囲、テストが必要な箇所、検討ポイント、考慮すべき過去バグ・ルールに分けて返す。

コードありの mode 3-6 でも、Skill の基本モデルでは上記 knowledge/design-review 照合を行い、そのうえで差分ファイルの構造矛盾 scan を追加実行します。つまり「CLI scan だけ」では完全再現ではありません。

Deep scan caveat:

- Skill の基本説明では 3-10 は deep scan と書かれている。
- ただし concrete command は、commit/diff mode では `--depth deep` を付けていない。
- CLI 実装上は `--scope pr` が自動で depth `deep` になるため、PR / branch diff / release diff は deep。`--scope diff` は明示しない限り 1-hop の default depth。

出力は以下の統一フォーマットです。

```text
regression-check 結果 ／ 仕様検討
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
影響範囲:
- <影響するモジュール・機能>

テストが必要な箇所:
- <テストが必要になる箇所>

検討ポイント:
- <design_review.md 観点で影響ありの項目>

考慮すべき過去バグ・ルール:
- <関連 invariants / bugs>
```

### 7.3 Middleware / infra / version upgrade rule

`/regression-check` skill には、MySQL/PHP/Redis/WordPress/AWS/nginx などの version upgrade / middleware / infra change 調査時の特別ルールがあります。

必須:

1. Web 調査
   - 公式 breaking changes、非互換、既知バグ、release notes、tracker、community 情報を取得。
2. コードベース照合
   - 取得した変更点ごとに grep / 検索で影響箇所を当てる。
3. 網羅報告
   - 現在起きている問題だけでなく、将来リスクも含める。

この部分は Python CLI ではなく agent workflow の責務です。

### 7.4 Code/PR mode output

scan 結果をそのまま raw findings として出さず、統一フォーマットに変換します。

デグレなし:

```text
regression-check 結果 ／ <対象>
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
デグレなし
```

デグレ可能性あり:

```text
regression-check 結果 ／ <対象>
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
デグレの可能性あり（N件）

- [高] <file>:<line> -> <矛盾の内容>
- [中] <file>:<line> -> <矛盾の内容>

詳細を確認するには finding ID（dl-xxxxxxxx）を共有してください。
```

## 8. Prompt inventory for migration

| Prompt | Full source | Called by | Input variables | Expected output |
|---|---|---|---|---|
| default detect | `plugins/delta-lint/scripts/prompts/detect.md` | `detector.detect()` | `{lang_instruction}` plus user prompt context | JSON array of findings |
| verify | `plugins/delta-lint/scripts/prompts/verify.md` | `verifier.verify_findings()` | findings JSON + source context | JSON array of verdicts |
| structure analysis | `plugins/delta-lint/scripts/prompts/structure_analysis.md` | `stress_test.analyze_structure()` / init | source previews + optional git history | JSON object with modules/hotspots/dev_patterns |
| detect existing | `plugins/delta-lint/scripts/prompts/detect_existing.md` | stress hotspot scan | `{lang_instruction}` plus cluster context | JSON array with `bug_class`, `user_impact`, `reproduction` |
| generate modifications | `plugins/delta-lint/scripts/prompts/generate_modifications.md` | stress virtual modification generation | `{n}`, `{structure}`, `{git_log}` | JSON array of virtual modifications |
| generate focused modifications | `plugins/delta-lint/scripts/prompts/generate_focused_modifications.md` | adaptive stress scan after initial batches | `{n}`, `{structure}`, `{hotspots}`, `{already_tested}` | JSON array of virtual modifications |
| virtual modification inline context | inline in `plugins/delta-lint/scripts/stress_test.py::_scan_one()` | stress scan for each virtual modification | target file/function/change/category | Synthetic `[virtual-modification]` target file prepended to context |
| semantic assumption prompt | inline in `plugins/delta-lint/scripts/semantic.py` | `expand_context_semantic()` | `{diff}` | JSON array of assumptions and grep patterns |
| PM persona | inline in `plugins/delta-lint/scripts/persona_translator.py` | `persona_translator.translate()` | findings text | Markdown explanation for PM |
| QA persona | inline in `plugins/delta-lint/scripts/persona_translator.py` | `persona_translator.translate()` | findings text | Markdown test scenarios |

完全再現するなら、上記 prompt files と inline prompts をそのまま移植してください。特に `detect.md` と `verify.md` は挙動の核です。

Prompt snapshot checksums:

| Source | Lines | SHA-256 |
|---|---:|---|
| `plugins/delta-lint/scripts/prompts/detect.md` | 260 | `5579b47d079ccf60a0b8c97b4857ddef3d9dd54336602c6f6af9cccf870825fb` |
| `plugins/delta-lint/scripts/prompts/verify.md` | 69 | `2b1fd2b25e4c39ca303110570c563569b5f49dd85f0337a17b55e4422de3bcee` |
| `plugins/delta-lint/scripts/prompts/structure_analysis.md` | 67 | `05e13b1c2fa7a8ee19c1eca1e55230c41c190377f9bb96d937636b8e560fc451` |
| `plugins/delta-lint/scripts/prompts/detect_existing.md` | 263 | `172b332659c62af33922985fbd96557030cc4ef371ccc5442ccc00c59b41abd0` |
| `plugins/delta-lint/scripts/prompts/generate_modifications.md` | 46 | `0da04edc811c30e108d01c362c0abdd52041cd0f706e674e457deaded2dbd2ef` |
| `plugins/delta-lint/scripts/prompts/generate_focused_modifications.md` | 42 | `d4d28599c520b39a27f19283d36f53074bca299e5d19737ca25cf3aa1d0d6446` |
| `plugins/delta-lint/scripts/semantic.py` | 308 | `c9c6b53fe76882af3e09cf091bf3a88bf8f32dda113cfbb38cd6f006c0abdd37` |
| `plugins/delta-lint/scripts/persona_translator.py` | 216 | `d5f54bfa76083f628a656821ab443a86dbeb3e0bcaf19d3b87df5de87bff374c` |

## 9. Configuration and profiles

Config priority:

```text
CLI flags > profile > repo .delta-lint/config.json > global ~/.delta-lint/config.json > argparse defaults
```

Built-in profiles:

| Profile | config | policy |
|---|---|---|
| `deep` | `severity: low`, `semantic: true` | thorough / low-confidence も出す |
| `light` | `severity: high`, `semantic: false` | ⑦⑧⑨⑩ を disabled |
| `security` | `severity: low` | ⑦⑩ disabled、security-relevant contradictions を重点 |

Policy keys:

- `prompt_append`
- `detect_prompt`
- `disabled_patterns`
- `severity_overrides`
- `exclude_paths`
- `architecture`
- `project_rules`
- `accepted`
- `scoring_weights`
- `dashboard_template`
- `debt_budget`
- `docs`

## 10. Implementation details that matter for exact migration

### 10.1 LLM backend

`llm.py` の backend:

| backend | 実行 |
|---|---|
| `cli` | `claude -p` |
| `api` | Anthropic SDK。なければ HTTP fallback |
| `codex-cli` | isolated `codex exec --ignore-user-config --ignore-rules --ephemeral --sandbox read-only ...` (medium reasoning effort, 120s upper bound, no timeout retry) |
| `auto` | Claude CLI -> Anthropic SDK -> HTTP |

Default local scan は `backend=cli`。`detector.detect()` は retry `2`、timeout `600` 秒。temperature は `0.0`。

### 10.2 Caching

Cache key は target / dependency / document files の path と content hash から作る 16桁 SHA256 prefix です。

同じ context なら detection LLM call を skip し、cache findings を使います。Verification 後の findings が cache に保存される点に注意。

### 10.3 Semantic expansion

`--semantic` のとき:

1. diff から implicit assumptions を LLM 抽出。
2. 各 assumption の grep pattern で `git grep -l -E`。
3. source files に絞り、最大 8 files を context に追加。

### 10.4 Dashboard and health

scan 後に以下を best-effort で実行します。

- findings dashboard 再生成
- sibling_map auto-learning
- scan_history append
- delta repo health computation
- debt_budget gate
- baseline comparison

## 11. Reimplementation checklist

別サービスに同じ挙動で移植するなら、最低限この順に実装します。

1. Command router
   - `/delta-scan` と `/regression-check` の自然言語 trigger と routing。

2. Repo initialization
   - `.delta-lint/stress-test/structure.json`
   - `.delta-lint/constraints.yml`
   - `.delta-lint/sibling_map.yml`
   - guard injection 相当

3. File selection
   - diff / pr / smart / wide。
   - test/vendor/docs/assets exclude。
   - batch parent/child model。

4. Context builder
   - target files。
   - sibling_map。
   - import dependency tiering。
   - hook/event dependency。
   - optional document surfaces。

5. Detection LLM
   - `detect.md` system prompt。
   - `build_user_prompt()` 相当。
   - JSON parse fallback。

6. Verification LLM
   - `verify.md` system prompt。
   - confidence threshold `0.7`。
   - certainty taxonomy。

7. Filters
   - severity。
   - suppress / expired suppress。
   - accepted policy。
   - severity override / category boost。

8. Persistence
   - append-only JSONL findings。
   - deterministic `dl-` IDs。
   - scan logs。
   - scan history。
   - cache。

9. Agent-side auto investigation
   - code read。
   - caller / reachability / by-design / tests / internal evidence。
   - `found` が 0 になるまで status update。

10. `/regression-check`
   - 仕様/設計 mode の knowledge 読み込み。
   - code/PR/branch/release mode の scan routing。
   - 統一フォーマット変換。

## 12. Zero-base finding management model

エンジニア以外にも伝わるように、画面やスプレッドシートで見る主役は `Issue` / 問題にします。ただし、delta-lint の検出性能・再現性・蓄積価値を落とさないため、裏側では検出1回ごとの証拠と実行条件を分けて保存します。

最終方針:

```text
Issue = 人が見る結論
DetectionEvent = 検出1回ごとの証拠
Run = どんな条件で実行したか
StressScenario = stress-check の仮想変更条件
RawMetadata = detector 固有情報の保全
```

### 12.1 Entity split

| Entity | 日本語名 | 役割 | なぜ必要か |
|---|---|---|---|
| `Issue` | 問題 | 人間が管理・判断する本体 | 確定バグか、脆弱性か、対応状態は何かを見せる |
| `DetectionEvent` | 検出イベント | scan / regression-check / stress-check で見つかった1回分の証拠 | 再検出、重複判定、検出根拠、履歴を失わない |
| `Run` | 実行履歴 | いつ、どのコマンド・設定で検査したか | scope/depth/lens/model/prompt を残して再現できるようにする |
| `StressScenario` | ストレスシナリオ | stress-check が作った仮想変更の条件 | 「何を変えたら壊れそうか」を bug 本体と分ける |
| `RawMetadata` | 生メタデータ | detector 固有の payload, tags, taxonomies など | 将来の分析や移行で情報を落とさない |

### 12.2 Spreadsheet-facing Issue columns

`Issue` はスプレッドシートで人が見るメイン台帳です。`is_new` は保存せず、`first_detected_at` / `last_detected_at` から「今日の新規」「1時間以内の最新」を表示計算します。

```tsv
プロパティ	日本語名	項目	説明
issue_id	問題ID	任意ID	問題を一意に識別するID。
fingerprint	同一判定キー	安定キー	同じ問題を同一視するためのキー。file_a/file_b/pattern/正規化タイトルなどから作る。
title	件名	自由入力	問題の短いタイトル。
record_type	記録種別	不具合; 改善案; 変更リスク; 技術的負債; リファクタ候補; テスト不足	これは何として台帳に残すものか。stress-check の仮想リスクを「バグではない」で潰さないために必要。
bug_verdict	バグ判定	未確認; バグ候補; 確定バグ; バグではない	本当にバグかどうか。誤検知・重複などの終了理由は resolution に分ける。
vulnerability_verdict	脆弱性判定	未確認; 脆弱性候補; 確定脆弱性; 脆弱性ではない	脆弱性かどうかの正規判定。TRUE/FALSE だけだと未確認と非脆弱性が混ざる。
is_vulnerability	脆弱性表示	TRUE; FALSE	表示用の派生列。原則 vulnerability_verdict=確定脆弱性 なら TRUE。
severity	重大度	致命的; 高; 中; 低	実在した場合の影響の大きさ。
certainty	確度	確実; 可能性高; 不確実	本当に問題である確からしさ。delta-lint の taxonomies.certainty 相当。
confidence	確信度	0.0-1.0	確度の数値表現。verifier の confidence を残せる場合に使う。
status	対応状態	未確認; 調査中; 対応中; 修正提出済み; 完了; クローズ	今どう対応しているか。進捗だけを表す。
resolution	終了理由	空欄; 修正済み; 誤検知; 重複; 対応不要; リスク受容; 仕様通り; 却下	クローズした理由。status と分けて矛盾を避ける。
recommended_actions	推奨対応	バグ修正; 脆弱性対応; 改善案; リファクタリング; テスト追加; 調査; 対応不要	どう対応するのがよいか。複数選択を許可する。
first_detected_at	初回発見日時	datetime	この問題を初めて見つけた日時。
last_detected_at	最終検出日時	datetime	この問題を最後に検出した日時。再検出のたびに更新する。
first_detected_by	初回検出元	通常スキャン; セキュリティスキャン; 回帰チェック; ストレスチェック; 手動	最初に何で見つけたか。
last_detected_by	最終検出元	通常スキャン; セキュリティスキャン; 回帰チェック; ストレスチェック; 手動	最後に何で検出されたか。
detection_count	検出回数	数値	何回検出されたか。DetectionEvent の件数から計算してもよい。
duplicate_of	重複元ID	issue_id	重複として閉じる場合、親の issue_id を入れる。
reopened_count	再発回数	数値	修正済み後に再検出された回数。
reopened_at	再発日時	datetime	最後に再発扱いした日時。
accepted_until	リスク受容期限	date	リスク受容・対応不要を期限付きにする場合に使う。
owner	担当	自由入力	調査・修正担当。
affected_area	影響範囲	自由入力	影響する機能・領域。
user_impact	ユーザー影響	自由入力	ユーザーにどう影響するか。
evidence_summary	根拠サマリ	自由入力	なぜ問題と言えるかの短い説明。
tags	タグ	任意タグ	デグレ、決済、認証、重要顧客など補助的な分類。
```

表示用の計算列例:

```tsv
表示列	意味	判定ルール
今日の新規	今日初めて見つかった	first_detected_at の日付が今日
最新検出	直近で見つかった	last_detected_at が現在時刻から1時間以内
今日検出	今日も見つかった	last_detected_at の日付が今日
再検出	過去にも見つかっている	first_detected_at と last_detected_at が異なる
```

### 12.3 Bug and vulnerability rules

最優先で見るのは、デグレかどうかではなく「確定バグか」「脆弱性か」「どの状態か」です。

| 呼び方 | record_type | bug_verdict | vulnerability_verdict | 説明 |
|---|---|---|---|---|
| 普通のバグ | 不具合 | 確定バグ | 脆弱性ではない | セキュリティ影響のない実在バグ |
| バグ候補 | 不具合 | バグ候補 | 未確認 | まだ人間の確認前 |
| 脆弱性バグ | 不具合 | 確定バグ | 確定脆弱性 | セキュリティ上の問題があるバグ |
| 脆弱性候補 | 不具合 | バグ候補 | 脆弱性候補 | security scan などで疑いがある状態 |
| 改善案 | 改善案 | バグではない | 脆弱性ではない | 今はバグではないが直す価値がある |
| リファクタ候補 | リファクタ候補 | バグではない | 脆弱性ではない | 保守性・変更容易性のために直したい |
| テスト不足 | テスト不足 | バグではない | 脆弱性ではない、または未確認 | 実在バグではなくテストで守れていない領域 |
| 変更リスク | 変更リスク | 未確認、またはバグではない | 未確認 | stress-check の仮想変更で壊れやすい箇所 |

`is_vulnerability` は保存の正ではなく表示用です。正規判定は `vulnerability_verdict` です。

```text
vulnerability_verdict = 確定脆弱性 -> is_vulnerability = TRUE
vulnerability_verdict = 脆弱性候補 -> is_vulnerability = TRUE or 候補表示
vulnerability_verdict = 脆弱性ではない -> is_vulnerability = FALSE
vulnerability_verdict = 未確認 -> is_vulnerability = 空欄 or FALSE表示
```

### 12.4 Status and resolution

`status` は進捗だけ、`resolution` は終わった理由だけを表します。これにより、`bug_verdict=確定バグ` なのに `status=誤検知` のような矛盾を避けます。

```tsv
status	日本語名	意味	完了扱い
found	未確認	ツールが見つけたが、まだ人間が判断していない	No
investigating	調査中	内容を確認中	No
in_progress	対応中	修正・対応作業中	No
fix_submitted	修正提出済み	PR や修正案が出ている	No
completed	完了	対応作業が完了した	Yes
closed	クローズ	対応しない、または台帳上閉じた	Yes
```

```tsv
resolution	日本語名	意味
fixed	修正済み	修正が取り込まれた、または問題が解消した
false_positive	誤検知	ツールの検出ミスだった
duplicate	重複	既存の問題と同じだった
wontfix	対応不要	対応しない判断をした
accepted_risk	リスク受容	問題はあるが、今回は許容する
works_as_designed	仕様通り	仕様として正しい挙動だった
rejected	却下	調査の結果、問題として扱わない
```

推奨制約:

```text
status = completed -> resolution は fixed など完了理由を入れる
status = closed -> resolution は false_positive / duplicate / wontfix / accepted_risk / works_as_designed / rejected のいずれか
resolution = duplicate -> duplicate_of を必須にする
resolution = accepted_risk -> accepted_until を推奨する
```

### 12.5 DetectionEvent

`DetectionEvent` は検出1回ごとの証拠です。同じ `Issue` が scan, regression-check, stress-check で何度も見つかっても、Issue を増やさず DetectionEvent を追加します。

```tsv
プロパティ	日本語名	項目	説明
event_id	検出イベントID	任意ID	検出1回ごとのID。
issue_id	問題ID	Issue参照	どの問題に紐づくか。
run_id	実行ID	Run参照	どの実行で見つかったか。
detected_at	検出日時	datetime	この検査で見つかった日時。
detected_by	検出元	通常スキャン; セキュリティスキャン; 回帰チェック; ストレス既存検出; ストレス仮想検出; ストレス負債集約; 手動	何で見つかったか。
pattern	検出パターン	①-⑩など	delta-lint の検出分類。重み付け・分析・重複判定に使う。
category	カテゴリ	contradiction; debt; deep:hook; deep:constant; deep:class; その他	現行 delta-lint の category/taxonomies.category 相当。
file_a	主ファイル	ファイルパス	主な問題箇所。
file_b	関連ファイル	ファイルパス	構造矛盾の相手側。重複判定とID安定化に重要。
evidence_files	証拠ファイル	ファイルパス配列	根拠になったファイル一覧。
evidence_text	証拠本文	自由入力	矛盾・影響・内部証拠の説明。
raw_severity	検出時重大度	high; medium; low	検出器が出した元の重大度。
certainty	検出時確度	definite; probable; uncertain	検出時点の確度。
confidence	検出時確信度	0.0-1.0	検出器・verifier が出した数値。
scenario_id	シナリオID	StressScenario参照	stress-check 由来の場合に仮想変更条件へ紐づける。
tags	タグ	任意タグ	delta-lint の tags を保持。
taxonomies	分類メタデータ	JSON	delta-lint の taxonomies をできるだけそのまま保持。
raw_payload	生データ	JSON	将来の再解析用に detector の元 payload を保持。
```

検出元の意味:

| detected_by | 意味 | Issue 側の初期扱い |
|---|---|---|
| 通常スキャン | 現在のコードに実在する矛盾を探した | `record_type=不具合`, `bug_verdict=バグ候補` |
| セキュリティスキャン | セキュリティ観点で探した | `vulnerability_verdict=脆弱性候補` |
| 回帰チェック | 変更によって壊れていないか確認した | `record_type=不具合`, `bug_verdict=バグ候補` |
| ストレス既存検出 | stress pipeline 中に現在の実在問題を見つけた | `record_type=不具合`, `bug_verdict=バグ候補` |
| ストレス仮想検出 | 仮想変更を入れたら壊れそうな箇所を見つけた | `record_type=変更リスク` or `リファクタ候補` |
| ストレス負債集約 | stress 結果から壊れやすい箇所を集約した | `record_type=技術的負債` |
| 手動 | 人間が登録した | 登録内容に従う |

### 12.6 Run

`Run` は検査の実行条件です。これを落とすと、同じ検出器を使っても「なぜ見つかったか」「どれくらい広く見たか」「再現できるか」が弱くなります。

```tsv
プロパティ	日本語名	項目	説明
run_id	実行ID	任意ID	検査実行を一意に識別するID。
run_type	実行種別	scan; regression_check; stress_check	検査の種類。
command	実行コマンド	自由入力	実際に実行したコマンド。
scope	検査範囲	diff; smart; wide; pr	どの範囲を検査したか。
depth	検査深度	default; deep	依存関係をどこまで深く見たか。
lens	検出観点	default; security; stress	通常、セキュリティ、ストレスなどの観点。
model	使用モデル	モデル名	LLM 差分の再現性のために残す。
backend	LLM backend	cli; api; codex-cli など	呼び出し方式。
prompt_version	プロンプト版	ハッシュ/バージョン	検出プロンプト変更の影響を追う。
config_version	設定版	ハッシュ/バージョン	分類・閾値・profile の版を追う。
started_at	開始日時	datetime	実行開始時刻。
finished_at	終了日時	datetime	実行終了時刻。
status	実行状態	running; completed; failed; timeout; cancelled	検査自体がどう終わったか。
finding_ids	検出Issue/イベントID一覧	ID配列	カバレッジ・未発見推定・再検出分析に使う。
patterns_found	検出パターン一覧	①-⑩配列	検出傾向分析に使う。
repo	対象リポジトリ	リポジトリ名	検査対象。
branch	対象ブランチ	ブランチ名	検査対象ブランチ。
base_ref	比較元	ブランチ/コミット	PRや差分検査の比較元。
```

### 12.7 StressScenario

stress-check は bug 台帳そのものではなく、変更リスクを可視化するための実験です。仮想変更でだけ発火したものをすぐ bug と呼ぶと、実在バグと将来リスクが混ざります。

```tsv
プロパティ	日本語名	項目	説明
scenario_id	シナリオID	任意ID	ストレスシナリオを一意に識別するID。
run_id	実行ID	Run参照	どの stress-check 実行で作られたか。
target_file	対象ファイル	ファイルパス	仮想変更の対象ファイル。
change_description	仮想変更内容	自由入力	「もしこう変えたら？」という変更内容。
category	変更カテゴリ	api_change; schema_change; behavior_change; dependency_change; focused	仮想変更の種類。
affected_files	影響候補ファイル	ファイルパス配列	仮想変更で影響しそうなファイル。
generated_by	生成元	llm; rule; manual	シナリオを誰/何が作ったか。
result	結果	no_issue; contradiction_found; timeout; error	仮想変更を検査した結果。
```

stress-check の主な用途:

1. 地雷マップ: 変更すると壊れやすいファイル・モジュールを特定する。
2. 設計負債の発見: 今は壊れていないが、少しの変更で破綻する構造を見つける。
3. 回帰テスト候補: どこにテストを追加すべきか決める。
4. リファクタ優先度: 変更頻度、fan-out、stress hit 数で優先度をつける。
5. 変更前リスク評価: 大きな改修前に危険箇所を把握する。

### 12.8 Update rules

| ケース | Issue 側 | DetectionEvent 側 |
|---|---|---|
| 新規検出 | 同じ `fingerprint` の未完了 Issue がなければ作成。`first_detected_at` と `last_detected_at` を設定 | 新規 event を追加 |
| 再検出 | Issue は増やさず `last_detected_at`, `last_detected_by`, `detection_count` を更新 | 新規 event を追加 |
| 修正済み後に再検出 | `reopened_count` を増やし、`reopened_at` を設定。運用ルールにより `status=調査中` へ戻すか新 Issue を作成 | 新規 event を追加 |
| 誤検知 | `bug_verdict=バグではない`, `status=クローズ`, `resolution=誤検知` | 判定根拠 event を残す |
| 重複 | `status=クローズ`, `resolution=重複`, `duplicate_of` を設定 | 必要なら重複判定 event を残す |
| リスク受容 | `status=クローズ`, `resolution=リスク受容`, `accepted_until` を推奨 | 判断根拠を残す |
| stress virtual | 原則 `record_type=変更リスク` / `リファクタ候補` / `テスト不足`。実在バグ確認後だけ `不具合` に昇格 | `scenario_id` 付き event を追加 |

### 12.9 Configurable terminology

`デグレ`, `リグレッションバグ`, `回帰不具合` のような呼び方はチームで変わるため、内部値と表示名を分けます。デグレは最優先プロパティにしなくてもよいですが、必要なら `tags` や `raw_metadata`、または追加列として保持できます。

```yaml
labels:
  vulnerability_verdict:
    candidate:
      label: 脆弱性候補
    confirmed:
      label: 確定脆弱性
  tags:
    regression:
      label: デグレ
      aliases:
        - リグレッションバグ
        - 回帰不具合
```

### 12.10 Current implementation gap

現行 delta-lint は `status`, `severity`, `found_by`, `tags`, `taxonomies`, `category`, `pattern`, `file_b`, `scan_history` を持っていますが、次の軸は第一級フィールドとしては整理されていません。

- `record_type`: 不具合、改善案、変更リスク、技術的負債、リファクタ候補、テスト不足。
- `bug_verdict`: 未確認、バグ候補、確定バグ、バグではない。
- `vulnerability_verdict`: 未確認、脆弱性候補、確定脆弱性、脆弱性ではない。
- `resolution`: 修正済み、誤検知、重複、対応不要、リスク受容、仕様通り、却下。
- `fingerprint`: scan/regression-check/stress-check 間で同じ問題を同一視するキー。
- `DetectionEvent`: 検出1回ごとの証拠履歴。
- `Run`: scope/depth/lens/model/prompt/config/finding_ids/patterns_found を紐づける実行履歴。
- `StressScenario`: stress virtual finding と仮想変更条件を紐づける ID。
- numeric `confidence`: verifier の数値 confidence は通常 finding JSONL の第一級フィールドとして残らない。

移植先では、現行の `Finding` JSONL を単一テーブルとして再現するより、`issues`, `detection_events`, `runs`, `stress_scenarios`, `raw_metadata` に分けた方が、上司報告・監査・再現性・集計のすべてで扱いやすくなります。

## 13. Current implementation caveats

移植時にそのまま信じるとズレる箇所です。

1. Skill の auto-init は CLI scan 内ではなく skill layer の責務。
   - `cli.py scan` 自体は `.delta-lint/stress-test/structure.json` がない場合に自動で `init` を呼ぶ実装ではない。

2. Step 7 自動調査/status update は CLI の明示ステップとして扱う。
   - `cmd_scan.py` は verifier outcome を `confirmed/suspicious/unverified/false_positive/rejected` として event 保存する。
   - 保存済み finding の再判定は `python cli.py findings triage --repo <repo>` で実行する。
   - agent workflow はこの CLI step を呼び出す orchestrator であり、status 判定そのものを暗黙責務にしない。

3. `--profile strict` は skill から参照されているが、built-in profile には存在しない。
   - built-in は `deep`, `light`, `security` のみ。
   - repo-local `.delta-lint/profiles/strict.yml` がない場合、CLI は warning を出して profile なしで進む。
   - Branch Diff / Release Diff を本当に strict にしたいなら `strict.yml` を追加するか、skill ルーティングを `--profile deep` 等へ変更する必要がある。

4. `argument-reference.md` の一部 default と実コードに差がある。
   - `--lang` は argument reference では `en` default とあるが、`cli.py` では `ja` default。
   - retrieval default はコード上 `MAX_CONTEXT_CHARS=40000`, `MAX_FILE_CHARS=15000`。文書側に古い値が残っている可能性がある。

5. `--files` は skill では手動利用禁止だが、CLI は batch child process で内部利用する。
   - 移植時は external API と internal API の扱いを分ける。

6. `cmd_scan_deep()` は存在するが、現在の `cli.py scan --depth deep` からは直接呼ばれていない。
   - 実際の `--depth deep` は通常 `scanner.scan()` の context `max_hops=3` として処理される。
   - `cmd_scan_deep()` は regex surface extraction + contract graph + deep verifier の別 pipeline だが、現行 routing 上は legacy/unwired と見なすのが安全。

7. `/regression-check` の spec/design mode は skill 文書だけで、専用 Python CLI はない。
   - `.delta-lint/knowledge/` を読む agent 実装が必要。

8. Middleware / infra / version upgrade の Web 調査は Python CLI ではない。
   - 別サービス移植時は browser/search subsystem を orchestrator 側に持たせる。

## 14. Minimal equivalent command table

| User command | Skill decision | CLI equivalent |
|---|---|---|
| `/delta-scan` | normal diff scan | `python cli.py scan --repo <repo> --lang ja --verbose` |
| `/delta-scan 1年分` | wider diff scan | `python cli.py scan --repo <repo> --lang ja --since 1year --verbose` |
| `/delta-scan PRレビュー` | PR scan | `python cli.py scan --repo <repo> --lang ja --scope pr --verbose` |
| `/delta-scan --scope smart` | git-history priority | `python cli.py scan --repo <repo> --scope smart --lang ja --verbose` |
| `/delta-scan --scope wide` | all source files | `python cli.py scan --repo <repo> --scope wide --lang ja --verbose` |
| `/delta-scan --depth deep` | transitive deps | `python cli.py scan --repo <repo> --depth deep --lang ja --verbose` |
| `/delta-scan --lens security` | security lens | `python cli.py scan --repo <repo> --lens security --lang ja --verbose` |
| `/delta-scan --lens stress` | stress test | `python stress_test.py --repo <repo> --parallel 10 --verbose --visualize --max-wall-time 2400 --lang ja` |
| `/regression-check` -> コード差分 | diff regression | `python cli.py scan --repo <repo> --scope diff` |
| `/regression-check` -> PR | PR regression | `python cli.py scan --repo <repo> --scope pr` |
| `/regression-check` -> 修正PR | deep PR regression | `python cli.py scan --repo <repo> --scope pr --depth deep` |
| `/regression-check` -> ブランチ差分 | branch diff | `python cli.py scan --repo <repo> --scope pr --base origin/<base_branch> --profile strict` |
| `/regression-check` -> リリース後確認 | release diff | `python cli.py scan --repo <repo> --scope pr --base origin/<main_release_branch> --profile strict` |

## 15. One-page flow for boss report

```text
/delta-scan
  -> Claude Code skill が intent / language / persona / scope を決める
  -> 必要なら init
  -> cli.py scan
      -> config/profile merge
      -> scope 別に対象ファイル選択
      -> context build
          -> changed files
          -> sibling_map
          -> import deps
          -> hook/event deps
          -> docs/contracts
      -> LLM detection: 候補を広く出す
      -> LLM verification: 誤検出を落とす
      -> severity/suppress/policy filter
      -> verifier outcome を findings JSONL / scan history / dashboard に保存
      -> 必要なら `findings triage` で保存済み finding を明示的に再判定
  -> found/unverified が 0 なら完了

/regression-check
  -> 何を確認するか聞く
  -> 仕様/設計なら knowledge と design review 観点で影響範囲を出す
  -> コード/PR/ブランチ/リリースなら cli.py scan の適切な mode に委譲
  -> raw findings ではなく「デグレなし / デグレ可能性あり」の統一形式で返す
```
