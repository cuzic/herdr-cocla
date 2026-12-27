# ADR-0009 待たない submit と、implement 用 worktree の自動作成

- Status: Accepted
- Date: 2026-12-27
- Decision owners: herdr-cocla maintainers

## Context

Muse Code を client（親）にして、Claude Code と Codex に仕事を並列に任せたい（2026-12-27、オーナーの依頼）。これまでの `submit` は 1 件ごとに結果まで待つ。implement ジョブは、worker ごとの clean な worktree を client が自分で用意する必要があった。

## Decision

- `submit --no-wait`: 依頼を公開し（必要なら worker と broker を起動し）、`{ok, id, repo, target, wait}` を出して終わる。`wait` は結果を受け取る argv。ジョブ後の処理（ADR-0008）は結果を受け取るプロセスで行うので、`--no-wait` とは併用できず、`wait` に渡す。
- `submit --mode implement --worktree NAME [--base REF]`: `<main checkout>/.worktrees/<checkout 名>-NAME` をブランチ NAME で作る（既にあれば再利用する）。そしてその worktree を REPO として送る。
  - 新しいブランチの起点は、REPO の HEAD か REF。既存のブランチ NAME はそのまま checkout し、`--base` との併用は `branch_exists` で拒否する。
  - 名前は英小文字・数字・`_`・`-` に限る（`-` で始まらない）。セッション名 `<checkout 名>-NAME-<target>` が 32 文字に収まらなければ、worktree を作る前に `invalid_worktree_name` で止める。bare リポジトリは拒否する。
  - `/.worktrees/` を共通の `info/exclude` に足し、元の checkout を clean に保つ。
  - 作成は、引数・設定（`implement_enabled`）・ターゲットを検証した後に行う。
- worktree は checkout の中に置く。実機で確かめた結果（2026-12-27）は次のとおり。
  - Claude Code は、入れ子の worktree で信頼確認を出さずに `idle` になった。
  - Codex は、入れ子の worktree の信頼をリポジトリのルートで判定する（未信頼のルートでは「Trusting will apply to the repository root」と出る）。
  - よって、信頼済みのリポジトリなら、新しい worktree ごとに確認で止まらない。兄弟ディレクトリに置くと、Claude Code が毎回止まる。
- worktree ごとにセッション名とキュー名（`<checkout 名>-NAME-<target>`）が分かれるので、worker も broker も別になり、並列に動く。
- 並列に配り、回収し、統合する手順は、Skill（`skills/herdr-cocla/SKILL.md`）に書く。Muse の承認設定は従来どおり書き換えない。

## Consequences

- 親ディレクトリを探すツールは、外側の checkout を見ることがある（`[workspace]` を持たない Cargo のメンバーなど）。
- 終わった worktree と worker は自動では片付けない。`git worktree remove` と `hc kill` で利用者か client が消す。
- 1 つの worktree には 1 ジョブずつ送る（ADR-0008 と同じ）。
