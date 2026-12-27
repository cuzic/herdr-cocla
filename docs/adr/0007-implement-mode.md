# ADR-0007 worktree を編集する implement モード

- Status: Accepted
- Date: 2026-11-30
- Decision owners: herdr-cocla maintainers

## Context

ADR-0001 の Phase 3 は、明示的な設定の下で `implement` を追加し、書き込む worker ごとに別の Git worktree を使い、リポジトリの差分を worker の要約とは独立に取得し、commit・push・マージ・PR 作成は既定で委任の範囲外にする、と計画していた。ooxml-rs では、Claude Code が仕様を書いて Muse Code に実装とレビュー指摘の修正を任せたい。commit と push は依頼元の Claude が差分を確かめてから行う（2026-11-30、オーナー決定）。

## Decision

- `delegate --mode implement` と `submit --mode implement REPO TARGET TASK` を追加する。設定 `implement_enabled`（既定 `false`）が `true` のときだけ受け付け、そうでなければ `implement_disabled` で止める。キューの依頼は `{"id", "task", "mode": "implement"}`。`mode` のない依頼は従来どおり review。
- worker に許すのは、セッションの作業ディレクトリ内のファイル編集とビルド・テストの実行だけ。依頼の `permission` は `worktree_write` になり、プロンプトは Git の状態を変える操作（add・commit・stash・reset・branch の切り替え・merge・rebase・cherry-pick・pull・fetch・push・tag・branch）と PR の作成・更新を禁じ、変更を未コミットのまま残すよう指示する。
- herdr-cocla は worker の報告を信用せず、Git を自分で確かめる。
  - 送信前: 作業ディレクトリが worktree のルートであること（`not_worktree_root`）、未コミットの変更や未追跡ファイルがないこと（`worktree_dirty`）、merge や rebase などの途中でないこと（`git_operation_in_progress`）。いずれも送信前のエラーで、ジョブは送られない。HEAD、ブランチ、upstream の追跡 ref を記録する。
  - 結果の受け取り後: HEAD、ブランチ、upstream が変わっていないこと、index に何もステージされていないこと、Git の操作が途中で残っていないこと。違反があれば worker の報告に関係なく結果の `status` を `failed`、`error.code` を `git_state_changed` にする。worker の元の状態は `error.worker_status` に残す。
  - 結果には `git_check`（`head_before`、`head_after`、`violations`、`git status` から取った `files_changed` と `changes`）を付け、成功時は `files_changed_observed` も付ける。worker が実行したテストは、worker が `verification` に `{command, exit_code, ok, summary}` で記録する（自己申告）。
- 比較するのはこの worktree の HEAD、そのブランチ、upstream だけにする。`refs/heads` は同じリポジトリのすべての worktree で共有されるので、他のセッションが別ブランチにコミットしても違反にしない。
- Muse Code の worker は、実装ジョブの結果をワークツリー直下の `.herdr-cocla-<job_id>/result.json` に書く。Muse のサンドボックスは jobs ディレクトリ（`~/.local/state/herdr-cocla/jobs`）へ書けず、Codex の `--add-dir` に当たる指定もないため、そのままでは毎回承認待ちで止まる（2026-11-30、初回の実利用で発生）。herdr-cocla は Git の検査用の記録を取った後でこのディレクトリを作り、結果を読む時（delegate、`job recover`、`job get`、`job wait`）に jobs ディレクトリへ移してディレクトリを消してから Git を検査する。review などの読み取り専用ジョブは従来どおり jobs ディレクトリへ書く。
- worker のターンが結果なしで終わっても、すぐには修復を頼まない。Muse Code は長いビルドやテストを数分でバックグラウンドへ回してターンを終え、完了時に新しいターンを始めるため、最初のターン終了で結果を求めるとゲートの途中で打ち切ってしまう（2026-11-30、2 回目の実利用で発生）。herdr-cocla は結果ファイルを待ち続け、worker が `idle` / `done` のまま `implement_idle_grace_seconds`（既定 1200 秒）結果を出さないときだけ修復を頼む。全体の上限は `implement_timeout_seconds`。プロンプトでも、長いコマンドは終わるまで待ってから結果を書き、書いたら作業を止めるよう指示する。
- Muse Code の Linux サンドボックスは、ワークスペース直下に `.agents/`・`.eden/`・`.hg/`・`.muse/`・`.sl/` などの mount 先を作り、`.tbh-sandbox-mountpoint.<pid>` を置く。サンドボックス内のプロセスが動いている間は残る。Muse 自身が「この目印だけを含むディレクトリはサンドボックスの残骸で、消してよい」としているので、herdr-cocla は送信前の clean の確認と Git の検査の前に、目印だけを含む未追跡のトップレベルのディレクトリを消し、`sandbox_residue_removed` に記録する。
- 実装ジョブの待ち時間は `implement_timeout_seconds`（既定 3600、60〜86400）。review などは従来どおり `send_timeout_seconds`。
- `job get` と `job wait` も検査結果を付けて返す。`job wait` は、検査が済む（delegate か `job recover` が記録する）まで結果を返さない。

## Consequences

- 依頼元は PR ごとに専用の worktree を用意し、その worktree のルートで worker を動かす（キュー名は従来どおり `<worktree 名>-<target>`）。
- push は upstream の追跡 ref で検出するが、upstream のないブランチへの push や、追跡 ref を更新しない push は検出できない。プロンプトでの禁止と依頼元の確認が前提。
- worktree 外の編集（結果ファイル以外）は `git status` に出ないので検出しない。Muse・Codex ではサンドボックスが書き込み先を worktree に制限する。
- worker が実行したテストの成否は自己申告で、herdr-cocla は再実行しない。依頼元が必要に応じて確かめる。
- Note（2026-12-27）: upstream の追跡 ref が動いたことは、違反ではなく `git_check.warnings` に記録する。他のセッションの fetch でも同じ ref が動き、成功したジョブを失敗にしていたため（ADR-0010）。
- Note（2026-12-26）: 依頼元が指定すれば、herdr-cocla がジョブ後に verify・commit・push を決まった手順で行う（[ADR-0008](0008-post-job-verify-commit-push.md)）。worker に Git を許さない方針は変わらない。
