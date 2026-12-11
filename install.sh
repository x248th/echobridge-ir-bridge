#!/usr/bin/env bash
# echobridge-addon-install-contract: 2
# EchoBridge IR Bridge インストーラ（冪等・再実行安全）。
# data/準備・systemd unitを実パスに置換して配置・sudoers配置・enable/startまで行う。
# 構成はMatter版 install.sh の踏襲（npm ci の工程は不要＝標準ライブラリのみで動くため落とした）。
set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
# ■ 契約2（2026-12-09・2行目の宣言と対。本体の新しい導入ヘルパーはこの行が無い install.sh を拒む。
#   matter-bridge の install.sh〔e92176f〕と同じ取り決め）
# 本体の新しい導入ヘルパーは、root 専有の作業場所（/var/tmp の 0700）から install.sh を実行し、
# root の作業が全部終わってから最終の置き場所へ移して本体ユーザーに渡し、そのあとで起動する。
#   ECHOBRIDGE_ADDON_DIR         最終の置き場所（unit に書くパス・data/status.json の基準）。
#                                既定は $REPO_DIR＝旧ヘルパー（最終の置き場所で直接実行）と同じ動き。
#   ECHOBRIDGE_ADDON_DEFER_START 1 なら unit・sudoers・daemon-reload・enable までで止め、起動しない
#                                （起動はヘルパーが移してから行う）。既定 0＝今までどおり起動して確かめる。
# data/ は実行した場所（$REPO_DIR）に作る＝木と一緒に最終の置き場所へ移る。
# ★値の検査は、何かを変える前（下の mktemp より前）に行う。
ADDON_DIR="${ECHOBRIDGE_ADDON_DIR:-$REPO_DIR}"
DEFER_START="${ECHOBRIDGE_ADDON_DEFER_START:-0}"
case "$ADDON_DIR" in
    /*) ;;
    *) echo "!! ECHOBRIDGE_ADDON_DIR は絶対パスで渡すこと: $ADDON_DIR" >&2; exit 2 ;;
esac
# unit へは sed で埋める（区切りは |）。sed の置換文字列で意味を持つ & と \、区切りの |、改行は受け付けない。
if [[ "$ADDON_DIR" == *[\|\&\\]* || "$ADDON_DIR" == *$'\n'* ]]; then
    echo "!! ECHOBRIDGE_ADDON_DIR に使えない文字（| & \\ 改行）が入っている: $ADDON_DIR" >&2
    exit 2
fi
case "$DEFER_START" in
    0|1) ;;
    *) echo "!! ECHOBRIDGE_ADDON_DEFER_START は 0 か 1: $DEFER_START" >&2; exit 2 ;;
esac
# 別の場所から実行して、ここで起動まですると、unit は最終の置き場所を指すのに中身はまだ無い。
if [ "$ADDON_DIR" != "$REPO_DIR" ] && [ "$DEFER_START" != "1" ]; then
    echo "!! ECHOBRIDGE_ADDON_DIR（$ADDON_DIR）が実行した場所（$REPO_DIR）と違うときは、ECHOBRIDGE_ADDON_DEFER_START=1 で呼ぶこと（移す前に起動しない）。" >&2
    exit 2
fi
USER_NAME="$(id -un)"
# アドオンid。**ディレクトリ名（~/addons/<id>）・unit名の茎・status.json の service キーの
# 3者がこの文字列で完全一致していなければならない。** 本体は
#   - unit名を ADDON_SERVICE_WHITELIST（実測 {"hap-bridge", "matter-bridge"}）に照合し、
#   - _purge_all_addons() と api_addon_catalog_install() では**ディレクトリ名をそのまま**照合する。
# M1で独自形 echobridge-addon-ir-bridge を作って外した（DEV_LOG 2026-08-14 M1-C）。
# 既存2アドオン（hap-bridge / matter-bridge）と同じ短名が正しい形である。
ADDON_ID="ir-bridge"
SERVICE_NAME="$ADDON_ID"
UNIT_SRC="$REPO_DIR/systemd/$SERVICE_NAME.service"
UNIT_DST="/etc/systemd/system/$SERVICE_NAME.service"
# 一時ファイルは mktemp で作る（W19-19）。このスクリプトは root で走り、`$$` は予測できる
# ＝同名のシンボリックリンクを先に置かれると root 権限の書き込みを別の場所へ向けられる
# （カーネルの protected_symlinks 任せにしない。同じスクリプトの STARTUP_MARKER は
# 最初から mktemp を使っていて、ここだけ古い形が残っていた）。
UNIT_TMP="$(mktemp "${TMPDIR:-/tmp}/$SERVICE_NAME.service.XXXXXX")"
# sudoers: 本体WebUIがアドオンを起動/停止/再起動するための最小権限（手動visudo工程を廃止）。
# ★ファイル名だけは echobridge-addon-<id> のフル形にする（matter/hap の実物と同じ:
#   unit=matter-bridge.service に対し /etc/sudoers.d/echobridge-addon-matter-bridge）。
#   /etc/sudoers.d は他用途のファイルと同居する共有ディレクトリで、素の "ir-bridge" では
#   どの製品のものか分からず、本体側の一括撤去がプレフィクスで拾う場合にも漏れるため。
#   **許可対象のコマンドに書くのは unit名（$SERVICE_NAME）** で、ここが本体の呼び方と一致する。
SUDOERS_DST="/etc/sudoers.d/echobridge-addon-$ADDON_ID"
SUDOERS_TMP="$(mktemp "${TMPDIR:-/tmp}/echobridge-addon-$ADDON_ID.XXXXXX")"
# どの経路で抜けても一時ファイルを残さない（上の2つは中断時にも消える）。
trap 'rm -f "$UNIT_TMP" "$SUDOERS_TMP"' EXIT
# 想定していない失敗（set -e で止まるもの）でも、理由を**最後の1行**に出す（v0.4.0）。
# 新しい導入ヘルパーは、失敗のとき出力の末尾8行（うち最後の3行はヘルパー自身）だけを error.log に入れる
# ＝install.sh の行は**最後の5行まで**しか残らない（API_CONTRACT.md §6-4「install.sh の出力の行き先」）。
# -E（上の set）で関数の中の失敗でも出る。出すのは行番号とコマンドの字面だけ（秘密は載らない）。
trap 'echo "!! install.sh の ${LINENO} 行目で失敗して止まった: ${BASH_COMMAND}" >&2' ERR
SYSTEMCTL="$(command -v systemctl)"
PYTHON_BIN="$(command -v python3 || true)"
STATUS_JSON="$ADDON_DIR/data/status.json"
# 起動確認のタイムアウト（秒）。Matter版と同じ90秒（実測は1秒未満だが、値を揃えて驚きを減らす）。
# 環境変数で上書き可（検証用）。
STARTUP_TIMEOUT="${IR_BRIDGE_STARTUP_TIMEOUT:-90}"

# ~/addon-data/ir-bridge/（settings.json・learned.json の置き場所。アンインストールしても残る）を用意する。
# API_CONTRACT.md §6-1: 作成と所有者は install.sh の責務（本体は作らない）。
#   親 ~/addon-data/ は他のアドオンと共有する。**無いときだけ**作ってユーザへ渡し、在れば触らない。
#   子 ~/addon-data/ir-bridge/ もユーザ所有。**中身には触れない**（学習したIRコードが入っている・
#   再インストールで引き継ぐ）。
# ★~/addon-data は本体ユーザーが書ける場所なので、root のまま mkdir・chown を撃つと、本体ユーザーが
#   置いたシンボリックリンクを辿って任意のパスを本体ユーザーの持ち物にされうる（2026-12-09）。そこで
#   (1) 親・子がリンクなら何もせずに止め、(2) 作るのは本体ユーザーの権限で行う（as_user。辿っても
#   本体ユーザーが元々変えられる物しか変わらない）。(3) root でしかできないのは「所有者が本体ユーザーで
#   ない子を本体ユーザーへ直す」だけで、それは fix_child_owner がリンクを辿らない形で行う。
# 子は最後に必ず「本体ユーザー:本体ユーザーのグループ 700」にそろえる（v0.4.0・R-8 の ir 側・matter と揃える）。
#   中のファイルはアドオンがすべて 600 で書く（status.write_bytes_atomic）。古い版が root で作った子は
#   group が root・755 のまま残っていた（⑦機の実物）。そろえるのは本体ユーザーとして（持ち主は自分の属する
#   グループへ変えられる）。親 ~/addon-data は §6-1 の「在れば触らない」のまま。
as_user() {
    local user="$1"
    shift
    if [ "$(id -u)" -eq 0 ]; then
        runuser -u "$user" -- "$@"
    else
        "$@" # root でない＝本体ユーザーが自分で実行している（runuser は root 専用）
    fi
}

# 所有者が本体ユーザーでない子を、root で本体ユーザーへ直す。★リンクを辿らない:
#   親へ cd -P で入り、入った先が本当に <ホーム>/addon-data であることを確かめてから、子をその場からの
#   相対名で chown -h する。cd したあとで親をリンクへすり替えられても、cwd は元の親のまま。
#   子がリンクへすり替えられても、chown -h はリンクそのものしか変えない。中身へは降りない（-R を付けない）。
fix_child_owner() {
    local user="$1" home="$2" home_phys
    home_phys="$(cd -P -- "$home" && pwd)"
    (
        cd -P -- "$home_phys/addon-data"
        if [ "$(pwd)" != "$home_phys/addon-data" ] || [ -L "$ADDON_ID" ] || [ ! -d "$ADDON_ID" ]; then
            echo "!! $home_phys/addon-data/$ADDON_ID が途中でリンク等に差し替えられた。所有者は直さずに止める。" >&2
            exit 1
        fi
        chown -h "$user:$user" -- "$ADDON_ID"
    )
}

prepare_addon_data() {
    local user="$1" home="$2"
    local root="$home/addon-data"
    local dir="$root/$ADDON_ID"
    local p owner group mode
    for p in "$root" "$dir"; do
        if [ -L "$p" ]; then
            echo "!! シンボリックリンクになっているので、何も変えずに止める: $p" >&2
            echo "!! リンクを取り除いて本体ユーザー（$user）のディレクトリにしてから、もう一度 install.sh を実行すること。" >&2
            return 1
        fi
    done
    if [ ! -d "$root" ]; then
        as_user "$user" mkdir -p "$root"
        echo "==> 作成: $root（所有者 $user）"
    fi
    if [ ! -d "$dir" ]; then
        as_user "$user" mkdir -m 700 "$dir"
        echo "==> 作成: $dir"
    else
        # ★中身には触れない（学習コード）。変えるのは子そのものの所有者・group・mode だけ。
        owner="$(stat -c %U "$dir" 2>/dev/null || echo "")"
        if [ "$owner" != "$user" ]; then
            fix_child_owner "$user" "$home"
            # set -e なので、ここまで来れば chown は成功している（§24: 起きた事だけを書く）。
            echo "==> 所有者を ${owner:-不明} から $user に直した: $dir（中身は変えていない）"
        else
            group="$(stat -c %G "$dir" 2>/dev/null || echo "")"
            if [ "$group" != "$user" ]; then
                as_user "$user" chown "$user:$user" "$dir"
                echo "==> group を ${group:-不明} から $user にそろえた: $dir（中身は変えていない）"
            fi
        fi
        mode="$(stat -c %a "$dir" 2>/dev/null || echo "")"
        if [ "$mode" != "700" ]; then
            as_user "$user" chmod 700 "$dir"
            echo "==> パーミッションをそろえた: $dir（${mode:-不明} → 700・中身は変えていない）"
        fi
    fi
    echo "==> 設定の置き場所: $dir（アンインストールしても残る）"
}

# 起動確認: data/status.json が「確認開始時刻より後に」書き直されるのを待つ。
# systemctl is-active 等の起動直後判定では、起動後に遅れてクラッシュする故障が確認をすり抜ける
# 偽陽性窓があり、rc=0でインストール成功扱い→クラッシュループ→status.json不在の半導入状態、
# という袋小路を生む（Matter版S1で実際に踏んだ）。
# アドオンは起動時に必ず status.json を書く（ir_bridge/main.py の初回書き出しは差分判定を通さない）
# ので、その新規書き込みを「プロセスが実際に立ち上がりきった」ことの実証に使う。
# 既存ファイル（前回導入時のもの）での誤検知を避けるため、restart より前に置いたマーカーと
# mtime を比較する（-nt＝マーカーより新しい）。
wait_for_started() {
    local status_path="$1" marker="$2" timeout="$3" waited=0
    echo "==> 起動確認: $status_path の新規書き込みを待つ（最大 ${timeout}秒）"
    while [ "$waited" -lt "$timeout" ]; do
        if [ -e "$status_path" ] && [ "$status_path" -nt "$marker" ]; then
            echo "==> 起動確認OK: ${waited}秒でアドオンが status.json を書き直した（起動完了）"
            return 0
        fi
        sleep 1
        waited=$((waited + 1))
    done
    # ★理由の行を最後に置く（v0.4.0）。導入ヘルパーは末尾の数行しか残さない（§6-4）ので、
    #   開発者向けの案内を後ろに置くと理由が押し出される。
    echo "!! ログを確認すること: journalctl -u $SERVICE_NAME -n 50 --no-pager ／ systemctl status $SERVICE_NAME ／ $ADDON_DIR/data/error_addon.log" >&2
    echo "!! アドオンが起動できていない（または起動直後にクラッシュした）可能性が高い。" >&2
    echo "!! 起動確認に失敗: ${timeout}秒以内に status.json が書き直されなかった。" >&2
    return 1
}

echo "==> REPO=$REPO_DIR ADDON_DIR=$ADDON_DIR DEFER_START=$DEFER_START USER=$USER_NAME PYTHON=$PYTHON_BIN"

# sudo で実行された場合、$USER_NAME は root になる（unitのUser=とsudoers対象がrootになり不正）。
# 実ユーザ(SUDO_USER)へ倒す＝「sudo ./install.sh」で正しい所有者が入る。
if [ "$USER_NAME" = "root" ] && [ -n "${SUDO_USER:-}" ]; then
    USER_NAME="$SUDO_USER"
    echo "==> sudo実行を検出: USER=$USER_NAME を対象にする"
fi

# 1. ランタイム確認（依存インストールは無い。外部パッケージを使わない設計＝CLAUDE.md §11）。
if [ -z "$PYTHON_BIN" ]; then
    echo "!! python3 が見つからない。" >&2
    exit 1
fi
# ★3.10 以上（3.9 ではない・W19-9）。実装は PEP 604 の `X | Y` 型表記を、**実行時に評価される
#   位置**（関数シグネチャの既定値・NamedTuple のクラス本体・モジュール直下の型別名）で使っており、
#   `from __future__ import annotations` では救えない。3.9 の機体では、このランタイム確認を
#   通過したうえで `python3 -m ir_bridge.main` が import 時に TypeError で落ち、
#   起動確認が 90秒待って失敗する＝顧客には原因の書かれていない「インストールに失敗しました」
#   だけが残る。ここで止めて理由を出す。
PY_VER="$("$PYTHON_BIN" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null || echo "不明")"
if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "!! Python 3.10 以上が必要（この機体は $PY_VER: $PYTHON_BIN）。" >&2
    echo "!! Raspberry Pi OS なら Bookworm 以降（Bullseye の 3.9 では動かない）。" >&2
    exit 1
fi
# root で走るときは、本体ユーザーの領域を本体ユーザーとして触る（as_user）ので runuser が要る。
if [ "$(id -u)" -eq 0 ] && ! command -v runuser >/dev/null; then
    echo "!! runuser が見つからない（util-linux）。本体ユーザーの領域を root のまま触らないために要る。" >&2
    exit 1
fi

# 2. data/（status.json・error_addon.log・将来のIRコードDBの置き場。gitignore済み）
mkdir -p "$REPO_DIR/data"
chown "$USER_NAME" "$REPO_DIR/data"
# error_addon.log の所有権と権限を揃える。
# systemd の StandardError=append: は mode を指定できず、systemd が新規作成すると root:root 644
# になる（status.json は 600 なので非対称になる）。unit側の ExecStartPre でも 600 を立てるが、
# そちらは User= 権限で走るため root所有の既存ファイルには chmod できない。ここ（root権限）で揃える。
touch "$REPO_DIR/data/error_addon.log"
chown "$USER_NAME" "$REPO_DIR/data/error_addon.log"
chmod 600 "$REPO_DIR/data/error_addon.log"

# 2b. ~/addon-data/ir-bridge/（settings.json・learned.json の置き場所。アンインストールしても残る）
#     やり方は上の prepare_addon_data。
#     ホームは $HOME ではなくパスワードDBから取る（sudo／ヘルパー経由では $HOME が root のことがある）。
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
if [ -z "$USER_HOME" ] || [ ! -d "$USER_HOME" ]; then
    echo "!! $USER_NAME のホームディレクトリが分からない（getent passwd）。" >&2
    exit 1
fi
CONFIG_DIR="$USER_HOME/addon-data/$ADDON_ID"
prepare_addon_data "$USER_NAME" "$USER_HOME"

# 3. unitテンプレートのプレースホルダを実パスに置換 → 配置
# ★出力は**行ってから**出す（CLAUDE.md §24「予定や試みを結果として書かない」。W19-18）。
#   この出力は顧客と本体の導入ヘルパーが読む。
# ★%REPO% は最終の置き場所（契約2）。実行した場所（作業場所かもしれない）は書かない。
#   %PYTHON% は install.sh を実行した環境の python3（作業場所の外の実行系なので、移しても変わらない）。
sed -e "s|%REPO%|$ADDON_DIR|g" -e "s|%USER%|$USER_NAME|g" -e "s|%PYTHON%|$PYTHON_BIN|g" "$UNIT_SRC" > "$UNIT_TMP"
# mktemp は 600 で作るので、配置時に権限と所有者を明示する（cp だと新規配置のとき 600 のまま置かれる）。
sudo install -m 0644 -o root -g root "$UNIT_TMP" "$UNIT_DST"
rm -f "$UNIT_TMP"
echo "==> systemd unit配置: $UNIT_DST"

# 4. sudoers 自動配置（本体WebUIのアドオン起動/停止/再起動をNOPASSWDで許可）
#    一時ファイルに生成 → visudo -c で構文検証 → 合格時のみ配置（検証失敗なら配置せず中断）。
#    絶対パスの systemctl・サービス名完全形（本体WebUIの呼び方に一致）・3動詞限定:
#      systemctl enable --now  ir-bridge.service
#      systemctl disable --now ir-bridge.service
#      systemctl restart       ir-bridge.service
#    ※本体のホワイトリストには W14（本体 commit 70e9cb1）で登録済み。本体WebUIのトグルがこれを撃つ。
# ★配置の結果は下の分岐で出す。ここは予定の形にする（W19-18）。
echo "==> sudoers を生成して visudo -c で検証する: $SUDOERS_DST"
cat > "$SUDOERS_TMP" <<SUDO
# EchoBridge 赤外線アドオン: 本体WebUIがアドオンを起動/停止/再起動するための最小権限。
# install.sh が visudo -c 検証を通してから配置する（手動 visudo 工程は不要）。
$USER_NAME ALL=(root) NOPASSWD: $SYSTEMCTL enable --now $SERVICE_NAME.service, $SYSTEMCTL disable --now $SERVICE_NAME.service, $SYSTEMCTL restart $SERVICE_NAME.service
SUDO
if sudo visudo -c -f "$SUDOERS_TMP" >/dev/null; then
    # install=cp相当＋権限を原子的に設定（sudoers.dは0440/root:root必須）。冪等（毎回上書き）。
    sudo install -m 0440 -o root -g root "$SUDOERS_TMP" "$SUDOERS_DST"
    rm -f "$SUDOERS_TMP"
    echo "==> sudoers配置: $SUDOERS_DST（visudo -c 合格）"
else
    rm -f "$SUDOERS_TMP"
    echo "!! sudoers構文検証(visudo -c)に失敗。配置せず中断する。" >&2
    exit 1
fi

# 5. 反映＋自動起動有効化（ここまでは常に行う）＋起動（DEFER_START=1 なら呼び出し側へ任せる）
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"

if [ "$DEFER_START" = "1" ]; then
    # 契約2: 起動は呼び出し側（本体の導入ヘルパー）が、最終の置き場所へ移してから行う。
    echo "==> 起動はしない（ECHOBRIDGE_ADDON_DEFER_START=1）: unit は $ADDON_DIR を指している。移してから起動すること"
    DONE_NOTE="インストールの準備まで完了（起動はしていない・呼び出し側が $ADDON_DIR へ移してから起動する）。"
else
    # 起動確認の基準時刻マーカーは restart より前に置く（これより新しい status.json だけを
    # 「今回の起動が書いたもの」と認める）。失敗時は exit 1＝呼び出し側の自動ロールバックが
    # 発火する側へ倒す（半導入状態の袋小路を構造的に消す）。
    STARTUP_MARKER="$(mktemp "${TMPDIR:-/tmp}/$SERVICE_NAME-startmark.XXXXXX")"
    sudo systemctl restart "$SERVICE_NAME"
    if ! wait_for_started "$STATUS_JSON" "$STARTUP_MARKER" "$STARTUP_TIMEOUT"; then
        rm -f "$STARTUP_MARKER"
        exit 1
    fi
    rm -f "$STARTUP_MARKER"
    DONE_NOTE="インストール完了。"
fi

cat <<EOF

==> $DONE_NOTE
    状態:     systemctl status $SERVICE_NAME
    ログ:     journalctl -u $SERVICE_NAME -f
    異常ログ: $ADDON_DIR/data/error_addon.log（WARNING以上のみ・1MB超で .old へ回す）
    設定:     $CONFIG_DIR（アンインストールしても残る）

    起動/停止は本体の管理画面（アドオンのカード）から行えます。
    設定画面: http://<この機体のアドレス>:8100/（同じネットワークの端末から開けます）
EOF
