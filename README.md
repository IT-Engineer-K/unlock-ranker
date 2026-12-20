# unlock-ranker

`unlock-ranker` は、ドキュメント処理パイプラインにおける保留（hold）ブロッカーを、期待される日次アンロック ROI（Unlock ROI）順にランク付けする外部依存ゼロ・読み取り専用の Python CLI およびライブラリです。

- [English README](./README.en.md)
- [要件定義 (REQUIREMENTS)](./docs/REQUIREMENTS.md)
- [ライセンス (LICENSE)](./LICENSE)

保留イベントログ・サンプルインデックス・実績ログ・監査ラベルファイルを集約し、**「どの単一ブロッカーまたは後段ステージ保留を解消すれば、1日あたり最も大きな価値が解放されるか？」** という運用上の問いに決定的な優先順位で答えます。

## 主な機能

- **実行時依存ゼロ**: Python `>=3.10` の標準ライブラリのみで動作します。
- **読み取り専用・決定的**: 入力データを一切改変せず、ネットワーク通信も行わず、通常のログ量であれば 1 秒未満で完了します。
- **ブロッカー件数別の分離集計**:
  - `0` 項目ブロッカー（`post_stage_only`）: 全基本項目が通過し、後段チェック（`items` や `summary` 検証など）で保留された案件。
  - `1` 項目ブロッカー（`single_field`）: 単一の基本項目のみが送信をブロックしている案件。
  - `2+` 項目ブロッカー（`multi_blocker`）: 単一修正による ROI 見積もりが過大にならないよう、サマリ集計のみに含めランキングからは分離します。
- **PII 非保持のパターン正規化**: グループ化前に引用符付きの生値・数値・日付・メールアドレス・ID トークンをプレースホルダ（`<STR>`, `<NUM>`, `<DATE>`, `<EMAIL>`, `<ID>`）へ置換します。
- **設定ファイル駆動の ROI 算出**: ドキュメント種別・期待処理単位・単価は JSON 設定ファイルまたは `RateConfig` オブジェクトから外部注入され、コード内にハードコードされません。
- **証跡ギャップ追跡**: ブロッカーグループごとに `samples_with_image`・`audited_count`・`missing_repro`（既定目標 `3`）・`missing_holdout`（既定目標 `5`）を集計します。

## インストール

```bash
pip install -e .
```

インストールせずにソースから直接実行することもできます：

```bash
PYTHONPATH=src python -m unlock_ranker.cli --help
```

## クイックスタート

レート設定ファイル（例: `rates.json`）を作成します：

```json
{
  "default": { "expected_units": 10.0, "unit_rate": 0.5 },
  "kinds": {
    "form_a": { "expected_units": 20.0, "unit_rate": 0.5 },
    "form_b": { "expected_units": 12.0, "unit_rate": 0.25 }
  }
}
```

CLI を実行します：

```bash
unlock-ranker \
  --events path/to/events.jsonl \
  --samples path/to/samples.jsonl \
  --labels path/to/labels.jsonl \
  --rates path/to/rates.json \
  --window 7d \
  --mode autosubmit \
  --format table
```

機械可読な JSON 出力を得る場合：

```bash
unlock-ranker --events path/to/events.jsonl --rates path/to/rates.json --window 24h --format json
```

## CLI オプション

| フラグ | 説明 | 既定値 |
| --- | --- | --- |
| `--events` | 保留イベント JSON / JSONL ファイルまたはディレクトリのパス（必須） | — |
| `--samples` | サンプルインデックス JSON / JSONL ファイルまたはディレクトリのパス | なし |
| `--labels` | 監査ラベル JSON / JSONL ファイルまたはディレクトリのパス | なし |
| `--perf` | 実績ログ JSON / JSONL ファイルまたはディレクトリのパス | なし |
| `--rates` | レート設定 JSON ファイルのパス | 中立値 `1.0 * 1.0` |
| `--window` | 集計期間ウィンドウ（`24h`, `72h`, `7d`, `all`） | `7d` |
| `--mode` | 実行モードで絞り込み（例: `autosubmit`, `trial`, 任意値） | 全モード |
| `--now` | 基準となる ISO-8601 UTC タイムスタンプ（省略時は最新イベント時刻） | 最新イベント時刻 |
| `--repro-target` | ブロッカーあたりの再現サンプル目標件数 | `3` |
| `--holdout-target` | ブロッカーあたりの評価（holdout）サンプル目標件数 | `5` |
| `--format` | 出力形式（`table` または `json`） | `table` |
| `--sort-by` | 並び順（`roi`, `ai-cost`, `ai-attempts`） | `roi` |
| `--ai-only` | AI 試行またはコスト記録があるイベントのみを対象にする | `false` |
| `--emit-targets` | `targeted-sampler` 向け `capture_targets.json` を `PATH`（`-` で標準出力）へ書き出す | なし |
| `--targets-top` | `--emit-targets` に含める上位ブロッカー数の上限 | 全件 |

## テストの実行

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

データ契約と仕様の詳細は [docs/REQUIREMENTS.md](./docs/REQUIREMENTS.md) を参照してください。
