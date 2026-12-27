# ADR-0012 人が張り付かないループのための失敗の分類・取り消し・上限・書き換えの制限・続き

- Status: Accepted
- Date: 2026-12-27
- Decision owners: herdr-cocla maintainers

## Context

ADR-0010 の後も、自律ループ（client が submit → wait → 判断 を繰り返す）には足りないものがあった（2026-12-27、ooxml-rs と awase）。

- 失敗の理由が機械で読めない。jobs/ 96 件のうち 63 件が not_sent / agent_status_unavailable だった。
- 依頼を取り消せない。
- worker が増え続ける。sessions.json に 69 件たまっていた。
- worker がテストや CI の設定を書き換える（cargo fmt で 310 ファイル、test/ci-node.sh の変更）。
- needs_input の続きを送れない（worktree_dirty になる）。
- timeout の後も worker が動き続ける。
- stop の後に Muse Code の session host（`muse-bin serve`）が残る。

## Decision

- 失敗の分類（`failures.classify`）:
  - broker の失敗返信、`wait` の broker_dead、ジョブ後の処理の失敗に、`failure: {cause, retryable}` を付ける。
  - cause は次のいずれか。trust_prompt / busy / timeout / broker_dead / worktree / git_violation / policy / verify / config / sandbox / needs_input / cancelled / rate_limit / worker_failed / error。
  - rate_limit は、Claude Code の観測フックが記録した StopFailure の reason（rate_limit・billing_error・account_on_hold）で、ジョブ中に記録されたものから判断する。
  - retryable は「別の試行（別の worker を含む）なら通りうる」の意味。worktree・config・needs_input・cancelled は false。
  - どの worker に回すかは client が決める。
- 送られなかったジョブ（not_sent）は、broker が再試行を待つ前にジョブディレクトリを消す。job_id の使い回しより単純で、ディレクトリがたまらない。
- `cancel REPO TARGET REQUEST_ID`:
  - 未処理の依頼は inbox から消し、`cancelled` の返信を置く。
  - broker が取った後なら、そのジョブを `job cancel` と同じ手順で止める。
  - 完了済みなら `already_completed` を返す。
- `max_live_workers`（既定 8、0 で無制限）: submit が新しい worker を起動するとき、生きている登録 worker が上限に達していれば `capacity` で拒否する。
- `jobs [--state S] [--limit N]`: ジョブを新しい順に一覧する。
- `cleanup` は、終わった端末の登録も sessions.json から消す。
- ジョブ後の処理（ADR-0008）で、`submit` / `wait` に次のオプションを追加する。どれも verify の前に確かめ、違反は `policy_violations` と cause `policy` で失敗にする（commit しない）。
  - `--protect PATTERN`: 既存の追跡ファイルを変更・削除したら違反。新規ファイルの追加は可。
  - `--allowed-paths PATTERN`: このパターンの外を変えたら違反。
  - `--keep-tests`: 変更した Rust ファイルの `#[test]`（`#[tokio::test]` などを含む）の数が減ったら違反。
  - パターンは `*` `?`（ディレクトリをまたがない）と `**`（またぐ）。空白を含むものや `/` `!` で始まるものは、キューに入れる前に `invalid_pattern` で拒否する。
  - commit message があるのに `--verify` がなければ、`warnings` で知らせる。
- `submit --mode implement --continue-from JOB_ID`: 同じ worktree の、Git の検査を通った implement ジョブの続きを送る。
  - HEAD と worktree の中身（ADR-0008 の `worktree_tree`）がそのジョブの直後と同じなら、未コミットの変更があっても受け付ける。違えば `continue_mismatch`。
  - キューの依頼には `continue_from` を足し、broker は delegate に渡す。
  - worker へのプロンプトに、前のジョブの変更の上に続けることを書く。
- 時間切れ: implement ジョブの上限、または `hc send --wait` の timeout を過ぎて結果がないとき、worker がまだ working / blocked なら `hc interrupt` を送る。`job_timeout` の details に `worker_left_working` を入れる。
- stop の取りこぼし: `stop` は `hc kill` の前に、worker 端末のプロセスとその子孫を、起動の識別子（Linux の boot id と開始時刻）付きで記録する。kill の 2 秒後に残っているものには SIGTERM、続けて SIGKILL を送り、`leftover_processes_ended` に返す。識別子が変わったプロセス（PID の再利用）には触れない。

## Consequences

- `--keep-tests` が見るのは関数の件数だけで、中身の変更は見ない。Rust 以外の言語は見ない。テストの中身は、レビューと verify で守る。
- protect は追跡ファイルの変更・削除だけを見る。新しいファイルでテストを置き換える書き換えは、レビューで見る。
- 古い broker は `continue_from` を知らないので、0.5.0 の自動入れ替え（ADR-0011）か `broker-restart --all` の後で使う。
