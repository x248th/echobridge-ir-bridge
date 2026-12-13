"""client: 本体API(:8099)のシーン発火と、それを受信ループから切り離すワーカー。

契約は `~/app/API_CONTRACT.md`（本体の実装コードは読まない）:
- すべて GET。`GET /api/scene/{key}` でシーンを発火し、成功は `{"ok": true, "scene": key}`。
  `{key}` は URLエンコード可。存在しない key は 404。機器側エラーは 502。
- `GET /api/light/{instance}/brightness/{value}`。`value` は 0-100 で、**0 は消灯**。
  範囲外は 400・存在しない instance は 404・機器エラーは 502。
- `GET /api/light/{instance}/on`・`/off`。ON/OFF だけを送る（ON/OFF 型の照明に使う・下）。
- **同一機体（localhost）からの接続は認証の検査自体を行わない**＝トークン不要。
- ECHONET を伴う操作はプロセス内で直列化されるため、応答が遅れることがある。

■ 照明の送り方は、送る直前に型を聞いて決める（set_light・2026-12-14）
- 調光型（`dimmable: true`）: 0-100 を一律 `brightness/{value}` へ流す。`/on` は使わない——
  消灯前の輝度で点くので（契約 §3）、「100%」のボタンが 100% にならない。
- ON/OFF 型（`dimmable: false`）: 0 は `/off`、1-100 は `/on`。`brightness` は機器が断る
  （⑦機の実測: 0・30・100 とも 502）。
**コードの割り当ては型によらず同じ**（codes.py。宛先も輝度も1つの規則で表す）。分けるのは送り方だけ。
型は押されるたびに `GET /api/lights` で聞き、**覚えない**（CLAUDE.md §17）。聞けない・一覧に無い・
形がおかしいときは `brightness` を送る＝調光型は聞けなくても動き、無い照明は本体が 404 を返す。
※`/api/lights` が機器への問い合わせや直列化（契約 §2）に巻き込まれないことは**契約に書かれていない**。
  ⑦機の実測では、`/api/states`（2秒あまり）の最中に聞いても9回とも 0.003 秒未満だった。

本体URLは環境変数 `ECHOBRIDGE_URL`（既定 `http://127.0.0.1:8099`）。ハードコード禁止
（CLAUDE.md §4）。別機体構成では unit の EnvironmentFile=data/env で上書きする。
（本体のトークン認証が OFF のときだけ成立する。下の「鍵を持たない設計」）

■ 鍵（?key=）を持たない設計
本クライアントはトークンを読まず、URL に ?key= を付けない（HAP版・Matter版の
ECHOBRIDGE_TOKEN に相当する口が無い）。その結果、本体への到達は localhost 免除に
**完全に依存している**。ECHOBRIDGE_URL がループバック以外（LAN のアドレス・別機体）を
指し、かつ本体のトークン認証が ON だと、全リクエストが 401 になる。
401 は 404・502・接続不可と同じく CommandFirer が WARNING に出すだけでプロセスは落ちない
＝赤外線を押しても何も起きず、data/error_addon.log に行が溜まるだけの状態になる。
get_scenes / get_lights（設定UIの一覧取得）も同じく ClientError になる。

■ 本体の API とつながっているか（upstream.py・2026-12-11）
`health()` が `GET /health` を短い時間切れで1回叩き、**200 が返ったかだけ**を返す（本文は読まない・§3）。
発火の結果も同じ状態へ入れる: 成功＝つながった／応答が返らなかった（`ClientError.connected` が False）
＝失敗。HTTP の失敗（404・502 …）はどちらにも数えない（理由は upstream.py 冒頭）。
"""
import http.client
import json
import logging
import os
import queue
import threading
import urllib.error
import urllib.parse
import urllib.request

from .codes import LightTarget, SceneTarget
from .warnlimit import WarnLimiter, stamp, suffix

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8099"
# 本体はECHONET操作を直列化するため応答が遅れうる。受信スレッドは別なので長めでよい。
DEFAULT_TIMEOUT_SEC = 10.0
# `GET /health` の時間切れ。件数を数えるだけの軽い EP（§3）で、止まっている間は接続がすぐ拒否される。
# 常駐ループ（メインスレッド）から叩くので、詰まっても短く切る。
HEALTH_TIMEOUT_SEC = 3.0
# 照明の型を聞く `GET /api/lights` の時間切れ（set_light）。超えたら聞くのをやめて送る。
LIGHTS_TIMEOUT_SEC = 3.0


