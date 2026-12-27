# ADR-0010 worker と broker の停止、止まった broker の検出、worktree ごとの書き込み

- Status: Accepted
- Date: 2026-12-27
- Decision owners: herdr-cocla maintainers

## Context

人が張り付かない長時間の自律ループ（Muse Code が親）で、次の不具合が起きた（2026-12-27、ooxml-rs）。

- worker と broker を止める手段がない。client が `git worktree remove` しかしないので、削除済みの worktree で muse-bin と broker の 31 プロセスが 4〜15 時間残った（RSS 合計約 5.9 GB）。
- broker が死ぬと、`wait` は results しか見ないので、いつまでも exit 3 を返した。
- 同じ worktree に、別の target（別の worker）の implement ジョブが同時に入れた。clean の確認は開始時の 1 回だけなので、互いの変更が混ざる。
- 他のセッションの fetch で upstream の追跡 ref が動き、成功したジョブが `git_state_changed` になった。

## Decision

- `herdr-cocla stop REPO TARGET [--remove-worktree] [--timeout S]` を追加する。
  - 処理の順序:
    1. キューの制御ロックを取る。
    2. broker に stop ファイルで停止を頼み、今のジョブの後で止まるのを待つ（`broker-restart` と同じ手順）。
    3. worker 端末の lock を取って `hc kill` する。
    4. sessions.json から登録を消す。
  - REPO が既に無くても動く。登録の cwd が REPO と違うときは、他の worker を止めないよう `session_cwd_mismatch` で拒否する。
  - `--remove-worktree` は、main checkout から `git worktree remove` を force なしで実行する。変更が残っていれば消さずに失敗し、ブランチは残す。main checkout は消さない。
  - 時間内に止まらなければ exit 3 で `stop_pending` を返す。
- broker は 30 秒ごとに、REPO が存在するか、登録の worker 端末が終わっていないかを確かめる。どちらかが無ければ、binding に `stopped` と `stop_reason` を書いて終わる。hc の一時的な失敗では止まらない。
- `wait` は、結果がなく、依頼が inbox か inflight にあり、broker が動いていなければ `broker_dead` として exit 4 で終わる。確認は開始時と 10 秒ごとに行う。キューの制御ロックが取られている間（restart や自動起動の途中）は broker_dead にしない。inbox に残った依頼は、broker が再び動けば処理されるので、再投入せず待ち直すよう案内する。inflight の依頼には `job recover` を案内する。exit 3 と exit 4 では、stdout に `{ok: false, id, state, job_id}` を出す（`state`: queued / running / broker_dead）。`wait --timeout N` で待つ時間を指定できる。
- implement ジョブは、worker 端末の lock に加えて worktree（cwd）単位の lock を取る。取れなければ `worktree_busy` で送らない（再試行しない）。
- upstream の追跡 ref の移動は、違反ではなく `git_check.warnings` に記録する。

## Consequences

- 親の client は、回収したら `stop` する。Skill の並列手順にも書いた。
- 既に残っているプロセスは、利用者が `herdr-cocla stop` か `hc kill` で止める。herdr-cocla は自動では消さない。
- upstream のない、または追跡 ref を更新しない push は、以前から検出できない。worker による upstream への push も、警告にとどまる。
