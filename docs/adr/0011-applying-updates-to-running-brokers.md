# ADR-0011 動いている broker に更新を反映する

- Status: Accepted
- Date: 2026-12-27
- Decision owners: herdr-cocla maintainers

## Context

herdr-cocla のコマンドは毎回新しいプロセスで動くので、入れ直せばすぐ新しいコードになる。ただし broker は長く動き続け、起動したときのコードのままになる。delegate は broker から新しいプロセスとして呼ばれるので新しくなるが、broker 自身の処理（自動終了など）は古いまま残る。これまでは、キューごとに `broker-restart` を手で実行する必要があった。オーナーの依頼は、すでに使っているセッションに再起動なしで更新を反映すること（2026-12-27）。

## Decision

- broker は 30 秒ごとの確認（ADR-0010）で、入っている版（`importlib.metadata.version`）を、起動時に binding へ記録した版と比べる。
  - 違えば、ジョブの合間に止まる。delegate は同期なので、確認の時点で動いているジョブはない。
  - binding に `state: restarting`、`stop_reason: upgraded` を書き、lock を放してから、同じ端末で同じ引数のまま `os.execv` で自分を起動し直す。
  - 入れ直しの途中で版を読めないとき（venv の作り直しなど）や、ソースの checkout（版なし）では何もしない。
- `wait` は、binding が `restarting` で 60 秒以内のものを `broker_dead` にしない。
- `broker-restart --all`: `~/herdr-cocla-reviews` の各キューについて、動いている broker を順に `broker-restart` する。
  - 対象のターゲットはセッション名の末尾から決める。
  - repo が無いキューは再起動せず、`stop` を案内する。止まっている broker は起動しない。

## Consequences

- 0.5.0 より前に起動した broker は、この確認を持たないので、一度だけ `broker-restart`（`--all` でよい）が要る。
- 入れ直しから反映まで、最大 30 秒と、実行中のジョブが終わるまでかかる。
- exec に失敗すると broker は終わる。待っている `wait` は `broker_dead` を返し、次の `submit` が broker を起動し直す。
- worker（Claude Code・Codex・Muse Code）自体はエージェントのプロセスなので、herdr-cocla の更新では入れ替わらない。worker へのプロンプトは毎回 delegate が作るので、新しい内容がそのまま届く。
