# zentei

判断ごとに「依拠した前提」を記録し、前提が崩れたときに、見直しが要る判断を引けるようにするツールです。

記録は人が手で書きません。コーディングエージェントとの会話と、既存の意思決定ドキュメントから抜き出します。

記録の形は [docs/01_Data_Model_Decision.md](docs/01_Data_Model_Decision.md)、抜き出し方は [docs/02_Extraction_Decision.md](docs/02_Extraction_Decision.md) にあります。会話の履歴から抜き出す部分は、まだありません。

## インストール

Python 3.14 以上と [uv](https://docs.astral.sh/uv/) が要ります。版は [リリース](https://github.com/yh-catalysis/zentei/releases) から選びます。

```bash
uv tool install git+https://github.com/yh-catalysis/zentei@v0.1.0
```

次の機能は、外部のコマンドを使います。

- `recheck`、`harvest`、`leakcheck`（`--no-model` を付けないとき）: [Claude Code](https://claude.com/claude-code) の `claude` コマンド
- `leakcheck`: 書き込み先が公開リポジトリかどうかと、非公開リポジトリの名前を調べるための、ログイン済みの [GitHub CLI](https://cli.github.com/)（`gh`）

## 使い方

```bash
zentei apply events.json      # イベントを検証して取り込む
zentei list                   # 前提と判断の一覧
zentei impact pre_some-fact   # この前提が崩れたら、どの判断の見直しが要るか
zentei check pre_some-fact broken --evidence "…"
zentei recheck                # 確かめた日が古い外の事実を、Web で調べ直して記録する
zentei leakcheck body.md      # 公開リポジトリに出す文章から、非公開の情報を見つける
zentei find 言葉 …            # 言葉を含む前提と判断を、リポジトリをまたいで探す
zentei context                # エージェントに読ませる、作業中のリポジトリの要約
```

`leakcheck --hook` は Claude Code の PreToolUse フックとして使えます。公開リポジトリへのコミット、push、PR・Issue の作成・編集・コメントを調べます。非公開リポジトリの名前、別のリポジトリの記録、手元のパスなどが一致したら、止めて理由を Claude に返します。モデルだけが挙げた箇所は誤りもありうるので、1回目は止めて理由を Claude に返し、書き直すかこのまま出すかを利用者に尋ねさせます。同じ文章を1時間以内にもう一度出そうとしたときは、Claude ではなく利用者に、このまま公開してよいかを確認画面で尋ねます。確認画面に出す理由は Claude には届かないので、先に Claude に返しています。

```json
{ "matcher": "Bash", "hooks": [ { "type": "command", "command": "zentei leakcheck --hook", "timeout": 120 } ] }
```

記録は `~/.local/share/zentei`（`ZENTEI_DATA` で変更可）の `events/<マシン名>/` に追記されます。マシンごとにファイルが分かれるので、このディレクトリを git で同期すれば、複数のマシンの記録を衝突させずに合わせられます。フックの設定はマシンごとなので、使うマシンそれぞれに入れます。

## 前提の線引き

前提は、判断の外にあって、変わったら判断を見直すべき事柄だけにします。`zentei context` は、この要点をエージェントに毎回伝えます。エージェントのメモリはマシンやディレクトリごとに分かれるので、どのリポジトリ、どのマシンで記録しても同じ線引きになるようにするためです。

前提にしないもの:

- 判断の言い換えや、判断そのもの
- その判断自身の設計の理由（「1回の利用は短いので、切れたらやり直せば足りる」）
- 判断や却下した案から当然に出てくる帰結や現象（「名前に項目を足すと長くなる」）
- どうするかがアプリや用途で変わる選択を、一般的な事実のように書いたもの

前提にするもの:

- 外の世界の事実、測った値、自分の側の状況、方針、将来の見込み
- 今ある実装や設定で、別の判断がその上に立っているもの（「ユーザーの ID はランダムな UUID である」を、ID をハッシュ化しない判断の前提にする）。別の変更で実装が変わったら、その判断の見直しが要るからです

書き方:

- 文だけで何の話か分かるように書きます。アプリ名、対象、何の数字かを省きません。「所有者」「ユーザー」のように複数の人を指しうる語は、誰かが分かるように書きます
- AI や人の振る舞いの見込みは、言い切らず「〜することがある」と書きます
- 一般の仕様と、対象の状況は別の前提に分けます。仕様は変わらず状況だけが変わったときに、どちらが変わったかが分かるようにするためです
- 今の事実と食い違って見えても、文が曖昧なだけなら「崩れた」とせず、取り下げて具体的な文に書き直します。崩れたと記録すると、変える必要のない判断が見直しの対象に挙がるからです

## 開発

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

## ライセンス

MIT
