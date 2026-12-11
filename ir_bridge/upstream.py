"""upstream: 本体の API（:8099）とつながっているか（status.json の upstream_ok）を決める。

契約は `~/app/API_CONTRACT.md`:
  §6-3 `upstream_ok`（bool）: `false` かつ稼働中のときだけ、本体の管理画面がカードに「本体APIに接続できていません」を
    出し、ステータス欄のアドオンの行も緑の「稼働中」ではなく琥珀にする。`true`・キー無しは何も出さない。
    ★意味は「本体の API とつながっているか」で、WTY に届くかではない（WTY は本体が別の行で出す）。
    確かめ方はアドオンに任せる。**一度の失敗で false にしないこと**。
  §6-3 `upstream_last_ok_at`（非空 str・ISO8601）: `upstream_ok` が false のときだけ「最終接続」として出る。
    **ハートビートとして扱わない**。毎分書き換える必要は無い。
  §3 `GET /health`: 軽い（件数を数えるだけ）・定期的に叩いてよい（目安60秒に1回）。**200 は本体の API の
    プロセスが応答したことだけ**を示す（本文の scenes・lights・auth は判定に使わない）。本体の更新・設定の
    再取得・Bridge の再起動などの間は数秒〜数分拒否されうる。`/api/health?probe=1`・`/api/discover-probe` は
    錠を握るので定期的に叩かない。

■ 決め方（2026-12-11・人間の決定）
  - 材料は2つ: 60秒ごとの `GET /health`（3秒で切る）と、赤外線を受けたときの発火の結果。
    発火は **応答が返らなかった（接続できない）ときだけ失敗**に数える。HTTP の失敗（404・400・502 …）は
    API が応答しているので「つながっていない」ではない——ただし `/health` 以外の応答を「つながった」の
    証拠にもしない（502 は WTY 側の失敗で、ここで true にする理由にならない）＝**どちらにも数えない**。
    発火が成功したら「つながった」に数える。
  - **2回続けて失敗したら false**、**1回成功したら true**。本体の再起動・更新の短い停止（数秒〜十数秒）で
    黄色にしないため。60秒ごとの確かめなので、黄色になるのは止まってから概ね 60〜120 秒後。
  - **確かめがつくまで（起動してから最初の成功か、2回続けた失敗まで）キーを書かない**。起動直後に
    「つながっていない」とも「つながっている」とも言わない。
  - `upstream_last_ok_at` は **false の間だけ**書き、値は**最後に成功した時刻に固定**する（このプロセスで
    一度も成功していなければ書かない）。true の間は書かない。
    ⇒ status.json の中身が変わるのは**切り替わったときだけ**＝SD への書き込みは切り替わりのときだけ増える。
  - ログ: false に変わったとき WARNING を1行（永続ログ）。true に戻ったとき INFO を1行。
    1回だけの失敗は INFO にも出さない（本体の短い停止は平常の出来事）。
"""
import logging
import threading
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# false にするまでに続けて失敗する回数（一度の失敗で false にしない・§6-3）。
FAIL_THRESHOLD = 2


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class UpstreamState:
    """本体の API とつながっているか。確かめの結果を record() で受け、status.json のキーを返す。

    受信の実行スレッド（CommandFirer）と常駐ループ（main）の両方から呼ばれるのでロックで守る。
    """

    def __init__(self, now=_now_iso):
        self._lock = threading.Lock()
        self._now = now
        self._ok: bool | None = None  # None＝まだ確かめがついていない（キーを書かない）
        self._fails = 0
        self._last_ok_at: str | None = None

    def record(self, ok: bool, source: str = "") -> None:
        """1回の確かめの結果を入れる。source はログ用（"/health" ・"発火"）。"""
        with self._lock:
            before = self._ok
            if ok:
                self._fails = 0
                self._last_ok_at = self._now()
                self._ok = True
            else:
                self._fails += 1
                if self._fails >= FAIL_THRESHOLD:
                    self._ok = False
            after = self._ok
            fails = self._fails
            last_ok_at = self._last_ok_at
        if after is False and before is not False:
            logger.warning(
                "本体の API（:8099）に接続できない（%d 回続けて失敗・最後は %s）— 最終接続 %s",
                fails,
                source or "確かめ",
                last_ok_at or "このプロセスでは無し",
            )
        elif after is True and before is False:
            logger.info("本体の API（:8099）に接続できるようになった（%s）", source or "確かめ")

    def status_fields(self) -> dict:
        """status.json に足すキー。確かめがつく前は空。true なら upstream_ok だけ。false なら最終接続も。"""
        with self._lock:
            if self._ok is None:
                return {}
            if self._ok:
                return {"upstream_ok": True}
            fields = {"upstream_ok": False}
            if self._last_ok_at:
                fields["upstream_last_ok_at"] = self._last_ok_at
            return fields
