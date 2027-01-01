# ADR-0013 ループのドライバ（herdr-cocla loop）

- Status: Accepted
- Date: 2026-12-27
- Decision owners: herdr-cocla maintainers

## Context

自律ループを LLM の会話の外で回したい。仕様は `~/handoffs/autoloop-spec-20261227.md`（オーナー依頼の叩き台）にある。

- LLM の仕事は、実装・レビュー・判断だけにする。
- 合否と停止は、スクリプトが決める。

## Decision

`herdr-cocla loop REPO --once` は、`REPO/.loop/queue.json` を 1 周だけ処理して終わる。

- systemd user timer で 5 分ごとに起動する。例は `docs/systemd/` にある。
- 常駐はしない。状態は .loop/state.json と git に持つ（0.7.3 から。下の「状態ファイル」）。
- `.loop/.lock` の flock で、2 周が重ならないようにする。
- ドライバは herdr-cocla の client として、CLI の `submit` / `wait` / `cancel` / `stop` を子プロセスで呼ぶ。broker 側には手を入れない。

1 周でやること:

- 動いているタスクの結果を `wait --timeout 0` で見て、次へ進める。
- `pr_open` のタスクは、`gh pr view` で状態を見る。
  - MERGED なら merged にする。
  - CLOSED なら blocked_owner にする。
- 空きがあれば todo のタスクに着手する。条件は次のとおり。
  - depends_on がすべて merged であること。
  - 実行中のタスクが `max_parallel` 未満であること。

1 タスクの流れ:

1. 着手するときに、次を確かめる。満たさなければ blocked_owner にする。
   - protect / allowed_paths がパスのパターンであること。文章は不可。
   - id が worktree 名として使えること。ブランチは `loop-ID` で、main や他人のブランチには push しない。ブランチ `loop-ID` が既にあるのに、このタスクが一度も走っていなければ止める。
   - targets と review が指定されていること。
   - spec が存在すること。
2. `git fetch` してから、`submit --mode implement --worktree loop-ID --base origin/<既定ブランチ> --no-wait` で targets の先頭に依頼する。
   - spec の本文（60 KB まで）をプロンプトに入れる。
3. `wait` には次を付ける。
   - `--protect`
   - `--allowed-paths`
   - `--keep-tests`
   - `--verify <task.verify>`
   - `--commit-message`

   これらの後処理は `wait` を呼んだドライバのプロセスの中で走る。だから verify はドライバ自身が worktree で実行する。worker の自己申告は使わない。
4. verify が通ると、その場で commit する。続けて review target に、読み取り専用のレビュー（`git diff origin/<base>...HEAD`）を依頼する。
   - 指摘には severity（P0〜P3）を付けるよう頼む。
   - P0 / P1 があれば、指摘を添えて同じ AI に新しい implement を送る。commit 済みなので worktree はきれいで、`--continue-from` は要らない。
5. レビューが通ったら、ブランチを `git push -u origin HEAD:refs/heads/loop-ID` し、`gh pr create` で PR を作る。**マージはしない。**
   - その後、使った worker を `stop` する。最後の一つには `--remove-worktree` を付ける。

失敗の扱い（ADR-0012 の `failure.cause` を使う）:

- verify / policy（protect 違反など）:
  - 同じ AI に、失敗の出力または違反の一覧を添えて差し戻す。
  - Git の検査を通っていれば `--continue-from` で、変更を残したまま続けさせる。
    作業ツリーがその job の検査のあとで変わっていて（遅れた書き込み、増えたファイルなど）`continue_mismatch` で断られたら、その変更は job のものと言えないので、作業ツリーを戻して指摘つきの新しい implement を送る。試行回数は増やさない（0.7.13）。以前は `failed` で止まっていた（ooxml-rs m1u5・m1u9）。worker の答えのディレクトリ `.herdr-cocla-<job>/`（timeout した job が残すことがある）は、`info/exclude` に入れて Git の検査から外す。