class ClientError(Exception):
    """本体API呼び出しの失敗。status はHTTPステータス（接続失敗等では None）。

    ログ文面を宛先の種類ごとに書き分けたい（404が「未知のシーン」なのか
    「未知の instance」なのか）ので、**文字列ではなくコードで分岐できる**ようにする。
    契約 §4 も「error の文字列内容は契約ではない。分岐にはステータスコードを使う」。
    """

    def __init__(self, message: str, status: int | None = None, connected: bool = True):
        super().__init__(message)
        self.status = status
        # 本体の API から応答が返らなかった（接続できない・時間切れ・壊れた応答）なら False。
        # upstream_ok の材料（upstream.py）。HTTP の失敗・JSON の中身の誤りは「応答は返った」。
        self.connected = connected
        # ON/OFF 型の照明へ送って失敗したときの、送ろうとした動作（"ON"／"OFF"）。ログ用。
        self.action: str | None = None


class EchoBridgeClient:
    def __init__(self, base_url: str | None = None, timeout: float = DEFAULT_TIMEOUT_SEC):
        self.base_url = (base_url or os.environ.get("ECHOBRIDGE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout

    def _get(self, path: str, timeout: float | None = None) -> dict:
        url = f"{self.base_url}{path}"
        try:
            with urllib.request.urlopen(url, timeout=self.timeout if timeout is None else timeout) as res:
                body = res.read()
        except urllib.error.HTTPError as e:
            # 契約: 400/401/404/502/500。error文字列の中身は契約ではないので分岐に使わない。
            raise ClientError(f"HTTP {e.code} {url}", status=e.code) from e
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
            # ★http.client.HTTPException（IncompleteRead・BadStatusLine・LineTooLong）は
            #   OSError の派生では**ない**。ValueError は ECHOBRIDGE_URL にスキームが無いとき
            #   urlopen が投げる。包まないとワーカースレッドの外へ抜けてスレッドが終わり、
            #   以後シーンも照明も二度と動かない（W19-1）。
            raise ClientError(f"接続失敗 {url}: {e}", connected=False) from e
        try:
            payload = json.loads(body)
        except ValueError as e:
            raise ClientError(f"JSONとして読めない応答 {url}: {e}") from e
        if not isinstance(payload, dict) or not payload.get("ok"):
            raise ClientError(f"ok=false 応答 {url}: {payload!r}")
        return payload

    def health(self, timeout: float = HEALTH_TIMEOUT_SEC) -> bool:
        """`GET /health` に 200 が返ったか（本体の API のプロセスが応答したか）。例外は出さない。

        ★本文（scenes・lights・auth）は読まない。頼ってよいのは「200 が返ること」だけ（§3）。
        """
        url = f"{self.base_url}/health"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as res:
                return res.status == 200
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
            # HTTPError（200 以外）も URLError の派生なのでここ。
            return False

    def fire_scene(self, key: str) -> None:
        """シーンを発火する。失敗は ClientError。"""
        self._get(f"/api/scene/{urllib.parse.quote(key, safe='')}")

    def set_light(self, instance: int, value: int) -> str | None:
        """照明を value%（0 は消灯）にする。型に合わせて送り方を変える（モジュール冒頭）。失敗は ClientError。

        戻り値は、ON/OFF 型へ送ったときの動作（"ON"／"OFF"）。`brightness` を送ったときは None。
        """
        if not self._is_on_off(instance):
            self.set_brightness(instance, value)
            return None
        action = "OFF" if value == 0 else "ON"
        try:
            self._get(f"/api/light/{int(instance)}/{action.lower()}")
        except ClientError as e:
            e.action = action
            raise
        return action

    def _is_on_off(self, instance: int) -> bool:
        """ON/OFF 型（`dimmable: false`）だと**確かめられた**ときだけ True。覚えない・例外を出さない。"""
        try:
            lights = self.get_lights(timeout=LIGHTS_TIMEOUT_SEC)
        except ClientError as e:
            logger.info("照明%d の型を確かめられないので、明るさの指定で送る — %s", instance, e)
            return False
        for light in lights if isinstance(lights, list) else []:
            if isinstance(light, dict) and light.get("instance") == instance:
                return light.get("dimmable") is False
        return False

    def set_brightness(self, instance: int, value: int) -> None:
        """輝度をそのまま送る（調光型の送り方）。失敗は ClientError。呼ぶのは set_light。"""
        self._get(f"/api/light/{int(instance)}/brightness/{int(value)}")

    def get_scenes(self) -> list[dict]:
        """シーン一覧（発火しない）。学習UIの一覧作成用。"""
        return self._get("/api/scenes").get("scenes", [])

    def get_lights(self, timeout: float | None = None) -> list[dict]:
        """照明一覧（操作しない）。学習UIの一覧作成と、送る直前の型の確かめ（set_light）用。"""
        return self._get("/api/lights", timeout=timeout).get("lights", [])


class CommandFirer:
    """本体APIの呼び出しを専用スレッドへ逃がす（受信ループをHTTP待ちで止めないため）。

    M2では SceneFirer という名前でシーン発火専用だったが、導出方式（M3-b）では
    **個別照明の輝度も同じ経路で投げる**。シーン専用の名前のままだと、次に読む人が
    「個別照明はどこで処理しているのか」を探すことになるので改名した。

    本体のシーンは2フェーズで0.5秒目標、ECHONETの直列化でさらに延びうる。その間
    受信スレッドが止まると、カーネルのlircバッファが溢れて次の赤外線を取りこぼす。
    キューが詰まるほど連投された場合は**捨てる**（WARNING）。押しっぱなしのリモコンで
    キューが伸び続け、指を離した後も発火が続く、という挙動のほうが有害なため。

    ■ WARNING の間引き（W18 R-1・§6-2）
    実行の失敗とキュー満杯は**受信が引き金**なので、頻度はこちらで制御できない（本体に繋がらない間に
    フルフレームを送り直すリモコンを長押しすると、デバウンスを抜けるたびに1行＝約1秒に1行）。
    理由ごとに10分に1行へ間引き（warnlimit.WarnLimiter）、間引いた件数は次の1行に
    「（この間に同じ失敗が N 件・最後は YYYY-MM-DD HH:MM）」と添える。停止時に残っている件数も1行にまとめて
    出す（理由ごとに「（最後は …）」付き。warnlimit 冒頭）。
    間引いた1回ずつは INFO（journal）に残す——「押したのに動かなかった」の証跡を失わない。
    理由のキー: 接続できない（status なし）は宛先によらず1つ。HTTP の失敗（404・400・502 …）は
    宛先ごと（どのシーン・照明が 404 なのかが、直すための情報なので）。
    """

    QUEUE_MAX = 8

    def __init__(self, client: EchoBridgeClient, upstream=None):
        self._client = client
        # 発火の結果を upstream_ok の材料として入れる先（upstream.UpstreamState）。None なら入れない。
        self._upstream = upstream
        self._q: queue.Queue = queue.Queue(maxsize=self.QUEUE_MAX)
        self._thread = threading.Thread(target=self._run, name="CommandFirer", daemon=True)
        self._stopped = threading.Event()
        self._limiter = WarnLimiter()

    def start(self) -> None:
        self._thread.start()

    def submit(self, target, code: str) -> bool:
        """宛先の実行を予約する。キューが一杯なら捨てて False。

        target は codes.SceneTarget / codes.LightTarget。code は受信コード（ログ用）。
        """
        try:
            self._q.put_nowait((target, code))
            return True
        except queue.Full:
            suppressed = self._limiter.take("queue_full", "実行キューが一杯のため破棄")
            if suppressed is None:
                logger.info("実行キューが一杯のため破棄（間引き中）: %s（受信コード %s）", target.summary, code)
            else:
                logger.warning(
                    "実行キューが一杯のため破棄: %s（受信コード %s）%s", target.summary, code, suffix(suppressed)
                )
            return False

    def is_alive(self) -> bool:
        """ワーカースレッドが生きているか（常駐ループの見張り用・W19-14）。

        start() 前は True を返す（まだ死んでいない）。死んだままの「稼働中」を残さないために、
        main の常駐ループがこれを60秒ごとに見る。
        """
        return self._thread.ident is None or self._thread.is_alive()

    def stop(self, timeout: float = 3.0) -> None:
        """停止する。**キューに残った実行は捨てる**（意図的な仕様）。

        IR受信から実行までの間に SIGTERM が来たということは、アップデートか再起動が
        走っている。そこで遅れて照明が動くと、顧客には「勝手に動いた」としか見えない。

        ★捨てた件数を必ず1行残す。顧客が「押したのに動かなかった」と言ったとき、
        この行の有無で「受信していない」のか「受信したが終了処理で捨てた」のかが
        分かれる。**WARNING に出す**のは、破棄が起きるのは再起動の最中＝journal(RAM)が
        次の起動で消えている場面だからで、揮発側に書くと肝心なときに残らない。
        1回の停止につき最大1行なので、永続ログの1MB枠には影響しない。
        """
        self._stopped.set()
        if self._thread.ident is not None:
            # start() 済みのときだけ番兵を置いて待つ。起動前に停止しても落とさない
            # （起動途中の異常で stop() だけ呼ばれる経路があっても、破棄の記録は残す）。
            try:
                self._q.put_nowait(None)
            except queue.Full:
                # ★待つ put にしない（W19-2）。ワーカーが死んでいてキューが満杯だと永久に
                #   返らず、SIGTERM が systemd 既定の 90秒効かないうえ、**この下の2行の記録が
                #   1行も残らない**（最後は SIGKILL＝logging も流れない）。
                #   満杯なら番兵は要らない: 直後の排出でキューは空になり、ワーカーは
                #   _stopped を見て抜ける。
                pass
            self._thread.join(timeout=timeout)
        dropped = []
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                dropped.append(item[0])
        if dropped:
            logger.warning(
                "終了処理のため %d 件の実行を破棄した（再起動・停止の最中に受信したもの）: %s",
                len(dropped),
                "、".join(t.summary for t in dropped),
            )
        # 間引いたまま次の1行が来なかった件数を回収する（件数は失わない）。停止の最中＝journal が
        # 次の起動で消える場面なので WARNING に出す。1回の停止につき最大1行。
        # ★理由ごとに最後に数えた時刻を添える。この行は失敗が止んでから何週間も後に書かれうるので、
        #   添えないと「停止の直前まで失敗していた」と読まれる（warnlimit 冒頭）。
        pending = self._limiter.drain()
        if pending:
            logger.warning(
                "停止までに間引いた WARNING: %s",
                "、".join(f"{label} {n} 件（最後は {stamp(last)}）" for label, n, last in pending),
            )

    # --- 内部 -----------------------------------------------------------------
    def _execute(self, target) -> str | None:
        """実行する。戻り値は ON/OFF 型の照明へ送った動作（"ON"／"OFF"）。それ以外は None。"""
        if isinstance(target, SceneTarget):
            self._client.fire_scene(target.key)
            return None
        if isinstance(target, LightTarget):
            return self._client.set_light(target.instance, target.brightness)
        raise ClientError(f"未知の宛先型: {target!r}")  # pragma: no cover - 型を増やしたのに分岐を足し忘れた場合

    @staticmethod
    def _sent_summary(target, action: str | None) -> str:
        """ログの主文。ON/OFF 型へ送ったときは、受けた値（30% 等）ではなく**送った動作**を書く。"""
        return target.summary if action is None else f"照明{target.instance} を {action} に"

    @staticmethod
    def _hint(target, status: int | None) -> str:
        """HTTPステータスを宛先の種類に応じた日本語へ。契約 §4 に従いコードで分岐する。"""
        if status is None:
            return "本体に接続できない"
        if status == 404:
            return "未知のシーン" if isinstance(target, SceneTarget) else "未知の instance"
        if status == 400:
            return "本体が入力を拒否"
        if status == 502:
            return "機器側エラー"
        return f"HTTP {status}"

    def _run(self) -> None:
        while True:
            try:
                if self._step():
                    return
            except Exception:  # noqa: BLE001
                # ★1件の失敗でワーカーを失わない（W19-1・W19-14）。ここを抜けるとスレッドが
                #   終わり、本体カードは「稼働中」のまま**シーンも照明も二度と動かない**
                #   （復旧は再起動だけ）。しかもデーモンスレッドの例外は threading.excepthook が
                #   fd 2 へ直接書く＝logging を通らないので回転も起きない（errlog.py 冒頭）。
                #   WARNING は間引く（受信が引き金＝頻度をこちらで制御できない）。
                released = self._limiter.take(("worker_unexpected",), "実行ワーカーの想定外の例外")
                if released is None:
                    logger.info("実行ワーカーで想定外の例外（間引き中・継続する）", exc_info=True)
                else:
                    logger.warning(
                        "実行ワーカーで想定外の例外（継続する）%s", suffix(released), exc_info=True
                    )

    def _step(self) -> bool:
        """キューから1件取り出して実行する。停止すべきなら True。"""
        item = self._q.get()
        if item is None or self._stopped.is_set():
            return True
        target, code = item
        try:
            action = self._execute(target)
            # ★成功したときだけ出る行。受信側の「実行を要求」と対になる（§26-10）。
            logger.info("%sしました", self._sent_summary(target, action))
            if self._upstream is not None:
                self._upstream.record(True, "発火")
        except ClientError as e:
            # 応答が返らなかったときだけ「つながっていない」に数える（HTTP の失敗は数えない・upstream.py）。
            if self._upstream is not None and not e.connected:
                self._upstream.record(False, "発火")
            # 404・400・502・接続不可のいずれもここ。落とさない。
            hint = self._hint(target, e.status)
            summary = self._sent_summary(target, e.action)
            if e.status is None:
                key, label = ("exec", hint), f"実行（{hint}）"
            else:
                key, label = ("exec", hint, summary), f"{summary}（{hint}）"
            suppressed = self._limiter.take(key, label)
            if suppressed is None:
                logger.info("%sできませんでした（%s・間引き中）— %s", summary, hint, e)
            else:
                logger.warning("%sできませんでした（%s）— %s%s", summary, hint, e, suffix(suppressed))
        return False
