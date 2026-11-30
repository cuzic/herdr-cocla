# ADR-0006 依頼先と依頼元のエージェントを選べるようにする

- Status: Proposed
- Date: 2026-11-26
- Decision owners: herdr-cocla maintainers

## Context

これまでの herdr-cocla は「Codex が依頼し、Claude Code が答える」組み合わせに固定されていた。依頼の中身（`hc send --wait` で対話セッションへ送り、`result.json` をアトミックに書かせて検証する）はエージェントに依存しない。herdr-core は Codex と Muse Code についても `idle` / `done` / `working` などの状態を報告する。Claude Code から Codex、Codex から Muse Code、Claude Code から Muse Code への依頼にも同じ仕組みを使いたい。

## Decision

- 答える側を worker、依頼する側を client と呼ぶ。登録セッションは `agent`（`claude` / `codex` / `muse`、既定 `claude`）を持つ。`session start --agent` で選ぶ。同じ登録名を別エージェントで再利用しようとした場合は `session_agent_mismatch` で停止する。
- `launch` / `serve` / `submit` / `wait` / `broker restart` の第2引数を「モデル」から「ターゲット」に広げる。`opus` と `sonnet` は従来どおり Claude Code とそのモデルを意味し、セッション名とキュー名も変えない。`claude` / `codex` / `muse` は各エージェントを worker にする。新規 worker のモデルは `--worker-model` で指定する。
- client は利用者が自分で起動したエージェント（Claude Code / Codex / Muse Code）とし、client を選ぶコマンドラインオプションは設けない。client は `herdr-cocla submit REPO TARGET TASK` を実行するだけでよい。`submit` はキューを処理する broker がなければ、worker セッションと broker を起動してから依頼を公開する。同時の `submit` はキューの制御ロックで直列化し、起動は1回にする。`launch` は従来どおり Codex と worker と broker をまとめて起動する手段として残す。
- worker は `hc run --no-parent` で起動する。起動した client の子端末にすると、client の終了で共有 worker も終了するため。
- 送信前に端末の `status.app` が登録エージェントと異なれば `agent_mismatch` で停止する。状態が `idle` / `done` 以外なら従来どおり送らない。
- Codex worker は `result.json` を作業ディレクトリ外の jobs ディレクトリへ書くため、`--add-dir <jobs>` を付けて起動する。Codex は read-only サンドボックスで `--add-dir` を受けると終了するので、`codex_worker_args` がサンドボックスを選んでいなければ `--sandbox workspace-write` を付け、`read-only` の指定は拒否する。承認やサンドボックスを無効にする worker 引数は設定時に拒否する。
- Claude 以外の worker は、herdr-core の PATH が利用者のシェルと異なっても起動できるよう、絶対パスと呼び出し元の PATH を `env` で渡して起動する。
- Claude Code 固有の観測フック（ADR-0003）は Claude worker にだけ設定する。

## Consequences

- Muse Code を client にすると、サンドボックス内の `herdr-cocla submit` はキュー（`~/herdr-cocla-reviews`）へ書けず、Muse が承認を求める。承認は利用者の判断とし、herdr-cocla は Muse の承認設定を書き換えない。README で、初回に「このワークスペースでは常に許可」を選べることを案内する。
- Muse Code はワークスペース外への書き込みに独自の承認方針を使う。承認を求められた場合や、初回の更新ダイアログは利用者が端末に接続して応答する。ワークスペースの信頼確認は、Muse worker を `--trust-workspace`（その実行だけ信頼し、保存しない）付きで起動して出さない（2026-11-30 追記: 新しい worktree ごとに確認で止まり、状態を報告しないまま全依頼が `agent_status_unavailable` で失敗したため）。
- `status` と `launch` の JSON は従来のキーを保ったまま、`worker_agent` などの中立的なキーを追加する。
- 初回起動の worker が更新・信頼確認ダイアログで止まった場合、依頼は保留のままになる。`submit` は接続先セッション名を表示する。

## Verification

偽の `hc` で worker ごとの起動引数、エージェント不一致の拒否、client ごとのラベルと採用判定、ターゲットとセッション名の対応を検証する。実機では Muse worker への `delegate`、broker 経由の `submit` / `wait`、Claude → Muse と Muse → Claude の依頼が検証済みの結果を返すことを確認した。Codex worker は起動とプロンプト送信までを実機で確認し、サンドボックスの書き込み可否は `codex sandbox` で確認した。モデル応答を含む Codex の通し確認は、利用上限の解除後に行う。