- rate_limit / trust_prompt / sandbox → targets の次の AI に回す。
  - Muse Code の「Review plugin hooks」ダイアログ（plugin の hook が新しいか変わったとき）は trust_prompt にしない。herdr-cocla が起動した worker の画面の末尾がこのダイアログなら Esc（Continue without trusting）で進める（0.7.16）。hook は承認しないので、その worker では動かず、承認の保存もしない（「Trust all and continue」は worker のディレクトリに限らず全 Muse セッションの承認を保存するため選ばない）。サインインや更新など他のダイアログはこれまでどおり trust_prompt でオーナーに回す。ooxml-rs の du7・du8・m2u3 はこの修正を入れる前の 0.7.15 で止まっていた。
  - Codex の「Hooks need review」ダイアログも同じ扱いにする（0.7.17）。Esc（Continue without trusting）で進め、hook はその worker では動かない。ディレクトリの信頼確認は起動時の `-c projects=...` で出ないので、Codex の trust_prompt はこのダイアログだった（ooxml-rs du13 の review が 3 回止まった）。
- broker が死んで依頼を取り下げられなかったとき（ジョブが走ったかもしれない）は、二重実行を避けて blocked_owner にする。submit の応答が読めなかったときも同じ。
- その他の retryable → 同じ AI でやり直す。
  - その前に、worktree を `git reset --hard` と `git clean -fd` で戻す。この worktree はループ専用。そのフォルダが独立した worktree でなければ（親のチェックアウトを巻き込むので）戻さずに failed にする。
  - 戻す前に、このタスクで使った worker をすべて `stop` する（0.7.5）。timeout や送達不明（interrupted_unknown）の worker は、まだ worktree に書いていることがあるため。止めるのは targets と review のすべて（targets_used だけでは、todo に戻したタスクや送信結果が不明な投入の worker が漏れる）。止められなければ戻さず、試行に数えずに次の周へ回し、1 時間続いたらオーナーに 1 度知らせる。このため戻すたびに worker は新しく起動し、会話は引き継がない。
  - 送達が不明（interrupted_unknown。hc の再起動など）なら、すぐには再試行しない（0.7.6）。worker が依頼を受け取って作業を続けていることがあるため。最長 2 時間、毎周 `job recover` と `job get` でその job を見て、遅れて届いた result.json が completed で Git チェックも通れば、その job から `--continue-from` で同じ worker に仕上げを頼む（verify・commit は通常どおり wait で行う）。届かなければ、通常の timeout として（worker を止めてから戻し）再試行する。
- 同じ AI で同じ cause が 3 回続いたら、次の AI に回す。
- targets を使い切るか、implement が 8 回になったら failed にする。
- needs_input は blocked_owner にし、worker の質問を owner-inbox に書く。
- retryable でない失敗は failed にする。
- failed と blocked_owner のタスクは、次のように扱う。
  - worker は止める。
  - worktree は調べられるように残す。
  - `.loop/owner-inbox.md` に追記する。
  - `HERDR_LOOP_NOTIFY` を通知する。
- 再開するときは、オーナーが state を todo に戻す。`run` は消さない（消すと、残っている `loop-<id>` ブランチを知らないものとして `blocked_owner` にする。消してしまったら `"run": {"resume": true}` を足せば、そのブランチから続ける）。前の pass が始めたバックグラウンドの wait（verify・commit）がまだ動いていれば、それが終わるまで着手しない（0.7.15）。再開すると作業ツリーはブランチの状態に戻るので、残したい途中の変更は先に `loop-<id>` に commit しておく。

停止条件:

- `.loop/STOP` または `~/handoffs/STOP` があれば、新しい投入をしない。結果の回収と PR の確認は続ける。
- 1 時間あたりの投入数を上限（`max_per_hour`、既定 12）までにする。implement とレビューの両方を数える。
- 連続して 5 タスクが failed になったら、state.json に `halted` を書いて止め、通知する。オーナーがこのキーを消すと再開する。

## 仕様との違い・補ったところ

- 仕様の「wait --json を待つ」は、常駐しない `--once` とは両立しない。そこで毎周 `wait --timeout 0` で状態を見る。待っている依頼の ID などは、state.json の `run` に持つ。
- 仕様の状態 verified / reviewed は、同じ周のうちに次へ進むので保存しない。保存する状態は次のとおり。
  - todo
  - running（implement の結果待ち）
  - reviewing
  - pr_open
  - merged
  - blocked_owner
  - failed
