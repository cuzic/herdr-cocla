# ADR-0008 implement ジョブ後の verify・commit・push

- Status: Accepted
- Date: 2026-12-26
- Decision owners: herdr-cocla maintainers

## Context

ADR-0007 では、implement ジョブの後に依頼元の Claude がテストをやり直し、差分を確かめて commit・push する。ooxml-rs の PptxGenJS 互換ラインでは小さなジョブが続き、この後処理が依頼元のトークンの大半を使う。worker に Git を使わせない ADR-0007 の方針は変えずに、後処理を herdr-cocla の決まった手順にしたい（2026-12-26、オーナー承認）。

## Decision

- `submit` と `wait` に `--verify CMD`（繰り返し可）、`--commit-message MSG` または `--commit-message-file PATH`、`--push` を追加する。`submit` では `--mode implement` のときだけ受け付ける。`--push` には commit message が必要。誤った指定は、キューへ送る前に `invalid_post_steps` / `invalid_commit_message` で止める。
- 後処理は、結果を受け取った `submit` / `wait` のプロセス（クライアントの herdr-cocla）が行い、broker は行わない。
  - キューのファイルから、サンドボックスの外の broker に任意のコマンドを実行させないため。
  - コマンドがクライアントの権限と環境変数（`CARGO_BUILD_JOBS` など）で動くため。
  - broker のコードは変わらないので、入れ直した後に broker-restart は要らない。
  - `submit` が待ち切れずに終わったら（exit 3）、同じオプションを `wait` に渡す。
- 実行するのは、ジョブが成功し（返信の `ok` が true）、`git_check.ok` が true のときだけ。そうでなければ何もせず、`post_steps_skipped: "job_failed"` を付ける。review の結果（`git_check` なし）には `post_steps_error` を付けて失敗にする。
- verify: worktree のルートで、各 CMD をシェル（POSIX では `sh -c`、Windows では `cmd`）で順に実行する（標準入力は `/dev/null`、stdout と stderr はまとめる）。結果の `verify` に `{cmd, exit_code, duration_s, output_tail}` を入れる。`output_tail` は末尾 40 行。1 つ目の失敗で止める。各コマンドの上限は `verify_timeout_seconds`（既定 3600、1〜86400）で、超えたらプロセスグループ（Windows ではプロセスツリー）ごと止め、`exit_code: null` と `timed_out: true` を記録する。worker の自己申告 `result.verification` はそのまま残す。
- Git の検査は、`git add -A` で commit されることになる tree を一時 index で作り、`git_check.worktree_tree` に記録する（実際の index には触れない）。
- commit: HEAD が `git_check.head_after` のままで、いまの worktree から作った tree が `worktree_tree` と同じことを確かめる。`git add -A` の後にも index の tree を比べる。違えば（verify のフォーマッタ、後続のジョブ、別の作業が worktree を変えた）commit しない。記録のない古い検査結果では commit しない。変更がなければ `commit: {no_changes: true, sha: null, files: []}` を返す。あれば `git add -A`、`git commit -F -` でクライアントのメッセージ（トレーラーを含む）をそのまま使い、`commit: {sha, files}` を返す。commit が失敗したら index を戻し、変更は未コミットのまま残す。
- push: commit したときだけ行う。`-` で始まる remote・merge の設定は、オプションとして解釈されないよう拒否する。ブランチに upstream（`branch.<b>.remote` / `.merge`）があれば `git push <remote> HEAD:<merge>`、なければ `git push -u origin <branch>`。force はしない。拒否されたら pull・merge はせず、`push: {ok: false, remote_ref, error}` を返す。commit はローカルに残る。
- いずれかの段階で失敗したら、返信の `ok` を false にし、`post_steps_error` に理由を書く。終了コードは 1。
- 後処理の commit・push は、Git の検査（`git_check`）の後に行うので、違反判定の対象にならない。検査は worker の作業が終わった時点で一度だけ行い、記録したものを `job get` / `job wait` も返す。

## Consequences

- verify と commit は、worker の自己申告を信用しない手順になる。依頼元は返信の `verify`・`commit`・`push` だけを見ればよい。
- 1 つの worktree に複数のジョブを同時に積むと、後続のジョブが worktree を変えうる。その場合は「worktree changed after the Git check」で commit しないので、後処理を使うときは 1 つずつ送る。
- `git add -A` は、worktree の追跡されていないファイルもすべて commit する。ビルド成果物は `.gitignore` で除く必要がある。
- `git commit` はリポジトリの hook（pre-commit など）を動かす。Git の検査は `.git/` の中を見ないので、worker のサンドボックスが `.git/` に書けない（Codex・Muse の worktree 書き込み制限、linked worktree では gitdir が worktree の外）ことが前提になる。
- verify が自分で書き換えるコマンド（`cargo fmt` など）は commit を止める。整形は worker に任せ、verify には `--check` 付きのコマンドを渡す。
- push の認証で対話が必要な環境では、push はタイムアウト（600 秒）か失敗で終わる。