- 通知のうち hc label はやめた。systemd から動くドライバには自分の端末がない。通知は `HERDR_LOOP_NOTIFY`（コマンドの最後の引数にメッセージ）と owner-inbox で行う。
- 状態ファイル（0.7.3）: queue.json はオーナーが書く定義だけで、ドライバは書かない。進み具合（タスクごとの `state` `attempts` `history` `run` `reason` `pr` と、`consecutive_failed` `halted`）は `.loop/state.json` に書き、`.git/info/exclude` に入れる。queue.json を Git で追跡していても、マージした変更を `pull --ff-only` で取り込むときにぶつからないようにするため。state.json にあるタスクは、その値が queue.json の同じ項目より優先する。state.json がまだなければ、queue.json にある状態を初回に移す（0.7.2 以前との互換）。保存のたびに state.json を読み直し、この周で変えたタスクと `consecutive_failed` / `halted` だけを書き戻すので、周の途中のオーナーの編集は残る。id のないタスクは状態を持てないので飛ばす（`--check` が報告する）。worktree は origin のブランチから作るので、作業中のチェックアウトが汚れていても構わない。
- verify の PATH: timer の PATH は細い。次の二つで対応する。
  - queue.json（全体）とタスクに `env` を書ける。`$VAR` と `${VAR}` を展開する。例: `{"PATH": "$HOME/.cargo/bin:$PATH"}`。
  - 例の unit は、ログインシェル（`bash -lc`）で起動する。
- Rust のテストはソースの中（`#[cfg(test)]`）にあるので、パスの protect では守れない。そこでドライバは常に `--keep-tests` を付け、変更した `.rs` で `#[test]` の数が減ったら policy 違反にする。

  関数の中身の書き換えは見ない。これはレビューに任せる（ADR-0012 の限界と同じ）。
- protect の意味（オーナー側の解釈）: 既存の追跡ファイルを変更・削除したら違反で、新規ファイルは可。ADR-0012 の `--protect` がこの意味なので、文章で書く必要はない。`crates/*/tests/**` のように書けばよい。

- 届かなかったジョブ（0.7.9）: busy・not_ready・trust_prompt は worker がタスクを受け取っていないので試行回数に数えず、`run.not_delivered` に数える。1 回の実行で 8 回になるか、全ターゲットが受け取らずに終わったら、`failed` ではなくオーナーに回す（`blocked_owner`）。worker 自身の result が付いた失敗は届いているので数える。新しく起動した worker に hc が何も打てなかったとき（`hc send` が `unavailable` で、ヒントが "nothing was typed"。起動中や起動時のダイアログ）は、ジョブを `not_sent` / `not_ready` にし、broker の再試行に任せる。同じ `unavailable` でも core の再起動は打ったあとのことがあるので、これまでどおり配送不明（`interrupted_unknown`）とする。以前は running のまま `interrupted_unknown` になり、レビューが毎回タイムアウトしていた（ooxml-rs f700）。
- マージ先の確認（0.7.10）: PR が `merged` になるのは、マージ先（baseRefName）がタスクの base のときだけ。積み上げ PR を別のブランチにマージすると、依存タスクがその変更を含まない base から始まってしまう（ooxml-rs m1u3 / #708）。別のブランチにマージされた PR は `blocked_owner` にし、変更が base に入った時点でオーナーが `merged` にする。

## Consequences

- verify を周から切り離す（0.7.12）: 以前は implement の wait（verify とコミットを含む）を周の中で同期実行していた。verify が heavy.sh の順番待ちで 40 分以上かかると、oneshot の周が終わらず、timer が次の周を起こさないので、ループ全体が止まった（ooxml-rs、2026-12-28）。今は wait を detach した子プロセスで動かし、結果を `.loop/.wait-<id>-<request>.json` に書かせる。次の周はそのファイルを読むだけで、子が動いている間はそのタスクを飛ばす。systemd の配下では、周の終了と一緒に子が止められないよう `systemd-run --user --scope` で別の scope に移す。結果にはリクエスト ID を入れ、今のリクエストのものだけを読む（タスクが途中で戻されても、古い子の結果を取り違えない）。systemd 254 以降は引数の `$` を展開するので `--expand-environment=no` を付ける。子が結果を書かずに死んだら、これまでの「wait の答えがない」と同じく blocked_owner にし、子の出力（`.wait-<id>-<request>.json.log`）の末尾を理由に添える。/proc のない OS では、PID が生きている間（最長 wait の上限まで）を実行中とみなす。結果を拾うのは早くて次の周なので、回収は最大 2 周（約 10 分）遅れる。
- 1 周は数秒で終わる。複数のタスクの verify が並行して走ることがあるが、重いコマンドの直列化は heavy.sh などリポジトリ側の仕組みに任せる。
- 結果の回収は最大 5 分（implement は最大 10 分）遅れる。
- ドライバはマージしない。
